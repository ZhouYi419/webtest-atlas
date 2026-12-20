"""重新进入业务记录、核实原对象与身份；只保存能在同一站点重验的只读导航。"""

import re
from contextlib import contextmanager, suppress
from time import monotonic
from typing import NamedTuple
from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout

from .action_evidence import business_fields
from .agent_transport import ControlDenied
from .auth_receivers import origin
from .browser_controls import CONTROL_INFO, check_write
from .document_read import direct_path, failure_reason, reopen_document
from .functional_dom import forms, identity, inspect_group, restricted, same_object, wait_for_controls
from .functional_files import capture_original
from .functional_record import bind_record, cached_edit_only
from .functional_route import confirmed_target


class _Entry(NamedTuple):
    """当前标签内实走的只读动作，菜单同时保留可核实的图标外文案。"""

    tab: int
    source: str
    target: str
    action: str
    role: str
    name: str
    caption: str
    menu_only: bool = False


def menu_caption(control, name):
    """只接受可证明由一个前置图标和完整可见文案组成的名称，避免按空格猜测业务名称。"""
    with suppress(Error):
        parts = control.evaluate(r"""el => {
            const icons=el.querySelectorAll('img[alt],[role=img][aria-label]');
            if (icons.length!==1 || el.hasAttribute('aria-label') || el.hasAttribute('aria-labelledby')) return null;
            const icon=icons[0];
            return [(icon.getAttribute('aria-label')||icon.alt||'').trim(), el.innerText.trim().replace(/\s+/g,' ')];
        }""", timeout=1200)
        if parts:
            icon, text = parts
            if icon and text and name in {icon + text, icon + " " + text}:
                return text
    return ""


def remember_entry(worker, source, target, action, role, name, caption=""):
    """只记本标签实走的只读入口。文案与图标的组合仅在原名和文案均可公开时用于重进。"""
    trail = worker.functional_trail
    if trail and (trail[-1].tab != worker.tab or trail[-1].target != source):
        trail.clear()
    if (action not in {"hover", "click"} or not name or restricted(name)
            or role not in {"menuitem", "button", "link", "img", "tab"}
            or worker.login_posts is not None or worker._text(name) != name
            or any(r.method not in {"GET", "HEAD"} for r in worker.action_requests or {})
            or source != target and (action != "click" or role not in {"menuitem", "tab"}
                                    or origin(source) != origin(target)
                                    or any(r.is_navigation_request() for r in worker.action_requests or {}))):
        if source != target or action == "click":
            trail.clear()
        return
    if action == "hover" and role == "img":
        trail.clear()
    if caption and (restricted(caption) or worker._text(caption) != caption):
        caption = ""
    worker.functional_trail = [*trail[-3:], _Entry(worker.tab, source, target, action, role, name, caption)]


def values(group):
    """比较同一表单全部可读字段，不把按钮文案、空值与未选状态混为一谈。"""
    return {k: v["value"] for k, v in group["controls"].items() if v["type"] != "button"}


def changes(first, current):
    """同时比较可见值与同一接口回填的选项编码，避免看起来未变时误报已恢复。"""
    left, right = values(first), values(current)
    changed = {k for k in left.keys() | right.keys() if left.get(k) != right.get(k)}
    before = first.get("record", {}).get("selected", {})
    after = current.get("record", {}).get("selected", {})
    for label, item in first["controls"].items():
        key = item.get("binding")
        if before.get(key) != after.get(key):
            changed.add(label)
    return sorted(changed)


def same_controls(first, current):
    """防止同名控件在授权后换绑不同字段或改变填写边界。"""
    # 组件可在重新挂载时分配新 DOM id。只有缺少明确字段名时才使用 id 本身作为 binding。
    keys = ("name", "type", "binding", "native", "required", "min", "max", "pattern", "minLength", "maxLength",
            "accept", "maxWidth", "maxHeight", "maxBytes", "multiple", "step", "choices", "readonly", "ambiguous")
    def shape(group):
        """只比较影响测试对象及输入的结构，忽略动态状态与提示。"""
        return {k: [c.get(key) for key in keys] for k, c in group["controls"].items() if c["type"] != "button"}
    return shape(first) == shape(current) and first["autosave"] == current["autosave"]


def assert_original(first, current):
    """写前区分身份、对象与原值冲突，不向报告输出变更后的数据。"""
    assert_object(first, current)
    if not same_controls(first, current):
        raise ControlDenied("表单字段、提交绑定或输入约束已变化，未覆盖新的状态。")
    if first["version"] != current["version"] or changes(first, current):
        raise ControlDenied("原值或记录版本已变化，未覆盖新的状态。")


