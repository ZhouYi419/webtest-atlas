"""对用户明确给出的网页入口执行一次受限的匿名 Chromium 读取。"""

import os
import re
import unicodedata
from time import monotonic
from typing import NotRequired, TypedDict
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from playwright.sync_api import Error, Locator, Page, Request, Route, TimeoutError as PlaywrightTimeoutError, sync_playwright

from .browser import PageFailure
from .site_config import _path


# 首读总时限覆盖文档与关键脚本；图片等附属资源各自限制等待时间。
_PAGE_BUDGET_MS = 30_000
_DOCUMENT_TIMEOUT_MS = 20_000
_RESOURCE_TIMEOUT_MS = 6_000
_LOGIN_RENDER_SECONDS = 8
_LOGIN_SHELL_SECONDS = 22


class LandingResult(TypedDict):
    """主文档的实际 HTTP 状态、可公开标题以及页面上可见的密码框。"""

    http_status: int
    title: str
    marker: str
    password_field: bool
    detail_url: NotRequired[str]


# 路径或页面标题含凭据标记、网址、长标识或常见个人联系方式时，不作为公开证据。
_SENSITIVE = re.compile(
    r"password|passwd|secret|token|session[_-]?id|bearer|cookie|api[_ -]?key|private[_ -]?key|"
    r"密钥|令牌|口令|验证码|密码\s*[:：=]|[A-Za-z0-9_-]{26,}|\d{7,}|[^\s@]+@[^\s@]+",
    re.IGNORECASE,
)
_SAFE_HEADING = re.compile(r"[\w .·•,，。!！?？|｜–—\-()（）「」《》【】&＆:：'’+＋]{1,80}")
_PRIVATE_HEADING = re.compile(
    r"\b(?:account|username|user(?:\s+name|\s+id)?|login\s+id)\s*[:=]|"
    r"(?:账号|账户|帐号|用户名|凭据|密码)(?:\s*[:=]|\s*[为是]|\s+\S)|"
    r"\b(?:mailto|tel|data|https?):|\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b|"
    r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b", re.IGNORECASE,
)


def _origin(url: str) -> tuple[str, str, int]:
    """按协议、国际化主机和有效端口识别同源，拒绝浏览器会另行解释的地址。"""
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None or "%" in parts.netloc:
        raise ValueError
    host = parts.hostname.encode("idna").decode("ascii").lower()
    if ":" not in host and not re.fullmatch(r"[a-z0-9.-]+", host):
        raise ValueError
    if parts.port == 0:
        raise ValueError
    return parts.scheme, host, parts.port or (443 if parts.scheme == "https" else 80)


def _entry_path(value: str) -> str:
    """编码普通路径及 Vue 路由，过滤可能夹带凭据、一次性令牌或查询的入口。"""
    path = _path(value)
    if _SENSITIVE.search(path) or not re.fullmatch(r"[/\w. ~\-]*", path):
        raise ValueError
    return quote(path, safe="/-._~")


