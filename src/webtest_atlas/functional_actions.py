"""只操作当前授权的控件。输入、提交、取消、裁剪及恢复都经过同一请求检查。"""

import hashlib
from contextlib import suppress
from time import monotonic

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout

from .action_completion import wait_action, watch_action
from .action_evidence import RECEIPT_LIMIT, ActionLog, field_image
from .agent_transport import ControlDenied
from .functional_dom import button, element, forms, read_again, restricted
from .functional_route import ActionGate
from .functional_state import same_controls, values


_SUBMIT_WAIT_SECONDS = 30


def file_or_value(desired):
    """附件用原始字节摘要验证回读，其他类型按控件语义直接比较。"""
    return hashlib.sha256(desired["buffer"]).hexdigest() if isinstance(desired, dict) else desired


def photo(page, item, title, sample="", *, diagnostics=None):
    """截取仍可确认的当前字段。节点丢失时不退化为全页截图。"""
    with suppress(Error, ControlDenied):
        node = element(page, item)
        try:
            if image := field_image(page, node, item["label"], sample, diagnostics=diagnostics):
                return {"caption": title, "data": image}
        finally:
            node.dispose()
    return None


def field_photo(worker, label):
    """只读检查按当前唯一字段截取脱敏现场，拒绝登录、人机验证、重名和敏感字段。"""
    page = worker._active()
    if (page != worker.observed_page or worker.tab_recovery or worker.unfinished_action
            or worker._human_verification(page) or worker._text(label) != label or restricted(label)):
        return None
    matches = [group["controls"][label] for group in forms(page) if label in group["controls"]]
    if len(matches) != 1 or matches[0]["ambiguous"] or restricted(matches[0]["binding"]):
        return None
    return photo(page, matches[0], "当前控件（已遮盖资料）")


def _click(node):
    """组件可能用透明、不可点击的单选框持有值。先判断真实点击目标，只点一次控件或其唯一标签。"""
    if node.is_visible() and not node.evaluate("""el => el.matches('input:is([type=radio],[type=checkbox])')
          && (getComputedStyle(el).pointerEvents==='none' || getComputedStyle(el).opacity==='0')
          && el.labels?.length===1"""):
        node.click(timeout=2600)
        return
    label = node.evaluate_handle("""el => el.labels?.length===1 && el.labels[0].control===el
          && !el.labels[0].querySelector('a,button,[role=button],select,textarea') ? el.labels[0] : null""")
    try:
        if label.as_element() is None:
            raise ControlDenied("未找到该项可操作的关联标签。")
        label.as_element().click(timeout=2000)
    finally:
        label.dispose()


def _pending(log, state, chat):
    """仅有已放行写请求才续等原观察器。输入触发的自动保存与按钮提交共用同一截止时间。"""
    if chat or not state["pending"] or not log.requests:
        return state["pending"]
    return not wait_action(state, max(0, log.started + _SUBMIT_WAIT_SECONDS - monotonic()))


def _input(log, item, desired, *, confirm=False, chat=False):
    """按控件类型真实填写。仅当文本日期框回退到原值时，按调用方要求用回车确认本次输入。"""
    page = log.page
    index = 0
    if item["type"] == "radio":
        index = [c["value"] for c in item["choices"]].index(desired[0])
    node = element(page, item, index)
    try:
        with watch_action(node, page.main_frame, 5, receipt_limit=0 if chat else RECEIPT_LIMIT) as state:
            state["watcher"].evaluate("watch=>watch.begin()")
            kind = item["type"]
            if kind in {"radio", "checkbox"}:
                _click(node)
            elif kind == "select":
                node.select_option(value=desired, timeout=2500)
            elif kind == "file":
                node.set_input_files(desired, timeout=3000)
            else:
                node.fill(desired, timeout=3000)
                if confirm and node.evaluate("el=>el===document.activeElement && el.isConnected"):
                    node.press("Enter", timeout=2000)
                if node.evaluate("el=>el===document.activeElement"):
                    node.press("Tab", timeout=2000)
        return _pending(log, state, chat)
    finally:
        node.dispose()


def _confirm_dates(worker, spec, gate, result, check):
    """日期选择器失焦丢弃了输入时，核实整个表单后仅补一次键盘确认。已发请求或状态不明时不重试。"""
    group, log = gate.group, gate.log
    if (check not in {"edit", "min", "max", "combination"} or not group["submit"]
            or spec["autosave"] or group["autosave"]):
        return
    targets = {gate.item["label"]: gate.desired}
    if gate.companion:
        targets.update([gate.companion])
    for label, desired in targets.items():
        original = group["controls"][label]
        if original["type"] != "date" or original["native"] != "text":
            continue
        if result["pending"] or log.requests or gate.denied or not gate.active():
            return
        current = read_again(worker, spec, group)
        if current["version"] != group["version"] or not same_controls(group, current):
            raise ControlDenied("日期填写期间表单或版本已变化，未继续确认。")
        item = current["controls"][label]
        if item["value"] == desired:
            continue
        if (item["disabled"] or item["invalid"] or item["value"] != original["value"]
                or any(value != group["controls"][name]["value"] and value != targets.get(name)
                       for name, value in values(current).items())):
            raise ControlDenied("日期未按预期回填或相邻字段发生变化，未继续确认。")
        if log.requests or gate.denied or not gate.active():
            return
        result["pending"] = _input(log, item, desired, confirm=True)
        result["path"].append(f"「{label}」失焦后回退，重新填写并按回车确认")


