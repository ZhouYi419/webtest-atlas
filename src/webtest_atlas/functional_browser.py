"""在真实浏览器完成单条已授权用例，分开判定功能、现场、回读和恢复结果。"""

from contextlib import suppress

from playwright.sync_api import Error

from .agent_transport import BrowserTaskError, ControlDenied
from .functional_actions import act, file_or_value, photo
from .functional_dom import identity
from .functional_files import file_sample, original_file
from .functional_plan import NEGATIVE, sample
from .functional_record import selection_conflict
from .functional_rules import basis, constrained
from .functional_state import assert_original, changes, revisit, same_controls, snapshot
from .site_config import SiteConfigError


def _expected(case):
    """根据实际控件承诺和操作语义选择可证实的预期，不把经验性建议当缺陷。"""
    check = case["check"]
    if check == "cancel":
        return "取消后重新进入，目标及其他字段保留原值"
    if check in NEGATIVE:
        return "拒绝或限制不合规输入，重新进入后原记录未变化"
    if check == "chat":
        return "第二轮在同一会话中准确答出第一轮的合成编号"
    if check == "upload":
        return "替换后重新进入，原控件关联的文件内容与本次上传一致"
    if check == "repeat":
        return "连续选择、切回并再次选择后只保存最终状态，未影响其他字段"
    if check == "combination":
        return "两项修改一次保存，重新进入后两项均符合本次输入，其他字段未变化"
    if case.get("linkage"):
        return "切换后观察联动，自动保存并重新进入，目标值一致，未误改其他字段"
    if check == "linkage":
        return "切换后核对关联控件，切回原选项或重读后未操作的独立字段仍一致"
    return "保存后重新进入同一对象，目标值与本次输入一致，其他字段不变"


def _describe(item, desired, check):
    """仅展示合成样本和选项序号，不泄露原值、个人日期、用户选项或恢复输入。"""
    if isinstance(desired, dict):
        return f"{desired['name']}（{desired['mimeType']}，{len(desired['buffer'])} 字节）"
    if isinstance(desired, list):
        options = [c["value"] for c in item["choices"]]
        return "切换到第 " + "、".join(str(options.index(v) + 1) for v in desired) + " 项"
    if isinstance(desired, bool):
        return "切换勾选状态"
    if check == "required":
        return "清空必填值"
    if item["type"] in {"number", "date"}:
        detail = {"below": "下限外相邻值", "above": "上限外相邻值", "min": "页面下限", "max": "页面上限"}.get(
            check, "合成日期" if item["type"] == "date" else "合成数值")
        return f"{detail} {desired}"
    return f"「{desired}」" if len(desired) <= 64 else f"合成文本（{len(desired)} 个字符）"


def _issue(action):
    """区分异常请求、拒绝和仅有成功提示。预期内的业务拒绝由反例检查单独判断。"""
    if action.get("error") or action.get("pending"):
        return action.get("error") or "响应未完整结束"
    for request in action.get("requests", []):
        status = request.get("status")
        if not status:
            return request.get("state") or "未取得响应"
        if status >= 400 or request.get("rejected"):
            return f"HTTP {status}" + ("，业务拒绝" if request.get("rejected") else "")
    return "页面提示失败" if action.get("notice") == "页面提示失败" else ""