def assert_object(first, current, *, page=None, submitted=None):
    """调整待授权计划与独立回读都要核实原接口、记录及随附资料，不能只比较同一页的标题与字段。"""
    if first["identity"] != current["identity"] and not (
            page is not None and cached_edit_only(page, first, current, submitted)):
        raise ControlDenied("登录身份已变化，未继续操作。")
    if not same_object(first, current):
        raise ControlDenied("原业务对象、标签或接收方已变化，未向新对象写入。")
    old, new = first.get("record", {}), current.get("record", {})
    if current.get("record_error") or any(old.get(k) != new.get(k) for k in ("object", "url", "echoes", "save_key")):
        raise ControlDenied("原记录的读取接口、对象或随附资料已变化或未能重新核实，未继续操作。")


def snapshot(worker, spec, *, previous=None, reload=False, submitted=None, loading_parts=None):
    """取私有快照。续等时先核实加载中已出现的每一项，再按完整身份、记录及实测回填判定。"""
    page = worker._active()
    if reload and previous:
        return revisit(worker, spec, previous, preflight=True)
    group = inspect_group(worker, spec)
    group["object_ids"] = business_fields(group["ids"], worker._text, secrets=worker.secrets)
    if not spec.get("conversation"):
        bind_record(worker, group, autosave=spec["autosave"])
    current_parts = set() if loading_parts else None
    group["identity"] = identity(page, group, storage_parts=current_parts)
    # 允许晚到的存储项，不能接受加载期间换过账号或凭据、随后又还原的页面。
    if loading_parts and not loading_parts <= current_parts:
        raise ControlDenied("重进加载期间登录身份已变化，未继续操作。")
    target = confirmed_target(group)
    group["receiver"] = origin(target or group["url"])
    # 已核实的异源路径可含与表单及回执匹配的公开主键，只在本机卡完整展示。
    if target and group.get("record") and group["receiver"] != origin(group["url"]):
        group["receiver_path"] = urlsplit(target).path
    else:
        group["receiver_path"] = worker._request_path(target) if target else ""
    if previous:
        assert_object(previous, group, page=page, submitted=submitted)
    capture_original(page, group)
    return group


def _remaining(deadline):
    """多次挂载共享等待上限，Playwright 的零超时表示无限等待，不能传零。"""
    return max(1, int((deadline - monotonic()) * 1000))


def _locator(page, entry):
    """完整匹配同角色原名。已核实图标时只允许它与文字间距变化或缺失，不接受新前缀。"""
    if entry.caption:
        icon = entry.name[:-len(entry.caption)].rstrip()
        name = re.compile(r"^(?:" + re.escape(icon) + r" ?)?" + re.escape(entry.caption) + r"$")
        return page.get_by_role(entry.role, name=name)
    return page.get_by_role(entry.role, name=entry.name, exact=True)


@contextmanager
def _guard_entry(page, entry, control, deadline):
    """绑定与核验同一个节点。若页面再度挂载，绝不把本次操作交给同名替代节点。"""
    if page.url != entry.source or restricted(entry.name):
        raise ControlDenied("重进入口所在页面已变化，未操作其他页面。")
    if control.count() != 1:
        raise ControlDenied("重进时原入口不唯一，未选择其他同名控件。")
    node = control.element_handle(timeout=_remaining(deadline))
    if not node:
        raise ControlDenied("重进时原入口已消失。")
    try:
        if node.evaluate("""el => !!el.closest('form,input,[contenteditable=true],[download],[form],[formaction]')
              || !!el.closest('a[href]') && !el.closest('a[href]').getAttribute('href').startsWith('#')"""):
            raise ControlDenied("重进时原入口不再是只读导航。")
        if entry.caption and " ".join(node.inner_text().split()) != entry.caption:
            raise ControlDenied("重进时菜单可见文案变化，未操作其他入口。")
        check_write(node.evaluate(CONTROL_INFO, [None, False]), entry.name, test_entry=entry.action == "click")
        yield node
    finally:
        node.dispose()


def _hover(page, entry, deadline, *, reenter=False):
    """重挂载可能丢失首次移入事件。再次悬停前先移出视口，确保产生真实的鼠标进入事件。"""
    control = _locator(page, entry)
    try:
        if reenter:
            page.mouse.move(-1, -1)
        control.first.wait_for(state="visible", timeout=_remaining(deadline))
        with _guard_entry(page, entry, control, deadline) as node:
            node.hover(timeout=_remaining(deadline))
    except Error as exc:
        raise ControlDenied("重进时原悬停入口未出现或不可操作，未点击菜单。") from exc