def _press(log, item, *, chat=False):
    """点击唯一原按钮并等待异步工作。对话保留原有的流式处理，不预读消息。"""
    page = log.page
    if not item or item["disabled"]:
        raise ControlDenied("操作入口已禁用、消失或存在多个同名按钮。")
    node = element(page, item)
    try:
        with watch_action(node, page.main_frame, 6, receipt_limit=0 if chat else RECEIPT_LIMIT) as state:
            _click(node)
        return _pending(log, state, chat)
    finally:
        node.dispose()


def _related(group, current, label):
    """比较切换前后的相邻控件，临时预览地址不能与文件内容摘要比较。"""
    before, after = group["controls"], current["controls"]
    affected = [name for name, c in before.items() if name != label and c["type"] != "button" and (
        name not in after or any(after[name].get(k) != c.get(k) for k in ("disabled", "readonly", "choices"))
        or c["type"] != "file" and after[name]["value"] != c["value"])]
    return affected + [name for name in after if name not in before and after[name]["type"] != "button"]


def _crop_dialog(page, group, path):
    """仅确认选图后出现、含画布或预览的唯一裁剪弹窗。其他模态框不能借用保存权限。"""
    if page.url != group["url"]:
        return False
    dialogs = page.locator('dialog[open]:visible,[role="dialog"]:visible')
    if dialogs.count() != 1 or not dialogs.locator("canvas:visible,img:visible").count():
        return False
    from .functional_dom import _CROP
    control = dialogs.get_by_role("button", name=_CROP)
    if control.count() != 1 or control.evaluate("""el=>!!el.form||!!el.closest('a[href]')||
            !!el.closest('dialog,[role=dialog]').querySelector('input,textarea,select,form')"""):
        return False
    with watch_action(control, page.main_frame, 5) as state:
        control.click(timeout=2500)
    path.append("确认当前图片裁剪")
    return state["pending"]


def _submit(worker, spec, group, item, desired, check, result, log):
    """输入本身产生提交时不再点保存。取消必须真实执行；联动项比较同类型状态。"""
    page = log.page
    path = result["path"]
    if log.requests:
        path.append("输入后已发出请求")
        result["automatic"] = True
        if item["type"] in {"radio", "checkbox", "select"} and log.page.url == group["url"]:
            result["related"] = _related(group, read_again(worker, spec, group), item["label"])
            path.append("核对相邻字段及可用状态")
        if check != "cancel":
            return
    if item["type"] == "file" and check != "cancel":
        result["pending"] = _crop_dialog(page, group, path)
        if result["pending"] or log.requests:
            return
    current = read_again(worker, spec, group)
    current_item = current["controls"].get(item["label"])
    if not current_item or current_item["type"] != item["type"]:
        raise ControlDenied("输入后控件类型或所在对象变化，未继续点击。")
    result["invalid"] = current_item["invalid"]
    if item["type"] == "file":
        if (current_item["preview"] and current_item["width"] and current_item["height"]
                and hashlib.sha256(current_item["value"].encode()).hexdigest() != item.get("preview_source")):
            result["preview"] = f"选择文件后已显示新预览（{current_item['width']} × {current_item['height']}）"
            path.append("查看新预览")
        if check != "cancel" and (crop := button(current, "crop")):
            result["pending"] = _press(log, crop)
            path.append(f"点击「{crop['label']}」")
            if log.requests or result["pending"]:
                return
            current = read_again(worker, spec, group)
    elif current_item["value"] != desired:
        if check == "too_long" and len(current_item["value"]) == item["maxLength"]:
            result["clipped"] = True
            path.append("控件在长度上限截断输入")
            return
        if check not in {"required", "too_short", "below", "above", "spaces"}:
            raise ControlDenied("实际输入值与合成样本不符，未提交其他内容。")
    result["related"] = _related(group, current, item["label"])
    if check in {"linkage", "repeat"} and not log.requests and not (spec["autosave"] or group["autosave"]):
        path.append("核对相邻字段及可用状态")
        result["pending"] = _input(log, current_item, item["value"])
        path.append("切回原选项")
        back = read_again(worker, spec, group)
        result["reversible"] = not _related(group, back, "")
        if check == "linkage" or not result["reversible"] or result["pending"] or log.requests:
            return
        result["pending"] = _input(log, back["controls"][item["label"]], desired)
        path.append("再次切换到测试选项")
        if result["pending"] or log.requests:
            return
        current = read_again(worker, spec, group)
        if current["controls"].get(item["label"], {}).get("value") != desired:
            raise ControlDenied("重复切换后不是预期选项，未提交。")
    if check == "cancel":
        target = button(current, "cancel")
    elif check != "chat" and (spec["autosave"] or group["autosave"]):
        path.append("观察自动保存")
        return
    else:
        target = button(current, "send" if check == "chat" else "save", group["submit"])
    if target and target["disabled"] and result["invalid"]:
        path.append("页面校验未通过，提交按钮已禁用")
        return
    result["pending"] = _press(log, target, chat=check == "chat")
    path.append(f"点击「{target['label']}」")
    if check == "cancel":
        result["cancelled"] = True


