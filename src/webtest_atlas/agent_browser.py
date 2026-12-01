"""一个运行使用一个真实浏览器，以页面快照中的临时引用操作当前控件。"""

import html
import ipaddress
import json
import os
import re
import sys
from contextlib import ExitStack, suppress
from urllib.parse import quote, quote_plus, urlsplit
from uuid import uuid4

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeoutError, sync_playwright

from .agent_transport import BrowserTaskError, call_worker, launch_worker, serve


_STALE = "页面或控件已经变化，请重新观察当前页面，再按新的控件引用继续。"
_PRIVATE = "请在当前登录页面通过本机身份卡填写账号或密码。"
_REF = re.compile(r"\[ref=((?:f\d+)?e\d+)\]")
_NODE = re.compile(r'^\s*-\s+([\w-]+)(?:\s+"((?:[^"\\]|\\.)*)")?')
_WEB_URL = re.compile(r"""https?://[^\s<>"'\]]+""", re.I)
_EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[a-z]{2,}", re.I)
_TOKEN = re.compile(r"(?i)\b(?:bearer\s+[^\s]+|eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+)")
_SNAPSHOT_SIZE = 20000

# 仅用固定代码判断模型指认的输入控件用途；不采集表单值，不猜测接收请求的地址。
_FIELD_INFO = r"""el => {
    const type = (el.type || '').toLowerCase();
    const auto = (el.autocomplete || '').toLowerCase();
    const labels = Array.from(el.labels || [], label => label.innerText).join(' ');
    const hint = [el.name, el.id, el.placeholder, el.getAttribute('aria-label'), labels, auto].join(' ');
    const text = el.tagName === 'INPUT' && ['text', 'email', 'tel', 'number', 'search'].includes(type);
    const form = el.form || el.closest('[role="dialog"]') || el.ownerDocument.body;
    const hasPassword = !!form.querySelector('input[type="password"]');
    const loginText = [el.ownerDocument.title, location.pathname, (form.innerText || '').slice(0, 4000)].join(' ');
    const namedLogin = /登录|登陆|sign[ -]?in|log[ -]?in|authentication/i.test(loginText);
    const account = type === 'tel' || /user.?name|account|e-?mail|phone|mobile|手机号|手机号码|邮箱|帐户|账号|账户|用户名|登录名/i.test(hint);
    const challenge = /one-time-code|otp|verification.?code|验证码|短信码/i.test(hint);
    const isPrivatePassword = el.tagName === 'INPUT' && (type === 'password' || auto === 'current-password');
    return {
        password: isPrivatePassword && auto !== 'new-password',
        account: text && !challenge && (auto === 'username' || hasPassword || (account && namedLogin)),
        privateInput: isPrivatePassword || (text && !challenge && (auto === 'username' || (account && (hasPassword || namedLogin)))),
        challenge,
        editable: el.isConnected && !el.disabled && !el.readOnly && el.getClientRects().length > 0
    };
}"""


def _origin(url: str) -> str:
    """仅返回浏览器来源，避免将页面路径、单点登录参数或片段带给模型。"""
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None or parts.password is not None:
            return ""
        host = parts.hostname
        if ":" in host:
            host = f"[{host}]"
        port = parts.port
        suffix = f":{port}" if port and port != (443 if parts.scheme == "https" else 80) else ""
        return f"{parts.scheme}://{host}{suffix}"
    except ValueError:
        return ""


def _private_origin(url: str) -> str:
    """账号和密码仅可在 HTTPS 登录上下文或本机回环验收站填写。"""
    origin = _origin(url)
    if origin.startswith("https://"):
        return origin
    host = urlsplit(origin).hostname or ""
    if host == "localhost" or host.endswith(".localhost"):
        return origin
    try:
        if ipaddress.ip_address(host).is_loopback:
            return origin
    except ValueError:
        pass
    raise BrowserTaskError("该登录控件未处于 HTTPS 或本机回环页面，无法填写身份。")


def _secret_forms(values) -> set[str]:
    """准备网页文本、ARIA 转义和常见 URL 编码中可能出现的凭据形式。"""
    forms = set()
    for value in values:
        if isinstance(value, str) and value:
            forms.update((value, value.upper(), value.lower(), html.escape(value),
                          quote(value, safe=""), quote_plus(value, safe=""),
                          json.dumps(value, ensure_ascii=False)[1:-1], json.dumps(value)[1:-1]))
    return forms