def _click_entry(page, entry, trigger, deadline):
    """仅在试探阶段恢复丢失的悬停。真实点击和后续路由核对各执行一次，失败也不重发。"""
    control = _locator(page, entry)
    # 对仍可见的菜单只等遮罩消失。逐次增加观察窗口，避免持续移开指针打断正常的延迟展开。
    seen = False
    windows = (850, 1800, 3400, None) if trigger else (None,)
    for window in windows:
        budget = min(deadline, monotonic() + window / 1000) if window else deadline
        try:
            control.first.wait_for(state="visible", timeout=_remaining(budget))
            seen = True
            if control.count() != 1:
                raise ControlDenied("重进时菜单入口不唯一，未点击。")
            control.click(trial=True, timeout=_remaining(budget))
            break
        except PlaywrightTimeout as exc:
            visible = control.first.is_visible()
            if not window or monotonic() >= deadline:
                reason = "已出现但无法操作，请检查遮挡或禁用状态" if visible else ("展开后已关闭" if seen else "未出现")
                raise ControlDenied(f"重进时菜单入口{reason}，未点击。") from exc
            if not visible:
                _hover(page, trigger, deadline, reenter=True)
        except Error as exc:
            raise ControlDenied("重进时菜单入口发生变化，未点击。") from exc
    try:
        with _guard_entry(page, entry, control, deadline) as node:
            node.click(timeout=_remaining(deadline))
    except Error as exc:
        raise ControlDenied("重进时未能确认菜单点击结果，未重复点击。") from exc
    if entry.source != entry.target:
        try:
            page.wait_for_function("target => location.href===target", arg=entry.target,
                                   timeout=_remaining(deadline)).dispose()
        except Error as exc:
            raise ControlDenied("重进已点击菜单，但未到达原业务地址，未重复点击。") from exc


_PANEL_SECONDS = 25


class _PanelTimeout(ControlDenied):
    """只表示等待超时，其他拒绝分支不参与后续等待。"""


class _NoForm(_PanelTimeout):
    """独立文档在等待结束后没有任何业务表单，与字段、回填或对象不匹配分开处理。"""


def _open_panel(page, saved, trail, *, cleared, deadline):
    """在同一重进预算里等原控件挂载和回填，导航期间写请求保持关闭。"""
    trigger = None
    for entry in trail:
        if page.url == saved["url"] and any(
                group["form"] == saved["form"] and values(saved).keys() <= values(group).keys()
                for group in forms(page)):
            break
        if page.url != entry.source:
            raise ControlDenied("重进入口所在页面已变化，未操作其他页面。")
        if entry.action == "hover":
            _hover(page, entry, deadline)
            trigger = entry
        else:
            _click_entry(page, entry, trigger, deadline)
            trigger = None
    try:
        if not trail:
            page.wait_for_load_state("domcontentloaded", timeout=_remaining(deadline))
        wait_for_controls(page, saved, timeout=_remaining(deadline), cleared=cleared)
    except PlaywrightTimeout as exc:
        groups = forms(page)
        candidates = [g for g in groups if g["form"] == saved["form"]]
        if page.url != saved["url"]:
            reason = "页面已离开原业务地址"
        elif not groups:
            raise _NoForm("重进等待超时，页面未出现业务表单。") from exc
        elif not candidates:
            reason = "尚未出现原表单"
        elif any(g["busy"] for g in candidates):
            reason = "原表单仍在加载"
        elif not any(values(saved).keys() <= values(g).keys() for g in candidates):
            reason = "原表单的字段未全部出现"
        else:
            reason = "原表单的控件类型或回填状态未就绪"
        raise _PanelTimeout(f"重进等待超时，{reason}。") from exc


def _reentry_trail(worker, saved):
    """独立路径直接重读，只保留到达该地址后用于打开同页编辑区的动作。"""
    trail = worker.functional_trail
    url = saved["url"]
    if not trail or trail[-1].tab != saved["tab"] or trail[-1].target != url:
        return []
    target = urlsplit(url)
    # 前端锚点、查询参数和潜在动作地址不推断为独立页面，按首次成功的只读入口展开。
    if trail[-1].menu_only or not direct_path(url):
        return trail
    for index in range(len(trail) - 1, -1, -1):
        entry = trail[index]
        if entry.target == url and urlsplit(entry.source).path != target.path and origin(entry.source) == origin(url):
            return trail[index + 1:]
    return trail


def _check_retry(worker, page, saved, *, waiting=False):
    """任何额外导航前严格比较完整身份。仅在原文档被动等待时，将未完成的存储比对留到原表单回填。"""
    if (page != worker._active() or worker.tab != saved["tab"] or page != worker.observed_page
            or page.url != saved["url"] or worker.business_redirect or worker.business_navigation_error):
        raise ControlDenied("原地址或标签已变化，未再次导航。")
    parts = set() if waiting else None
    current = identity(page, saved, storage_parts=parts)
    if current["cookies"] != saved["identity"]["cookies"] or not waiting and current != saved["identity"]:
        raise ControlDenied("登录身份已变化，未继续操作。")
    if worker._human_verification(page) or page.locator(
            'input[type=password],input[autocomplete=one-time-code]').count():
        raise ControlDenied("重进时需要登录或本人验证。")
    # 同一文档的脚本可能尚未写回登录缓存，或已同步刚保存的字段。待回读后仍须通过 assert_object。
    return parts if current != saved["identity"] else None