def _finish(log, result, *, chat):
    """只等本次放行请求的剩余预算，头部不能证明完成。对话后续还有独立的流式等待。"""
    if not log.requests:
        return
    req = log.requests[0]
    deadline = monotonic() + 4.2 if chat else log.started + _SUBMIT_WAIT_SECONDS
    while req not in log.finished and req not in log.failures:
        remaining = deadline - monotonic()
        if remaining <= 0:
            result["pending"] = True
            return
        try:
            log.page.wait_for_event("requestfinished", predicate=lambda r: r == req, timeout=min(200, remaining * 1000))
            return
        except PlaywrightTimeout:
            continue


def act(worker, spec, group, label, check, desired, *, restore=False, lease=None, companion=None, original_codes=None):
    """执行一次受授权操作，仅恢复时核对原记录的选项编码，返回实际请求状态、路径和现场。"""
    item = group["controls"][label]
    worker._guard_redirects(worker._active().main_frame)
    worker.blocked_redirect = False
    result = {"path": [], "pending": False}
    with ActionLog(worker) as log:
        gate = ActionGate(group, item, desired, log, chat=check == "chat", lease=lease, companion=companion,
                          restoring=original_codes if restore else None)
        worker.functional_action = gate
        try:
            if not gate.active():
                raise ControlDenied("用例已停止、过期或授权已撤销，未继续填写。")
            if item["disabled"] or item["readonly"] or item["ambiguous"]:
                raise ControlDenied("当前目标不可编辑或存在同名歧义。")
            result["pending"] = _input(log, item, desired, chat=check == "chat")
            verb = {"radio": "切换", "checkbox": "切换", "select": "选择", "file": "选择文件"}.get(item["type"], "填写")
            result["path"].append(f"{verb}「{label}」" + ("的原值" if restore else ""))
            if companion and not (result["pending"] or log.requests or gate.denied) and gate.active():
                other, value = companion
                current = read_again(worker, spec, group)
                adjacent = current["controls"].get(other)
                if (not adjacent or adjacent["binding"] != group["controls"][other]["binding"]
                        or adjacent["type"] != group["controls"][other]["type"] or adjacent["disabled"]
                        or adjacent["readonly"] or adjacent["ambiguous"]):
                    raise ControlDenied("组合中的另一个字段已变化，未提交。")
                result["pending"] = _input(log, adjacent, value)
                result["path"].append("设置「" + other + "」" + ("的原值" if restore else ""))
            _confirm_dates(worker, spec, gate, result, check)
            if not result["pending"] and not gate.denied and (log.requests or gate.active()):
                _submit(worker, spec, group, item, desired, check, result, log)
            gate.closed = True
            _finish(log, result, chat=check == "chat")
        except ControlDenied as exc:
            result["blocked"] = str(exc)
        except (Error, ValueError):
            result["error"] = "操作期间控件或网络状态发生变化。"
        finally:
            worker.functional_action = None
        if gate.stopped:
            result["blocked"] = "任务已停止、过期或授权已撤销，未继续发送请求。"
        elif gate.identity_changed:
            result["blocked"] = "请求发出前登录身份已变化或无法核实，已拦截。"
        elif gate.denied:
            result["blocked"] = gate.reason or "无法安全核对请求内容或页面跳转，已拦截。"
        if worker.blocked_redirect:
            result["error"] = "提交要求重定向，已停止后续跳转并核实原记录。"
        try:
            result.update(log.evidence(conversation=check == "chat"))
        except Error:
            result["error"] = "请求现场已变化，无法完整读取响应。"
            result["pending"] = bool(log.requests)
        result["sent"] = bool(log.requests)
        with suppress(Error):
            result["notice"] = log.page.evaluate(r"""() => {
                const nodes=[...document.querySelectorAll('[role=alert],[role=status],output,[aria-live]')]
                    .filter(n=>n.checkVisibility({checkOpacity:true})&&n.getClientRects().length);
                const text=nodes.map(n=>n.innerText.trim()).join(' ');
                if(/(保存|修改|上传|发送|提交|操作|请求|校验)(已)?(失败|出错|错误|超时)|\b(failed|error|invalid)\b/i.test(text))return '页面提示失败';
                if(/(保存|修改|上传|发送|提交|操作)(已)?成功|已保存|\b(saved|success)\b/i.test(text))return '页面提示成功';
                return '';
            }""")
        result["image"] = photo(log.page, item, "恢复操作后" if restore else "操作后、重新进入前",
                                desired if not restore and item["type"] in {"text", "textarea", "number", "date"} else "")
    return result