def canonical_entry(url: str) -> str:
    """返回适合记忆的完整入口，保留无查询参数的普通路径和 Vue 哈希路由。"""
    try:
        if not isinstance(url, str):
            raise ValueError
        url = url.strip()
        if len(url) > 2048 or "?" in url:
            raise ValueError
        # 日常对话可以只写域名，补上 HTTPS 后仍按同一入口规则校验主机、路径和片段。
        if re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z][a-zA-Z0-9-]*(?::\d+)?(?:[/#].*)?", url):
            url = "https://" + url
        scheme, host, port = _origin(url)
        authority = f"[{host}]" if ":" in host else host
        if port != (443 if scheme == "https" else 80):
            authority += f":{port}"
        parts = urlsplit(url)
        fragment = _entry_path(parts.fragment) if parts.fragment else ""
        return urlunsplit((scheme, authority, _entry_path(parts.path or "/"), "", fragment))
    except ValueError:
        raise PageFailure("invalid_url", "请提供完整的 HTTP 或 HTTPS 页面地址。可保留普通路径或 #/ 路由，请移除凭据、查询及临时参数。") from None


def _public_text(value: str) -> str:
    """只返回短标题；可疑文本整段省略，避免截断后泄露部分凭据。"""
    text = " ".join(value.split())
    normalized = unicodedata.normalize("NFKC", text)
    if not _SAFE_HEADING.fullmatch(text) or _SENSITIVE.search(normalized) or _PRIVATE_HEADING.search(normalized):
        return ""
    return text


class _LandingTraffic:
    """在离线渲染上下文中只代理本页发起的同源只读请求，并逐跳校验重定向。"""

    def __init__(self, page: Page, url: str):
        """设置单页的来源和读取预算，跟踪主文档是否确实收到成功响应。"""
        self.page = page
        self.origin = _origin(url)
        self.deadline = monotonic() + _PAGE_BUDGET_MS / 1000
        self.last_document = monotonic()
        self.status = 0
        self.documents = 0
        self.requests = 0
        self.follow = ""
        self.request_fragment = urlsplit(url).fragment
        self.failure: PageFailure | None = None
        self.checking_agreement = False
        self.script_failed = False
        self.pending_scripts: set[Request] = set()
        self.last_script = 0.0
        page.on("request", self._track_script)
        page.on("requestfinished", self._settle_script)
        page.on("requestfailed", self._settle_script)
        page.context.route("**/*", self.handle)
        page.context.route_web_socket("**/*", lambda socket: socket.close())

    def allows(self, url: str) -> bool:
        """只允许与用户入口完全同源的 HTTP 请求。"""
        try:
            return _origin(url) == self.origin
        except (UnicodeError, ValueError):
            return False

    def timed_out(self) -> PageFailure:
        """从当前主文档的真实响应区分连接等待与渲染等待。"""
        if self.status:
            return PageFailure("render_timeout", f"入口页已返回 HTTP {self.status}，等待首屏内容超时，登录状态未判定。")
        return PageFailure("site_unreachable", "等待入口页的 HTTP 主文档响应超时，未取得可核实的页面内容。")

    def _track_script(self, request: Request) -> None:
        """记录当前主标签页的加载中脚本，避免在模块传输过程中误判没有登录方式。"""
        if request.resource_type == "script" and request.frame == self.page.main_frame:
            self.pending_scripts.add(request)

    def _settle_script(self, request: Request) -> None:
        """脚本结束后给动态导入及组件挂载留出时间，并记录浏览器实际报告的加载失败。"""
        if request in self.pending_scripts:
            self.pending_scripts.remove(request)
            self.last_script = monotonic()
            if request.failure:
                self.script_failed = True

    def timeout(self, limit: int = _PAGE_BUDGET_MS) -> int:
        """将本次请求的时限限制在整次首读的剩余预算内。"""
        remaining = int((self.deadline - monotonic()) * 1000)
        if remaining <= 0:
            raise self.timed_out()
        return min(remaining, limit)

    def handle(self, route: Route) -> None:
        """渲染器只收到逐项校验的响应，跨源主导航、写入或附属窗口无法出网。"""
        request = route.request
        main = request.resource_type == "document" and request.is_navigation_request()
        try:
            if self.checking_agreement and (main or request.method not in {"GET", "HEAD"}):
                raise PageFailure("unsupported_login", "勾选登录协议时页面尝试提交或跳转，已停止自动登录。")
            if self.failure or request.method not in {"GET", "HEAD"} or request.frame != self.page.main_frame:
                route.abort()
                return
            if not self.allows(request.url):
                if main:
                    raise PageFailure("out_of_scope", "页面尝试跳转到另一个来源，已在访问前停止。")
                route.abort()
                return
            if request.resource_type not in {"document", "script", "stylesheet", "image", "font", "xhr", "fetch"}:
                route.abort()
                return
            self.requests += 1
            if main:
                self.status = 0
                self.documents += 1
                if self.documents > 8:
                    raise PageFailure("unexpected_page", "站点重复导航，未能取得稳定页面。")
            if self.requests > 150:
                raise PageFailure("unexpected_page", "页面加载请求超出本次读取预算。")
            self._respond(route, main)
        except PageFailure as exc:
            self.failure = exc
            route.abort()
        except PlaywrightTimeoutError:
            if main:
                self.failure = self.timed_out()
            if not self.page.is_closed():
                route.abort()
        except Error:
            if main:
                self.failure = PageFailure("site_unreachable", "无法取得入口页响应。请检查地址、网络和证书后重试。")
            if not self.page.is_closed():
                route.abort()

    def _respond(self, route: Route, main: bool) -> None:
        """手工处理有限的同源 HTTP 跳转，保持浏览器地址和最终主文档一致。"""
        url = route.request.url
        for _ in range(8):
            if route.request.resource_type == "script":
                limit = _PAGE_BUDGET_MS
            else:
                limit = _DOCUMENT_TIMEOUT_MS if main else _RESOURCE_TIMEOUT_MS
            response = route.fetch(url=url, max_redirects=0, max_retries=0, timeout=self.timeout(limit))
            try:
                status = response.status
                location = response.headers.get("location", "")
                if status in {301, 302, 303, 307, 308} and location:
                    try:
                        url = urljoin(url, location)
                    except ValueError:
                        if main:
                            raise PageFailure("unexpected_page", "入口返回了无法解析的重定向地址。") from None
                        route.abort()
                        return
                    if not self.allows(url):
                        if main:
                            raise PageFailure("out_of_scope", "入口重定向到了另一个来源，已在跟随前停止。")
                        route.abort()
                        return
                    if not main:
                        continue
                    # 由主循环在真实目标地址重新导航，站点相对路径和 Vue 路由沿用正确的基址。
                    if "#" not in location:
                        fragment = urlsplit(self.page.url).fragment or self.request_fragment
                        if fragment:
                            url += "#" + fragment
                    self.follow = url
                    route.fulfill(status=200, content_type="text/html", body="<!doctype html>")
                    return
                headers = response.headers
                if main:
                    if status == 401:
                        raise PageFailure("login_required", "服务端返回 HTTP 401，此页面需要认证。")
                    if status == 403:
                        raise PageFailure("access_denied", "服务端返回 HTTP 403，拒绝了本次匿名访问，具体原因未确认。")
                    if not 200 <= status < 300:
                        raise PageFailure("http_error", f"入口页返回 HTTP {status}，请核对站点和路径。")
                    if headers.get("content-type", "").split(";", 1)[0].lower().strip() not in {"text/html", "application/xhtml+xml"}:
                        raise PageFailure("unexpected_page", "入口响应没有提供 HTML 页面。")
                    policy = "sandbox allow-scripts allow-same-origin; form-action 'none'; frame-src 'none'; worker-src 'none'; object-src 'none'; base-uri 'self'"
                    existing = headers.get("content-security-policy")
                    headers["content-security-policy"] = f"{existing}, {policy}" if existing else policy
                    headers["x-dns-prefetch-control"] = "off"
                    self.status = status
                    self.last_document = monotonic()
                elif route.request.resource_type == "script" and status >= 400:
                    self.script_failed = True
                route.fulfill(response=response, headers=headers)
                return
            finally:
                response.dispose()
        route.abort()

    def observe(self, url: str, *, expect_login: bool = False, detect_login: bool = False) -> LandingResult:
        """打开指定页面并给同源脚本一次短暂渲染时间，仅提取主文档的最少可见证据。"""
        heading = self.page.locator("h1:visible, [role=heading][aria-level='1']:visible").first
        password = self.page.locator("input[type=password]:visible")
        entry = url
        switched_document = 0
        switched_at = 0.0
        self.follow = url
        while True:
            if self.failure:
                raise self.failure
            self.timeout()
            if self.follow:
                url, self.follow = self.follow, ""
                self.request_fragment = urlsplit(url).fragment
                try:
                    # 浏览器接收主文档后即可观察 DOM，尾部脚本或样式仍可在后台加载。
                    self.page.goto(url, wait_until="commit", timeout=self.timeout())
                except Error:
                    if self.failure:
                        raise self.failure from None
                    raise
                continue
            if not self.allows(self.page.url):
                raise PageFailure("out_of_scope", "页面已离开获准入口的来源。")
            # 给未绘制标题或表单的应用外壳多一点时间，始终空白的页面仍能返回 HTTP 证据。
            elapsed = monotonic() - self.last_document
            if self.status and elapsed >= 1.0:
                document = self.documents
                titles = heading.all_inner_texts()
                has_password = bool(password.count())
                # 明确要求登录时，先出现的标题不能代表表单已经挂载；给异步控件有限时间。
                ready = titles or has_password or elapsed >= 2.5
                inspect_login = expect_login or (detect_login and (_login_path(self.page.url) or self.page.url != entry))
                if inspect_login and not has_password:
                    if switched_document != document and switch_password_mode(self.page):
                        switched_document = document
                        switched_at = monotonic()
                        continue
                    links = self.page.get_by_role("link", name=_LOGIN_LINK).count() if switched_document != document else 0
                    wait = monotonic() - switched_at if switched_document == document else elapsed
                    ready = links or wait >= _LOGIN_RENDER_SECONDS
                    if ready and not links and self.deadline - monotonic() > 1:
                        # 首屏只有应用壳时，模块下载和后续异步挂载可明显晚于页面标题。
                        shell = self.page.evaluate("!!document.querySelector('script[src]') && !document.body?.innerText.trim()")
                        if self.pending_scripts or monotonic() - self.last_script < 2 or (shell and elapsed < _LOGIN_SHELL_SECONDS):
                            ready = False
                if ready:
                    title = _public_text(self.page.title())
                    if not (title or titles or has_password) and self.page.evaluate("document.readyState") == "loading":
                        # HTML 解析可能被脚本阻塞；没有可公开文本时继续等本次主文档的渲染结果。
                        self.page.wait_for_timeout(80)
                        continue
                    result = LandingResult(
                        http_status=self.status, title=title,
                        marker=_public_text(titles[0]) if titles else "", password_field=has_password,
                    )
                    if self.failure:
                        raise self.failure
                    if self.status and document == self.documents and not self.follow:
                        return result
            self.page.wait_for_timeout(80)


_LOGIN_LINK = re.compile(r"^(?:(?:用户|账号|帐号|账户|会员)?登[录陆]|立即登[录陆]|去登[录陆]|sign[ -]?in|log[ -]?in)$", re.I)
_PASSWORD_MODE = re.compile(r"^(?:切换(?:到|至)?|使用)?(?:账号|帐号|账户)?密码登[录陆]$|^(?:sign in with password|password login)$", re.I)
LOGIN_FORM = "form:has(input[type=password]:visible):visible"
LOGIN_ACCOUNT = ":is(input[autocomplete~=username],input[type=email],input[type=tel],input:not([type]),input[type=text]):visible"
LOGIN_SUBMIT = ":is(button[type=submit],input[type=submit],button:not([type])):visible"
_LOGIN_BUTTON = re.compile(r"^\s*(?:(?:立即|安全|确认|用户|账号|账户|帐号)?\s*登\s*[录陆]|log\s*in|sign\s*in)\s*$", re.I)
_OTHER_ACCOUNT_ACTION = re.compile(r"注册|重[设置]|改密|修改密码|找回|创建账号|sign[ -]?up|register|reset|change password|create account", re.I)
_CHECKBOX = "input[type=checkbox],[role=checkbox]:not(:has(input[type=checkbox]))"
_LOGIN_TITLE = re.compile(r"(?:^|[\s|｜·:：–—-])(?:(?:用户|账号|账户|会员|管理员|系统|后台|统一)?登[录陆]"
                          r"|log[ -]?in|sign[ -]?in)(?:$|[\s|｜·:：–—-])", re.I)


def _login_path(url: str) -> bool:
    """识别普通路径及单页应用哈希路由中的独立登录页。"""
    parts = urlsplit(url)
    path = (parts.fragment if parts.fragment.startswith("/") else parts.path).rstrip("/").rsplit("/", 1)[-1]
    return bool(re.fullmatch(r"(?:log[ -]?in|sign[ -]?in|登录)(?:\.(?:html?|aspx?|php))?", path, re.I))


def switch_password_mode(page: Page) -> bool:
    """只点击唯一、明确的密码登录模式，跳过提交按钮、导航链接和单独的静态标题。"""
    candidates = (page.get_by_text(_PASSWORD_MODE).or_(page.get_by_role("tab", name=_PASSWORD_MODE))
                  .or_(page.get_by_role("button", name=_PASSWORD_MODE)))
    matches = candidates.evaluate_all("""elements => {
        const targets = new Map();
        for (const [index, el] of elements.entries()) {
            const target = el.closest('a,button,input,[role=tab],[role=button]') || el;
            if (!el.checkVisibility() || !el.getClientRects().length || target.closest('[hidden],[inert],[aria-disabled=true]') ||
                target.matches(':disabled,input') || target.closest('button[type=submit],button[type=reset]') ||
                target.closest('button')?.form && target.closest('button').type !== 'button') continue;
            const link = target.closest('a');
            if (link && ((link.hasAttribute('href') && link.getAttribute('href') !== '#') || link.target || link.hasAttribute('download'))) continue;
            if (!target.matches('button,a,[role=tab],[role=button]')) {
                // 一些站点用相邻的 div 或 span 实现页签，要求附近同时有另一种登录模式。
                if (!target.matches('div,span,li') || !/(?:验证码|短信|扫码)登[录陆]|(?:code|SMS) login/i
                    .test(target.parentElement?.parentElement?.innerText || '')) continue;
            }
            targets.set(target, index);
        }
        return Array.from(targets.values());
    }""")
    if len(matches) > 1:
        raise PageFailure("unsupported_login", "页面有多个可操作的密码登录切换入口，无法确定使用哪一个。")
    if not matches:
        return False
    candidates.nth(matches[0]).click(timeout=1500)
    return True


def _login_buttons(area: Locator, *, include_hidden: bool = False) -> Locator:
    """查找名称明确的登录按钮，包括网页赋予点击或键盘操作的普通容器。"""
    custom = "div[onclick],span[onclick],div[tabindex='0'],span[tabindex='0']"
    # 隐藏按钮可能还没有可访问名称，使用按钮自身的文字识别协议勾选后才显示的入口。
    candidates = area.locator(("button,[role=button]," if include_hidden else "") + custom).filter(has_text=_LOGIN_BUTTON)
    if not include_hidden:
        candidates = candidates.filter(visible=True)
    return area.get_by_role("button", name=_LOGIN_BUTTON, include_hidden=include_hidden).or_(candidates)


def _login_area(page: Page) -> Locator | None:
    """找到唯一密码框所属的表单，脚本页面则使用包含账号和操作控件的最近容器。"""
    password = page.locator("input[type=password]:visible")
    if password.count() != 1 or password.evaluate("el => el.autocomplete.includes('new-password')"):
        return None
    form = page.locator(LOGIN_FORM)
    if form.count() == 1:
        return form
    area = password.locator("..")
    gated_area = None
    while area.count():
        if area.locator(LOGIN_ACCOUNT).count():
            if _login_buttons(area, include_hidden=True).count():
                return area
            if gated_area is None and area.locator(_CHECKBOX).count():
                gated_area = area
        if area.evaluate("el => el === document.body"):
            break
        area = area.locator("..")
    return gated_area


# 识别与复选框直接关联的名称或独占一行的说明。完整文案必须只包含登录协议及同意措辞。
_AGREEMENT_STATE = r"""box => {
    if (!box.isConnected || box.checked || box.getAttribute('aria-checked') === 'true') return 'skip';
    const visible = node => node && node.checkVisibility() && node.getClientRects().length;
    const labels = Array.from(box.labels || []).filter(visible);
    const names = (box.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id));
    const texts = [box.getAttribute('aria-label'), ...names.filter(Boolean).map(el => el.innerText),
                   ...labels.map(el => el.innerText), box.innerText].filter(Boolean);
    // 页面也可能将协议链接与复选框并排放在独立容器中。遇到另一选项或输入框即停止扩大范围。
    let node = box.parentElement;
    for (let depth = 0; node && depth < 4; depth++, node = node.parentElement) {
        if (node.matches('form,main,body') ||
            node.querySelectorAll('input,button,[role=button],[role=checkbox]:not(:has(input[type=checkbox]))').length !== 1) break;
        if (visible(node) && node.innerText.trim()) texts.push(node.innerText);
    }
    const text = texts.join(' ').normalize('NFKC').toLowerCase();
    const terms = /用户协议|用户服务协议|服务协议|(?:用户|服务|使用)条款|隐私(?:政策|协议|条款)|terms (?:of (?:use|service)|and conditions)|privacy policy/g;
    if (!terms.test(text)) return 'skip';
    const rest = text.replace(terms, '').replace(/登录(?:您的|你的)?(?:帐户|账户|帐号|账号)?即表示(?:您|你)?同意|(?:我|本人)?(?:已|已经)?(?:仔细)?阅读|我同意|本人同意|已同意|同意|接受|遵守|以及|并|且|和|及|与|的/g, '')
        .replace(/\b(?:i|have|read|understand|acknowledge|agree|accept|to|the|our|and)\b/g, '')
        .replace(/[\s《》【】()「」〈〉“”"'。、，,.:：*&/]+/g, '');
    if (!visible(box) && !labels.length || box.closest('[hidden],[inert]')) return 'skip';
    if (rest) return 'mixed';
    if (box.matches(':disabled,[aria-disabled=true]') || box.closest('a,button:not([type=button])')) return 'unavailable';
    return 'pending';
}"""


def check_login_agreements(page: Page, *, click: bool = True) -> bool:
    """只在指定登录区域勾选普通协议；检查模式返回是否有待勾项，不操作网页。"""
    area = _login_area(page)
    if area is None:
        return False
    if area.get_by_role("button", name=_OTHER_ACCOUNT_ACTION).count() and not _login_buttons(area).count():
        return False
    boxes = area.locator(_CHECKBOX)
    pending = []
    for box in boxes.element_handles():
        state = box.evaluate(_AGREEMENT_STATE)
        if state == "mixed":
            raise PageFailure("unsupported_login", "登录勾选项还包含普通协议以外的内容，无法单独同意登录条款。")
        if state == "unavailable":
            raise PageFailure("unsupported_login", "登录协议勾选项当前不可操作，已停止自动登录。")
        if state == "pending":
            pending.append(box)
    if not click or not pending:
        return bool(pending)
    original = page.url
    for box in pending:
        if box.evaluate(_AGREEMENT_STATE) != "pending" or page.url != original:
            raise PageFailure("unsupported_login", "勾选协议时登录页面发生变化，已停止自动登录。")
        try:
            # 使用浏览器的可操作性检查和选中状态核对，避免点击遮挡控件或打开协议链接。
            box.check(timeout=1500)
        except Error:
            raise PageFailure("unsupported_login", "页面没有确认登录协议已勾选，已停止自动登录。") from None
    if page.url != original or any(box.evaluate(_AGREEMENT_STATE) != "skip" for box in boxes.element_handles()):
        raise PageFailure("unsupported_login", "页面没有确认登录协议已勾选，已停止自动登录。")
    return False


def _primary_login_form(page: Page) -> bool:
    """区分独立登录页和公开正文中的侧栏表单，只有前者自动进入凭据流程。"""
    if _login_path(page.url):
        return True
    headings = page.get_by_role("heading", level=1).all_inner_texts()
    if any(_LOGIN_TITLE.search(title) for title in [page.title(), *headings]):
        return True
    # 品牌页可能仅有产品名和登录表单，页脚和导航无关；有其他可见正文时保留匿名结果。
    area = _login_area(page)
    if area is None:
        return False
    return area.evaluate("""form => {
        if (form === document.body || form.matches('main,[role=main]')) return false;
        if (form.closest('aside, nav, header, footer, dialog, [role=complementary], [role=dialog]')) return false;
        const main = document.querySelector('main, [role=main]') || document.body;
        if (!main.contains(form)) return false;
        const walker = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
            const node = walker.currentNode, parent = node.parentElement;
            if (!node.textContent.trim() || form.contains(node) ||
                parent.closest('h1, [role=heading][aria-level="1"], header, footer, nav, script, style, template')) continue;
            const range = document.createRange();
            range.selectNodeContents(node);
            if (range.getClientRects().length && getComputedStyle(parent).visibility === 'visible') return false;
        }
        return true;
    }""")


def login_controls(page: Page, *, include_hidden_submit: bool = False) -> tuple[Locator, Locator, Locator] | None:
    """从同一登录区域取得唯一的账号、密码和登录按钮，可用于脚本页面及原生表单。"""
    area = _login_area(page)
    if area is None:
        return None
    if area.locator("input[autocomplete~=new-password]:visible, [form]").count():
        return None
    account = area.locator(LOGIN_ACCOUNT)
    password = area.locator("input[type=password]:visible")
    if account.count() != 1 or password.count() != 1:
        return None
    submit = _login_buttons(area, include_hidden=include_hidden_submit)
    if not submit.count() and area.evaluate("el => el.tagName === 'FORM' && el.method === 'post'"):
        # 原生提交钮可使用站点自己的动作名。注册、重设或改密控件不视为登录。
        submit = area.locator(LOGIN_SUBMIT)
        if area.get_by_role("button", name=_OTHER_ACCOUNT_ACTION).count():
            return None
    if submit.count() != 1 or submit.evaluate("el => !!el.closest('a,[role=link]') || el.type === 'reset'"):
        return None
    return account, password, submit


def wait_for_login_button(button: Locator, timeout_ms: int) -> None:
    """等待同一个登录按钮在协议勾选后显示，兼顾网页异步更新与本次操作的剩余时间。"""
    try:
        button.wait_for(state="visible", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        raise PageFailure("unsupported_login", "已勾选普通登录协议，页面仍未显示可操作的登录按钮。") from None


def login_form_action(page: Page, *, include_hidden_submit: bool = False) -> str | None:
    """有原生表单时读取实际按钮的提交设置；脚本登录可在点按钮时确认请求。"""
    controls = login_controls(page, include_hidden_submit=include_hidden_submit)
    if controls is None:
        return None
    submit = controls[2]
    observed = submit.evaluate("""el => {
        const form = el.closest('form');
        if (!form) return null;
        return {action: el.hasAttribute('formaction') ? el.formAction : form.action,
                target: el.hasAttribute('formtarget') ? el.formTarget : form.target,
                post: el.type === 'submit' && (el.hasAttribute('formmethod') ? el.formMethod : form.method) === 'post'};
    }""")
    if observed is None:
        return None
    try:
        same_origin = _origin(observed["action"]) == _origin(page.url)
    except (ValueError, TypeError):
        same_origin = False
    if not same_origin or observed["target"].lower() not in {"", "_self"}:
        raise PageFailure("out_of_scope", "登录按钮指向其他站点或窗口，已停止自动登录。")
    return canonical_entry(observed["action"]) if observed["post"] else None


def read_landing(url: str, *, link_text: str | None = None, login_form: dict | None = None,
                 login_entry: bool = False, entry_form: bool = False) -> LandingResult:
    """用全新匿名 Chromium 上下文访问用户给出的入口，返回实际状态与脱敏页面证据。"""
    entry = canonical_entry(url)
    channel = os.environ.get("WEBTEST_ATLAS_BROWSER_CHANNEL", "chrome")
    if channel not in {"chrome", "msedge"}:
        raise PageFailure("browser_error", "浏览器通道应配置为 chrome 或 msedge。")
    try:
        with sync_playwright() as driver, driver.chromium.launch(
            channel=channel, headless=os.environ.get("WEBTEST_ATLAS_HEADED") != "1",
            args=["--no-proxy-server", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
        ) as browser:
            with browser.new_context(offline=True, service_workers="block", accept_downloads=False) as context:
                traffic = _LandingTraffic(context.new_page(), entry)
                try:
                    result = traffic.observe(entry, expect_login=login_entry, detect_login=login_form is not None)
                    if link_text is not None:
                        links = traffic.page.get_by_role("link", name=link_text, exact=True)
                        if links.count() != 1:
                            raise PageFailure("ambiguous_detail", "入口页未找到唯一同名详情链接。请提供详情的完整地址。")
                        target = links.evaluate("(link) => link.href")
                        if not traffic.allows(target):
                            raise PageFailure("out_of_scope", "详情链接位于其他来源，已停止访问。")
                        result["detail_url"] = canonical_entry(target)
                    redirected = traffic.page.url != entry
                    if login_entry and not result["password_field"]:
                        links = traffic.page.get_by_role("link", name=_LOGIN_LINK)
                        targets = set(links.evaluate_all("links => links.map(link => link.href)"))
                        if not targets:
                            observed = f"入口页返回 HTTP {result['http_status']}。"
                            if result["title"]:
                                observed += f"页面标题「{result['title']}」。"
                            if traffic.script_failed:
                                reason = "受控浏览器有页面脚本未加载，尚未取得可操作的登录表单。"
                            elif not traffic.page.evaluate("!!(document.body?.innerText.trim() || document.querySelector('input,button,[role=tab]'))"):
                                reason = "受控浏览器尚未渲染出可识别的登录内容，无法判定页面的登录方式。"
                            else:
                                reason = "受控浏览器在当前页面没有找到可操作的密码登录方式。"
                            raise PageFailure("unsupported_login", observed + reason)
                        if len(targets) != 1 or not all(targets):
                            raise PageFailure("unsupported_login", "页面登录链接的目标不唯一或没有可用地址，请提供要登录的具体入口。")
                        target = targets.pop()
                        if not traffic.allows(target):
                            raise PageFailure("out_of_scope", "登录链接指向另一个来源，已停止访问。")
                        result = traffic.observe(canonical_entry(target), expect_login=True)
                        redirected = False
                    if login_form is not None and (login_entry or entry_form or redirected):
                        page = traffic.page
                        primary = result["password_field"] and (login_entry or redirected or _primary_login_form(page))
                        controls = login_controls(page) if primary else None
                        gated = False
                        if primary and controls is None and (login_entry or redirected):
                            # 只对确有隐藏登录按钮与普通条款的页面探测门控。详情跳转可凭这些控件挂起并保持只读。
                            hidden = login_controls(page, include_hidden_submit=True)
                            gated = hidden is not None and check_login_agreements(page, click=False)
                            if gated and login_entry:
                                login_form_action(page, include_hidden_submit=True)
                                traffic.checking_agreement = True
                                check_login_agreements(page)
                                if traffic.failure:
                                    raise traffic.failure
                                wait_for_login_button(hidden[2], traffic.timeout(1500))
                                controls = login_controls(page)
                                if controls is None:
                                    raise PageFailure("unsupported_login", "勾选普通登录协议后页面控件发生变化，无法确定唯一的登录表单。")
                                gated = False
                        if controls or gated:
                            login_form.update(login_url=canonical_entry(page.url), action=login_form_action(page, include_hidden_submit=gated))
                            if login_entry or entry_form:
                                login_form["redirected_to_login"] = redirected
                        elif login_entry:
                            reason = ("已看到密码框，但无法确定唯一的账号输入框和登录按钮。"
                                      if result["password_field"] else "打开登录入口后，受控浏览器仍未取得可操作的密码表单。")
                            raise PageFailure("unsupported_login", reason)
                    if traffic.failure:
                        raise traffic.failure
                    return result
                except PlaywrightTimeoutError:
                    raise (traffic.failure or traffic.timed_out()) from None
                except (PageFailure, Error):
                    if traffic.failure:
                        raise traffic.failure from None
                    raise
    except (Error, OSError):
        raise PageFailure("browser_error", "Chromium 启动或读取中断，请检查本机浏览器后重试。") from None