def revisit(worker, spec, saved, *, cleared=None, preflight=False, submitted=None):
    """独立 GET 重读原业务页。仅在写前回退到原菜单，临时错误页只重读一次安全路径。"""
    page = worker._active()
    if worker.tab != saved["tab"] or origin(page.url) != origin(saved["url"]) or page != worker.observed_page:
        raise ControlDenied("原测试标签或来源已变化，不能改用其他窗口核对。")
    trail = _reentry_trail(worker, saved)
    start = trail[0].source if trail else saved["url"]
    old_origin = worker.business_origin
    worker.business_origin = origin(saved["url"])
    stage = "重进原页面"
    status = ""
    # 写前、保存后和恢复使用相同的文档预算，避免只在写前能等到异步回填。
    deadline = monotonic() + _PANEL_SECONDS
    try:
        direct = not trail and direct_path(start)
        code, deadline, retry_reason = reopen_document(worker, page, start, deadline, record=direct)
        # pushState 可能只改变地址栏。只有原菜单存在、直达明确不支持 GET 且没有表单时才回放一次。
        original = worker.functional_trail
        use_menu = (preflight and code in {404, 405} and start == saved["url"]
                    and len(trail) < len(original) and original[-1].tab == saved["tab"]
                    and original[-1].target == start and not forms(page))
        retry_status = None
        if use_menu:
            status = f"（重进主文档 HTTP {code}）"
            _check_retry(worker, page, saved)
            retry_status = code
            trail = original
            code, deadline, _ = reopen_document(worker, page, trail[0].source, deadline, retry=False)
        status = f"（重进主文档 HTTP {code}）" if code >= 400 else ""
        stage = "重进原编辑区"
        if trail:
            deadline = min(deadline, monotonic() + 10)
        loading = False
        loading_parts = None
        try:
            _open_panel(page, saved, trail, cleared=cleared, deadline=deadline)
        except _PanelTimeout as exc:
            # 脚本加载、挂载表单、接口回填可能串行。仍在途时留在同一文档，续等与补读互斥。
            if retry_reason or not direct or trail or code in {404, 405}:
                raise
            loading = worker.navigation_read.awaiting_panel(page, saved)
            if not loading and (not isinstance(exc, _NoForm) or code not in {500, 502, 503, 504}):
                raise
            loading_parts = _check_retry(worker, page, saved, waiting=loading)
            deadline = monotonic() + _PANEL_SECONDS * (3 if loading else 1)
            if not loading:
                retry_status = code
                code, deadline, _ = reopen_document(worker, page, start, deadline, retry=False)
                status = f"（重进主文档 HTTP {retry_status}，只读重试 HTTP {code}）"
            _open_panel(page, saved, trail, cleared=cleared, deadline=deadline)
        if page.url != saved["url"]:
            raise ControlDenied("重进未到达原业务地址。")
        # 只在用到附件时等原图解码，独立区域的进度条不影响编辑。
        if saved.get("attachment"):
            with suppress(PlaywrightTimeout):
                page.wait_for_function("""() => ![...document.images].some(n=>n.getClientRects().length&&!n.complete)""",
                                       timeout=2400).dispose()
        stage = "重进后核对原对象"
        group = snapshot(worker, spec, previous=saved, submitted=submitted, loading_parts=loading_parts)
        if use_menu:
            # 只在核对过原对象后固定这一条菜单路径，后续回读与恢复不再探测失败的直达地址。
            original[-1] = original[-1]._replace(menu_only=True)
        group["document_status"] = code
        if loading:
            group["reentry_note"] = "等原页面完成加载和字段回填，未重复导航"
        if retry_status:
            group["initial_document_status"] = retry_status
            method = "改用原菜单" if use_menu else "未出现表单，重读原地址"
            group["reentry_note"] = f"直达主文档 HTTP {retry_status}，{method}，主文档 HTTP {code}"
        if retry_reason:
            group["reentry_note"] = f"重进时{retry_reason}，只读重试一次。" + group.get("reentry_note", "")
        return group
    except ControlDenied as exc:
        raise ControlDenied(str(exc) + status) from exc
    except Error as exc:
        reason = worker.business_navigation_error or (failure_reason(exc) if stage == "重进原页面" else
                                                     "等待超时" if isinstance(exc, PlaywrightTimeout) else "页面不可读取")
        raise ControlDenied(f"{stage}时{reason.rstrip('。')}。" + status) from exc
    finally:
        worker.business_redirect = worker.business_navigation_error = None
        worker.business_origin = old_origin