def _verdict(case, baseline, current, desired, action, companion=None):
    """先核对持久数据，再看反馈及请求。成功提示不会替代回读，错误响应也不会触发自动重发。"""
    label, check = case["field"], case["check"]
    changed = changes(baseline, current)
    others = [k for k in changed if k not in {label, case.get("other")}]
    issue = _issue(action)
    if others:
        adjacent = "、".join(k for k in others if k in baseline["controls"])
        note = "发现相邻字段变化" + ("，涉及「" + adjacent + "」" if adjacent else "")
        if action.get("related") or not _one_change(baseline, current):
            return "undetermined", note + "，联动或并发原因待核实"
        return "failed", note + "，与本次单项修改不符"
    if action.get("blocked"):
        return "blocked", action["blocked"]
    if check == "cancel":
        if not action.get("cancelled"):
            return "error", "取消动作未完成，无法确认取消是否生效"
        if changed:
            return "failed", "已点击取消，重新进入仍读到修改后的值"
        if issue:
            return "error", issue + "，重读原值未变"
        return "passed", "已点击取消，重新进入后各字段与操作前一致"
    if check in NEGATIVE:
        if changed:
            if check == "file_type" and not baseline["controls"][label].get("strictType"):
                return "undetermined", "页面允许保存选择器未列出的文件，需核实是否存在强制格式限制"
            return "failed", "不合规输入被保存，重新进入仍能读到变化"
        validation_codes = {400, 413, 415, 422} if check in {"file_type", "file_size", "dimensions"} else {400, 422}
        if (action.get("pending") or action.get("error") or any(
                not r.get("status") or r["status"] >= 400 and r["status"] not in validation_codes
                for r in action.get("requests", []))):
            return "error", (issue or "提交异常") + "，原值未变，不能认定为正常校验"
        if action.get("invalid") or action.get("clipped") or any(
                r.get("status") in validation_codes or r.get("rejected") for r in action.get("requests", [])):
            return "passed", ("控件已限制输入" if action.get("clipped") else "校验已拒绝") + "，重新进入原值未变"
        return "undetermined", "未观察到明确的校验拒绝，重读原值未变"
    if issue:
        return "error", issue + ("，但重读已生效，未重复提交" if changed else "，重新进入原值未变")
    if companion and action["sent"]:
        other, value = companion
        if not _one_change(baseline, current) and changed:
            return "undetermined", "组合修改后检测到其他版本变动，无法确认结果归属"
        if len(changed) != 2:
            return "failed", "组合修改后重新进入，" + ("只保存了「" + changed[0] + "」" if changed else "两项均未保存")
        if current["controls"].get(other, {}).get("value") != value:
            return "undetermined", "组合中另一字段重读值与输入不符，需核实转换或并发"
    if check == "repeat" and not action.get("reversible"):
        return "undetermined", "未能完成切回和再次选择，无法证明重复切换后的一致性"
    if check == "linkage" and "reversible" in action:
        if changed or not action["reversible"]:
            return "failed", "切回原选项后字段值或关联控件状态未恢复"
        relation = "、".join(action["related"])
        detail = "联动控件为" + relation if relation else "未观察到其他控件状态变化"
        return "passed", detail + "，切回后原状态一致，重新进入未发现误改"
    if not changed:
        if action.get("notice") == "页面提示成功" or action["sent"]:
            return "failed", (action.get("notice") or "已收到保存响应") + "，重新进入仍是原值"
        if action.get("invalid"):
            return "undetermined", "合成值未通过页面校验，缺少可验证的有效样本"
        return "undetermined", "未观察到保存请求，重新进入原值未变"
    if current["controls"].get(label, {}).get("value") != file_or_value(desired):
        return "undetermined", "重读值既非原值也非本轮样本，需核实规范化、转换或并发更新"
    if not action["sent"]:
        return "undetermined", "重读值已变化，未能关联本次保存请求"
    if check == "linkage" or case.get("linkage"):
        relation = "、".join(action.get("related", []))
        return "passed", ("联动控件为" + relation if relation else "未观察到其他控件状态变化") + "，重新进入后目标值一致"
    if check == "upload":
        return "passed", "重新进入后，关联文件字节与本次合成文件一致"
    if companion:
        return "passed", "两项修改在同一请求中提交，重新进入后均与合成输入一致，其他字段未变"
    return "passed", "重新进入后读到本次输入，其他可核对字段未变化"


def _one_change(first, second):
    """有连续数字版号时只接受推进一版。不可比较的版本不能作为自己唯一写入的证明。"""
    old, new = first["version"], second["version"]
    return (not old and not new) or (old.isdecimal() and new.isdecimal() and len(old + new) < 40 and int(new) == int(old) + 1)


def _store_action(result, action, *, restore=False):
    """将动作关联到用例，恢复操作的请求、耗时和结果单列，不重复保存图像字节。"""
    image = action.pop("image", None)
    if image:
        result["photos"].append(image)
    # 对话需要在消息请求结束后继续核对新增回复，保持同一个动作对象以便补齐对应轮次。
    action["phase"] = "恢复" if restore else "测试"
    result.setdefault("actions", []).append(action)
    result["path"].extend(action["path"])


def _recover(worker, spec, baseline, current, label, desired, action, result, companion=None):
    """仅恢复确由本次输入造成且未被别人更新的字段，恢复前重新读版本，恢复后再次提交独立核对。"""
    changed = changes(baseline, current)
    if not changed:
        if action["pending"] or action["sent"] and any("status" not in r for r in action.get("requests", [])):
            return "pending", "请求结果未知，暂未读到变化。保留原值，禁止重发。"
        return "unchanged", "重新进入后原数据未变。"
    targets = {label: file_or_value(desired)}
    if companion:
        targets[companion[0]] = companion[1]
    if (not action["sent"] or not same_controls(baseline, current) or not _one_change(baseline, current)
            or any(k not in targets or current["controls"][k]["value"] != targets[k] for k in changed)):
        return "conflict", "存在其他变化或无法证明只变更了本轮样本，未覆盖。请核实原对象。"
    latest = revisit(worker, spec, current)
    if latest.get("reentry_note"):
        result["path"].append("恢复前" + latest["reentry_note"])
    assert_original(current, latest)
    # 仅恢复实际发生的字段。组合若只保存一项，不能为另一项再造写入。
    label = changed[0]
    other = (changed[1], baseline["controls"][changed[1]]["value"]) if len(changed) == 2 else None
    return _restore_value(worker, spec, baseline, latest, label, result, other=other)