class _Session:
    """工作进程独占页面、最新快照引用、已核实的私有控件和需要遮盖的值。"""

    def __init__(self, resources: ExitStack):
        """只在收到已验证的启动指令后创建 Chromium。"""
        self.resources = resources
        self.context = None
        self.entry_url = None
        self.login_method = None
        self.tabs = {}
        self.tab = 0
        self.observed_page = None
        self.clicked_link = None
        self.redirects = {}
        self.protected_url = None
        self.pending_origin = None
        self.generation = 0
        self.refs = {}
        self.pending = {}
        self.secrets = set()
        self.query_values = set()

    def _mask_entered_code(self, source, value):
        """只在本机内存遮盖本人输入的验证码，防止站点在标题或提示中回显原值。"""
        if isinstance(value, str) and 4 <= len(value) <= 32 and _origin(source["frame"].url):
            self.secrets.update(_secret_forms((value,)))

    def _observe_code_input(self):
        """记录明确验证码控件的真人输入供脱敏，覆盖分格输入和填写后立即跳转的页面。"""
        binding = "__atlas_mask_" + uuid4().hex
        self.context.expose_binding(binding, self._mask_entered_code)
        self.context.add_init_script("""(() => {
            const mask = window[BINDING], info = FIELD_INFO;
            document.addEventListener('input', event => {
                const el = event.composedPath()[0];
                if (!event.isTrusted || !(el instanceof HTMLInputElement) || !info(el).challenge) return;
                let value = el.value;
                if (el.maxLength === 1) {
                    const fields = (el.form || el.parentElement)?.querySelectorAll('input[maxlength="1"]') || [];
                    value = Array.from(fields).filter(field => info(field).challenge).map(field => field.value).join('');
                }
                if (value.length >= 4 && value.length <= 32) void mask(value);
            }, true);
        })()""".replace("BINDING", json.dumps(binding)).replace("FIELD_INFO", _FIELD_INFO))

    def _new_tab(self, page):
        """给弹窗及普通标签页分配本运行内稳定的编号，并跟进新开的页面。"""
        self.tab = max(self.tabs, default=0) + 1
        self.tabs[self.tab] = page

    def _navigation(self, request):
        """只记住已点击业务链接经 GET 重定向抵达的主页面，用于恢复原详情。"""
        if not self.clicked_link or not request.is_navigation_request() or request.redirected_from is None:
            return
        first = request
        while first.redirected_from is not None and first.method == "GET":
            first = first.redirected_from
        if first.method != "GET" or first.url != self.clicked_link.partition("#")[0]:
            return
        # 新弹窗的首个请求可能早于 Frame 建立；此时保留原始任务入口即可。
        with suppress(Error):
            frame = request.frame
            if frame.parent_frame is None:
                self.redirects[frame.page] = (request.url, self.clicked_link)

    def _active(self):
        """关掉弹窗后自动回到最近保留的标签页。"""
        opened = [key for key, page in self.tabs.items() if not page.is_closed()]
        if not opened:
            raise BrowserTaskError("这个任务的所有浏览器标签页都已关闭。")
        if self.tab not in opened:
            self.tab = opened[-1]
        return self.tabs[self.tab]

    def _text(self, value: str, *, semantic: bool = False) -> str:
        """遮盖任务已知凭据、会话值及网页中的敏感地址；动作名称另去除查询实参。"""
        for secret in sorted(self.secrets, key=len, reverse=True):
            value = value.replace(secret, "〔私密〕")
        if semantic:
            for term in sorted(self.query_values, key=len, reverse=True):
                value = value.replace(term, "〔查询条件〕")
        value = _WEB_URL.sub(lambda match: _origin(match[0]) or "〔地址〕", value)
        return _TOKEN.sub("〔令牌〕", _EMAIL.sub("〔邮箱〕", value))

    def _clear_refs(self):
        """一旦重新观察，先前卡片固定的控件与公开引用都失效。"""
        for element in self.pending.values():
            with suppress(Error):
                element.dispose()
        self.pending.clear()
        self.pending_origin = None
        self.refs.clear()

    def _mask_identity(self, storage_state, secrets):
        """收集授权账号及会话状态中的敏感值，用于所有公开观察和长期方法文本。"""
        self.secrets.update(_secret_forms(secrets))
        if storage_state:
            self.secrets.update(_secret_forms(item.get("value") for item in storage_state.get("cookies", [])))
            for origin in storage_state.get("origins", []):
                self.secrets.update(_secret_forms(item.get("value") for item in origin.get("localStorage", [])))

    def start(self, url: str, storage_state: dict | None = None, secrets=(), login_method=None) -> dict:
        """新建当前任务的隔离上下文，可装入已选账号的私有会话。"""
        if self.context is not None or not _origin(url):
            raise BrowserTaskError("请使用 HTTP 或 HTTPS 站点地址启动一个新任务。")
        channel = os.environ.get("WEBTEST_ATLAS_BROWSER_CHANNEL", "chrome")
        if channel not in {"chrome", "msedge", "chromium"}:
            raise BrowserTaskError("请检查本机 Chromium 浏览器通道配置。")
        if login_method == "verification_code" and storage_state is not None:
            raise BrowserTaskError("本次指定了验证码登录，请从新的站点登录页面开始。")
        self.login_method = login_method
        self._mask_identity(storage_state, secrets)
        self.entry_url = url
        driver = self.resources.enter_context(sync_playwright())
        browser = driver.chromium.launch(channel=channel, headless=os.getenv("WEBTEST_ATLAS_HEADED", "1") == "0",
                                         timeout=25000)
        self.resources.callback(browser.close)
        self.context = browser.new_context(storage_state=storage_state, accept_downloads=False)
        if self.login_method == "verification_code":
            self._observe_code_input()
        self.context.set_default_timeout(4000)
        self.context.on("page", self._new_tab)
        self.context.on("request", self._navigation)
        page = self.context.new_page()
        page.goto(url, wait_until="commit", timeout=25000)
        with suppress(PlaywrightTimeoutError):
            page.wait_for_load_state("domcontentloaded", timeout=2000)
        return self.observe()

    def observe(self, offset: int = 0) -> dict:
        """用 Playwright 的 AI 快照读取实际可访问内容，每次仅公开这一页快照的引用。"""
        page = self._active()
        if not _origin(page.url) and page.url != "about:blank":
            raise BrowserTaskError("当前标签页不是网站页面，请切回任务的网站标签页。")
        self._clear_refs()
        self.generation += 1
        self.observed_page = page
        text = page.aria_snapshot(mode="ai")
        lines, size, next_offset = [], 0, None
        for index, line in enumerate(text.splitlines()):
            if index < offset or line.lstrip().startswith("- /url:"):
                continue
            if size >= _SNAPSHOT_SIZE:
                next_offset = index
                break
            node, match = _NODE.match(line), None
            # 名称和普通文本可以包含形如 [ref=e2] 的内容，仅信任控件名之后的 ARIA 元信息。
            if node:
                separator = line.find(":", node.end())
                match = _REF.search(line, node.end(), separator if separator >= 0 else len(line))
            if match:
                public_ref = f"s{self.generation}:{match[1]}"
                role = node[1] if node else ""
                name = (node[2] or "") if node else ""
                self.refs[public_ref] = (match[1], role, name)
                # Playwright 默认在引用后附上输入值，公开文本只保留控件本身。
                end = line[match.end():]
                if role in {"textbox", "searchbox", "combobox", "spinbutton"}:
                    end = re.sub(r":.*$", "", end)
                line = self._text(line[:match.start()]) + f"[ref={public_ref}]" + self._text(end)
            else:
                line = self._text(line)
            lines.append(line[:_SNAPSHOT_SIZE])
            size += len(lines[-1]) + 1
        tabs = [{"id": key, "title": self._text(p.title())[:220], "origin": self._text(_origin(p.url))}
                for key, p in self.tabs.items() if not p.is_closed()]
        observation = {"title": self._text(page.title())[:220], "origin": self._text(_origin(page.url)),
                       "tab": self.tab, "tabs": tabs, "snapshot": "\n".join(lines), "next_offset": next_offset}
        if self.login_method:
            observation["login_method"] = self.login_method
        return observation

    def _control(self, ref: str):
        """只接受最近一次公开快照中的控件引用，拒绝页面选择器及任意表达式。"""
        entry = self.refs.get(ref)
        page = self._active()
        if entry is None or page is not self.observed_page:
            raise BrowserTaskError(_STALE)
        native, role, name = entry
        return page.locator(f"aria-ref={native}"), role, name

    def action(self, action: str, ref: str | None = None, value: str | None = None, tab: int | None = None) -> dict:
        """执行一次模型选定的页面动作，再返回真实的新页面和可复用的动作语义。"""
        if action == "observe":
            if value is not None and not str(value).isdigit():
                raise BrowserTaskError("请使用上一份观察给出的下一段位置。")
            return self.observe(int(value or 0))
        page = self._active()
        role, name = "", ""
        if action in {"click", "fill", "press", "select"}:
            control, role, name = self._control(ref)
            if action == "click":
                if role == "link":
                    href = control.evaluate("el => el.closest('a[href]')?.href || ''")
                    self.clicked_link = href if _origin(href) else None
                control.click(timeout=6500)
            elif action == "fill":
                info = control.evaluate(_FIELD_INFO)
                if info["challenge"]:
                    raise BrowserTaskError("请在任务浏览器中完成人工验证，然后从原对话继续。")
                if value is None or info["privateInput"]:
                    raise BrowserTaskError(_PRIVATE)
                if value:
                    self.query_values.add(value)
                control.fill(value)
            elif action == "select":
                if not isinstance(value, str):
                    raise BrowserTaskError("请提供页面上要选择的选项文字。")
                control.select_option(label=value)
            else:
                if value not in {"Enter", "Tab", "Escape", "Space", "ArrowDown", "ArrowUp",
                                 "ArrowLeft", "ArrowRight", "Home", "End", "PageDown", "PageUp"}:
                    raise BrowserTaskError("请使用页面导航或确认按键。")
                control.press(value)
        elif action == "select_tab":
            if tab not in self.tabs or self.tabs[tab].is_closed():
                raise BrowserTaskError("该标签页已关闭，请重新观察可用标签页。")
            self.tab = tab
            self.tabs[tab].bring_to_front()
        elif action == "back":
            page.go_back(wait_until="commit", timeout=15000)
        elif action == "reopen_entry":
            # 登录页有时重定向到首页，原详情从未进入后退历史；只重开这次任务的原入口。
            page.goto(self.entry_url, wait_until="commit", timeout=15000)
        elif action == "scroll":
            if ref:
                control, role, name = self._control(ref)
                control.scroll_into_view_if_needed()
            else:
                page.mouse.wheel(0, -700 if value == "up" else 700)
        else:
            raise BrowserTaskError("当前浏览器操作不受支持。")
        try:
            observed = self.observe()
        except Error:
            raise BrowserTaskError("已操作所选控件，暂时无法读取变化后的页面，请先重新观察当前任务。") from None
        observed["performed"] = {"action": action, "role": role, "name": self._text(name, semantic=True)[:240]}
        return observed

    def _target(self, ref, kind):
        """检查真实控件类型和所属文档，保存精确元素防止等待卡片时重定向或替换。"""
        control, _, _ = self._control(ref)
        element = control.element_handle(timeout=1500)
        if element is None:
            raise BrowserTaskError(_STALE)
        info = element.evaluate(_FIELD_INFO)
        owner = element.owner_frame()
        if not owner or not info[kind] or not info["editable"]:
            element.dispose()
            raise BrowserTaskError("所选控件与登录字段不符，请重新观察并选择账号或密码框。")
        try:
            return element, _private_origin(owner.url)
        except BrowserTaskError:
            element.dispose()
            raise

    def inspect(self, username_ref=None, password_ref=None) -> str:
        """从浏览器读取填写来源，供本机卡片显示；不读取账号或密码。"""
        if self.login_method == "verification_code" and password_ref:
            raise BrowserTaskError("本次使用验证码登录，请选择手机号或邮箱框。验证码由本人在站点窗口填写。")
        pairs = [(r, kind) for r, kind in ((username_ref, "account"), (password_ref, "password")) if r]
        if not pairs or len(set(ref for ref, _ in pairs)) != len(pairs):
            raise BrowserTaskError("请分别指出当前登录步骤显示的账号框或密码框。")
        targets, origins = {}, set()
        try:
            for ref, kind in pairs:
                element, origin = self._target(ref, kind)
                targets[ref] = element
                origins.add(origin)
            if len(origins) != 1:
                raise BrowserTaskError("两个字段位于不同登录页面，请分别确认当前步骤的填写来源。")
            for old in self.pending.values():
                old.dispose()
            self.pending = targets
            self.pending_origin = origins.pop()
            page = self._active()
            redirected = self.redirects.get(page)
            self.protected_url = (redirected[1] if redirected and redirected[0] == page.url.partition("#")[0]
                                  else self.entry_url)
            return self.pending_origin
        except (Error, BrowserTaskError):
            for element in targets.values():
                element.dispose()
            raise

    def fill_private(self, username: str, password: str | None, expected_origin: str,
                     username_ref=None, password_ref=None) -> dict:
        """仅填写刚才核实且仍然挂载在同一来源的精确元素，之后只返回脱敏观察。"""
        fields = [(ref, kind, value) for ref, kind, value in
                  ((username_ref, "account", username), (password_ref, "password", password)) if ref]
        if not fields or set(self.pending) != {ref for ref, _, _ in fields}:
            raise BrowserTaskError(_STALE)
        self.secrets.update(_secret_forms((username, password)))
        for ref, kind, value in fields:
            pinned = self.pending[ref]
            owner = pinned.owner_frame()
            info = pinned.evaluate(_FIELD_INFO)
            if not owner or _private_origin(owner.url) != expected_origin or not info[kind] or not info["editable"]:
                raise BrowserTaskError(_STALE)
            pinned.fill(value, timeout=3000)
        result = self.observe()
        result["performed"] = {"action": "fill_private", "role": "textbox", "name": "本机身份填写"}
        return result

    def restore(self, storage_state: dict, secrets) -> dict:
        """在已核实登录来源的原上下文恢复选中身份，使用 GET 重新读取原业务目标。"""
        if self.login_method == "verification_code":
            raise BrowserTaskError("本次指定了验证码登录，请继续当前页面上的验证。")
        if not self.pending or self._active() is not self.observed_page:
            raise BrowserTaskError(_STALE)
        for element in self.pending.values():
            owner = element.owner_frame()
            if (not owner or _private_origin(owner.url) != self.pending_origin
                    or not element.evaluate("el => el.isConnected")):
                raise BrowserTaskError(_STALE)
        self._mask_identity(storage_state, secrets)
        page, tab = self._active(), self.tab
        target = self.protected_url
        self._clear_refs()
        self.context.set_storage_state(storage_state)
        self.tab = tab
        page.goto(target, wait_until="commit", timeout=15000)
        with suppress(PlaywrightTimeoutError):
            page.wait_for_load_state("domcontentloaded", timeout=2000)
        return self.observe()

    def dispatch(self, operation: str, arguments: dict):
        """分派有限的本地指令，阻断带有 URL、输入值或调用栈的驱动错误。"""
        try:
            if operation == "start":
                return self.start(**arguments)
            if operation == "action":
                return self.action(**arguments)
            if operation == "inspect":
                return self.inspect(**arguments)
            if operation == "private":
                return self.fill_private(**arguments)
            if operation == "state" and self.context:
                return self.context.storage_state()
            if operation == "restore" and self.context:
                return self.restore(**arguments)
            if operation == "method" and self.context:
                return self._text(arguments["method"], semantic=True)
            if operation == "close":
                return True
        except (Error, OSError, TypeError, ValueError, OverflowError):
            if operation in {"private", "inspect", "action"}:
                raise BrowserTaskError(_STALE) from None
            raise BrowserTaskError("浏览器未能打开或读取此站点，请检查站点与本机 Chromium 后重试。") from None
        raise BrowserTaskError("此任务没有可继续操作的浏览器。")