def _restore_value(worker, spec, baseline, latest, label, result, *, other=None, lease=None):
    """同一运行自动还原或新运行单独恢复。新会话仅从原备份取字段值，身份始终使用本次独立核验的登录。"""
    saved = baseline["controls"][label]
    original = original_file(baseline) if saved["type"] == "file" else saved["value"]
    restoring = act(worker, spec, latest, label, "edit", original, restore=True, companion=other, lease=lease,
                    original_codes=baseline.get("record", {}).get("selected"))
    _store_action(result, restoring, restore=True)
    if lease:
        final = revisit(worker, spec, latest, submitted={label: original} if restoring["sent"] else None)
        result["document_status"] = final["document_status"]
    else:
        final = revisit(worker, spec, baseline)
    if final.get("reentry_note"):
        result["path"].append("恢复后" + final["reentry_note"])
    result["path"].append("重新进入核对恢复")
    if restoring["pending"]:
        readback = "重进已读到原值" if not changes(baseline, final) else "重进仍有差异"
        return "pending", f"恢复操作仍待核实，{readback}。未重复提交，保留原值并停止后续写入。"
    if not restoring["sent"] or changes(baseline, final):
        return "failed", "未核实原值已恢复，禁止继续或重复提交。"
    result["next_version"] = final["version"]
    note = "已恢复原值，重新进入后其他字段一致。"
    if _issue(restoring):
        note += "恢复请求出现异常，已通过独立回读确认结果。"
    if saved["type"] == "file":
        note += "已核实原件内容，服务端临时副本不可见，未执行额外删除。"
    return "restored", note


def _result(case, baseline):
    """初始化单条用例，不把尚未开始的动作描述为执行成功。"""
    return {"verdict": "blocked", "expected": _expected(case), "actual": "未执行",
            "basis": basis(case, "页面声明的输入限制" if case["check"] in NEGATIVE else "操作语义与同一对象独立回读"),
            "object_ids": baseline["object_ids"], "path": [], "photos": [], "recovery": "untouched",
            "recovery_note": "未写入。", "next_version": baseline["version"]}


def _edit(worker, spec, case, marker, before, result, lease):
    """只填写本条用例的合成数据。逐项核对真实提交和独立回读，发现后台编码冲突时先保留现场。"""
    label, check = case["field"], case["check"]
    item = constrained(before["controls"][label], case.get("constraints", {}))
    if item["type"] == "file":
        if not before.get("attachment") or item["ambiguous"]:
            raise ControlDenied("无法核实原始附件，未选择测试文件。")
        desired = file_sample(worker._active(), item, check, marker)
    else:
        desired = sample(item, check, marker)
    if item["value"] == file_or_value(desired):
        raise ControlDenied("合成输入与原值相同，无法证明修改是否生效。")
    local_switch = check == "linkage" and not (spec["autosave"] or before["autosave"])
    if not item["binding"] and not local_switch:
        raise ControlDenied("控件没有可核对的提交字段名，未尝试修改。")
    result["sample"] = _describe(item, desired, check)
    companion = None
    if other := case.get("other"):
        second = constrained(before["controls"][other], case.get("other_constraints", {}))
        value = sample(second, "edit", marker[::-1])
        if not second["binding"] or value == second["value"] or value == desired:
            raise ControlDenied("组合字段缺少可区分的安全样本，未填写。")
        companion = (other, value)
        result["sample"] = f"{label} {result['sample']}，{other} {_describe(second, value, 'edit')}"
    result["recovery"] = "pending"
    action = act(worker, spec, before, label, check, desired, lease=lease, companion=companion)
    _store_action(result, action)
    if (action.get("blocked") and not action["sent"] and not action["pending"]
            and identity(worker._active(), before) != before["identity"]):
        # 身份切换后不能再以新身份重开原页面。已拦下所有写入，保留原始阻塞原因。
        result.update(verdict="blocked", actual=action["blocked"], recovery="untouched",
                      recovery_note="未放行写入请求，未尝试恢复。")
        return
    # 仅提交后第一次回读可核对本次输入对应的资料缓存变化，恢复前后仍严格比较完整的身份。
    submitted = {label: file_or_value(desired)} if action["sent"] else None
    if submitted and companion:
        submitted[companion[0]] = companion[1]
    current = revisit(worker, spec, before, cleared=label if check == "required" else None, submitted=submitted)
    result["document_status"] = current["document_status"]
    if current.get("reentry_note"):
        result["path"].append("操作后" + current["reentry_note"])
    result["path"].append("重新进入核对数据")
    result["verdict"], result["actual"] = _verdict(case, before, current, desired, action, companion)
    if selection_conflict(current, submitted):
        if result["verdict"] == "passed":
            result.update(verdict="undetermined", actual="选项回显与输入一致，但记录的选项编码与实际提交不符。")
        result.update(recovery="conflict", recovery_note="记录中的选项编码无法归属本次操作，未覆盖。请核实原记录。")
    if check in NEGATIVE and result["verdict"] == "passed":
        for req in action.get("requests", []):
            if req.get("status") in {400, 413, 415, 422}:
                req["expected_rejection"] = True
    # 仅核对修改前能以业务主键和字段明确绑定、且展示与输入原值一致的摘要。
    if item.get("mirror") and item["mirror"] == item["value"]:
        linked = current["controls"].get(label, {})
        result["path"].append("核对同一对象的关联展示")
        if result["verdict"] == "passed":
            if "mirror" not in linked:
                result.update(verdict="undetermined", actual="重新进入后未能再次定位原有关联展示。")
            elif linked["mirror"] != linked["value"]:
                result.update(verdict="failed", actual="重新进入后，编辑区的值与同一记录的关联展示不一致。")
            else:
                result["actual"] += "，关联展示一致"
    if result["verdict"] != "passed" or current["document_status"] >= 400:
        title = "重新进入后、恢复前" + ("（原值已遮盖）" if not changes(before, current) else "")
        if image := photo(worker._active(), item, title, desired if item["type"] in {"text", "number", "date"} else ""):
            result["photos"].append(image)
    result["next_version"] = current["version"]
    if result["recovery"] == "conflict":
        return
    result["recovery"], result["recovery_note"] = _recover(
        worker, spec, before, current, label, desired, action, result, companion)


def execute(worker, spec, baseline, case, marker, *, blocked="", capture=False, lease=None, restore_from=None):
    """仅接受服务端已经登记的场景。发生中断时保留现场和待恢复标志，不再次写入。"""
    result = _result(case, baseline)
    item = baseline["controls"].get(case["field"])
    try:
        if blocked or case["blocked"]:
            raise ControlDenied(blocked or case["blocked"])
        current = snapshot(worker, spec, previous=baseline)
        assert_original(baseline, current)
        if spec.get("restore_run_id"):
            if not restore_from or not lease:
                raise ControlDenied("缺少原始备份或本次恢复授权，未写入。")
            result.update(expected="仅恢复指定字段，重进后与原记录一致", recovery="pending")
            result["recovery"], result["recovery_note"] = _restore_value(
                worker, spec, restore_from, current, case["field"], result, lease=lease)
            result["actual"] = result["recovery_note"]
            result["verdict"] = "passed" if result["recovery"] == "restored" else "error"
        elif case["check"] == "chat":
            from .functional_chat import conversation
            conversation(worker, spec, case, marker, current, result, lease)
        else:
            _edit(worker, spec, case, marker, current, result, lease)
    except (BrowserTaskError, SiteConfigError, Error, ValueError) as exc:
        detail = str(exc) if isinstance(exc, (ControlDenied, SiteConfigError)) else "浏览器未能完成此步或重新读取原对象。"
        if result["recovery"] == "pending":
            result["recovery_note"] = detail + " 保留原值待核实，禁止重复提交。"
            if result["actual"] == "未执行":
                result.update(verdict="error", actual=detail)
        else:
            result["actual"] = detail
    problem = (result["verdict"] != "passed" or result["recovery"] in {"conflict", "failed", "pending"}
               or result.get("document_status", 0) >= 400)
    diagnostics = []
    if (capture or problem) and not result["photos"] and item:
        with suppress(BrowserTaskError, Error):
            if image := photo(worker._active(), item, "当前控件现场", diagnostics=diagnostics):
                result["photos"].append(image)
    if (capture or problem) and not result["photos"]:
        reason = diagnostics[-1] if diagnostics else "当前控件已无法唯一定位"
        result["image_note"] = reason + "，未保留整页图片。"
    if not capture and not problem:
        result["photos"] = []
    if not result["object_ids"] and not spec["conversation"]:
        result["object_note"] = ("按页面实际读取的接口与记录编号定位，编号未公开。" if baseline.get("record")
                                 else "页面未提供可安全公开的对象编号，按已核实的原地址和表单定位。")
    return result