def start_browser(url: str, *, storage_state: dict | None = None, secrets=(), login_method=None) -> tuple[dict, dict]:
    """启动独占运行的 Chromium，向可信调用端返回本机能力和可向模型公开的观察。"""
    handle = launch_worker()
    try:
        observed = call_worker(handle, "start", url=url, storage_state=storage_state, secrets=secrets, login_method=login_method)
        return handle, observed
    except BrowserTaskError:
        with suppress(BrowserTaskError):
            close_browser(handle)
        raise


def browser_action(handle: dict, action: str, *, ref=None, value=None, tab=None) -> dict:
    """在原任务中执行一次已授权的观察或页面动作，操作后自动返回新观察。"""
    return call_worker(handle, "action", action=action, ref=ref, value=value, tab=tab)


def inspect_private(handle: dict, *, username_ref=None, password_ref=None) -> str:
    """让可信端核对本机身份卡需要展示的真实登录来源。"""
    return call_worker(handle, "inspect", username_ref=username_ref, password_ref=password_ref)


def fill_private(handle: dict, *, username_ref=None, password_ref=None, username: str, password: str | None,
                 expected_origin: str) -> dict:
    """通过私有本机连接填入用户确认的字段，返回与普通操作相同的脱敏观察。"""
    return call_worker(handle, "private", username_ref=username_ref, password_ref=password_ref,
                       username=username, password=password, expected_origin=expected_origin)


def export_state(handle: dict) -> dict:
    """仅供可信端将已确认身份的会话保存到该账号的本机加密存储。"""
    return call_worker(handle, "state")


def restore_session(handle: dict, *, storage_state: dict, secrets=()) -> dict:
    """将一个已选账号的获准会话装回原任务，并重新观察此前的业务 GET 目标。"""
    return call_worker(handle, "restore", storage_state=storage_state, secrets=secrets)


def clean_method(handle: dict, method: str) -> str:
    """持久化查询方法前去除本次实际输入、身份秘密和完整临时网址。"""
    return call_worker(handle, "method", method=method)


def close_browser(handle: dict) -> None:
    """结束该运行，释放 Chromium 及工作进程持有的私有状态。"""
    call_worker(handle, "close")


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    with ExitStack() as stack:
        serve(_Session(stack).dispatch)
