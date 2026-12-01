"""在用户配置的同站请求范围内登录，并在受保护页面核对当前账号。"""

import os
import re
from collections.abc import Callable
from dataclasses import replace
from html import escape
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import unquote, unquote_plus, urldefrag, urljoin, urlsplit

from playwright.sync_api import Error, JSHandle, Page, Request, Route, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import WebSocketRoute, sync_playwright

from .browser import PageFailure
from .landing import (_DOCUMENT_TIMEOUT_MS, _PAGE_BUDGET_MS, _LandingTraffic, _origin, _public_text,
                      canonical_entry, check_login_agreements, login_controls, login_form_action, switch_password_mode,
                      wait_for_login_button)
from .site_config import _address

if TYPE_CHECKING:
    from .site_config import SiteProfile


_ACTION_MS = 8_000
_MANUAL_SECONDS = 180
_POLL_MS = 150
_ASSET_SUFFIXES = {
    "script": (".js", ".mjs"), "stylesheet": (".css",),
    "image": (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico", ".avif"),
    "font": (".woff", ".woff2", ".ttf", ".otf"),
}
_CREDENTIAL_REJECTION = re.compile(
    r"^\s*(?:(?:用户名|账号|账户|帐号|邮箱|手机号)?\s*(?:或(?:者)?|和|与)?\s*(?:密码|口令)"
    r"(?:输入)?(?:错误|有误|不正确)|(?:invalid|incorrect|wrong)\s+(?:(?:user\s?name|email)"
    r"\s+or\s+password|password|credentials)|(?:user\s?name|email)\s+or\s+password\s+is\s+incorrect)"
    r"\s*[.!。！]?\s*$", re.I,
)


class _SiteTraffic:
    """只让登录页的允许请求出网，记下影响本次登录的响应状态。"""

    def __init__(self, page: Page, profile: "SiteProfile"):
        """为单个受控标签页设置请求预算，并阻止其他页面和 WebSocket 访问站点。"""
        self.page = page
        self.profile = profile
        self.failure: PageFailure | None = None
        self.main_status = 0
        self.main_url = ""
        self.main_method = ""
        self.post_status = 0
        self.can_submit = False
        self.submitting_credentials = False
        self.redirects = 0
        self.redirecting = False
        self.detail_redirects: set[str] | None = None
        self.detail_action: str | None = None
        self.button_clicked: JSHandle | None = None
        self.post_started = False
        self.script_post = False
        self.asset_requests = 0
        page.context.route("**/*", self.handle)
        page.context.route_web_socket("**/*", self.block_socket)

    def block_socket(self, socket: WebSocketRoute) -> None:
        """关闭页面提出的长连接，只对已配置的普通 HTTP 请求授权。"""
        if self.detail_redirects is None:
            self.failure = PageFailure("out_of_scope", "站点需要未授权的 WebSocket 连接。请核对登录方式。")
        socket.close(code=1008)

    def check(self) -> None:
        """将路由中的具体失败交回登录流程，并识别人工关闭的目标窗口。"""
        if self.failure:
            raise self.failure
        if self.page.is_closed():
            raise PageFailure("browser_error", "登录窗口已关闭。请重新发起登录。")

    def settle_redirects(self) -> None:
        """等最后一跳真实文档提交到主标签页，避免在上一跳中读取标志或争抢导航。"""
        deadline = monotonic() + _ACTION_MS / 1000
        while self.redirecting:
            self.check()
            if (self.main_status not in (301, 302, 303, 307, 308)
                    and urldefrag(self.page.url).url == self.main_url):
                self.redirecting = False
                break
            if monotonic() >= deadline:
                raise PageFailure("site_unreachable", "等待站点跳转超时。请检查登录入口和受保护页面。")
            self.page.wait_for_timeout(35)

    def _automatic_read(self, req: Request) -> bool:
        """按需读取站点的渲染资源，脚本登录成功响应后可访问网页实际打开的同源落点。"""
        if self.detail_redirects is None or req.method != "GET":
            return False
        try:
            parts, origin, path = _address(req.url)
        except ValueError:
            return False
        if origin != _origin(self.profile.config.login_url):
            return False
        if req.is_navigation_request():
            if (self.script_post and 200 <= self.post_status < 300
                    and canonical_entry(req.url) == req.url and not parts.fragment):
                self.detail_redirects.add(req.url)
            return req.url in self.detail_redirects
        if self.detail_action is None or self.script_post or req.resource_type in {"xhr", "fetch"}:
            if req.resource_type not in {*_ASSET_SUFFIXES, "xhr", "fetch"}:
                return False
        elif (not path.lower().endswith(_ASSET_SUFFIXES.get(req.resource_type, ()))
              or (parts.query and not re.fullmatch(r"(?:v|ver|version|t|hash)=[a-zA-Z0-9._-]{1,64}", parts.query))):
            return False
        self.asset_requests += 1
        return self.asset_requests <= 150

    def _clicked_site_post(self, req: Request) -> bool:
        """只接通已识别登录按钮真实点击后，主标签页发往相同安全来源的一次脚本提交。"""
        if (req.method != "POST" or self.detail_redirects is None
                or req.resource_type not in {"xhr", "fetch"} or self.post_started or not self.can_submit
                or self.button_clicked is None or not self.profile.config.at_page(self.page.url, self.profile.config.login_url)):
            return False
        try:
            _, origin, _ = _address(req.url)
        except ValueError:
            return False
        return origin == _origin(self.profile.config.login_url) and self.button_clicked.evaluate("(wasClicked) => wasClicked()")

    def handle(self, route: Route) -> None:
        """逐请求检查范围；渲染器离线，未经过此处的请求无法自行连网。"""
        try:
            self.check()
            req = route.request
            if req.frame != self.page.main_frame:
                raise PageFailure("out_of_scope", "其他窗口或嵌入页面发起了请求，已在发送前停止。")
            address = urlsplit(req.url)
            path = unquote(address.path)
            query = unquote_plus(address.query)
            known_paths = (*self.profile.config.read_paths, *(self.profile.config.post_paths or ()))
            if (self.profile.password in query or self.profile.password in unquote(query)
                    or (path not in known_paths and self.profile.password in path)):
                raise PageFailure("out_of_scope", "表单试图在地址中提交凭据，已拦截。请核对登录表单。")
            if self.detail_redirects is not None and _origin(req.url) != _origin(self.profile.config.login_url):
                if req.method in {"GET", "HEAD"} and not req.is_navigation_request():
                    # 第三方字体、统计等不参与登录。阻止其联网但允许已授权页面继续渲染。
                    route.abort()
                    return
                raise PageFailure("out_of_scope", "网页尝试向其他站点发送数据或打开其他站点，已在访问前拦截。")
            if (self.submitting_credentials and not self.post_status and req.is_navigation_request()
                    and req.method == "GET"):
                raise PageFailure("unsupported_login", "登录表单要求通过 GET 地址提交，已拦截。请核对登录方式。")
            scoped = self.profile.config.allows(req.url, req.method)
            if req.method == "POST":
                if self.detail_redirects is not None:
                    if req.resource_type in {"xhr", "fetch"}:
                        # 即便有原生 action，登录按钮也可能由脚本接手，按点击后实际发出的请求核对。
                        scoped = self._clicked_site_post(req)
                        self.script_post = scoped or self.script_post
                    else:
                        scoped = scoped and req.is_navigation_request() and req.url == self.detail_action
                if not scoped:
                    raise PageFailure("out_of_scope", "网页发送数据的方式与本次登录操作不符，已在发送前停止。")
                if not self.can_submit:
                    raise PageFailure("out_of_scope", "已拦截当前步骤未授权的提交。请核对登录流程。")
                self.can_submit = False
                self.post_started = True
            elif not scoped and not self._automatic_read(req):
                raise PageFailure("out_of_scope", "网页尝试访问本次登录范围以外的地址，已拦截。")
            self._respond(route)
        except ValueError:
            self.failure = PageFailure("out_of_scope", "网页请求的地址无法核对，已在发送前停止。")
            route.abort()
        except PageFailure as exc:
            self.failure = exc
            route.abort()
        except Error:
            if self.page.is_closed() or not self.page.context.browser.is_connected():
                self.failure = PageFailure("browser_error", "登录窗口或浏览器进程已关闭。请重新发起登录。")
                return
            self.failure = PageFailure("site_unreachable", "站点请求失败。请检查站点、证书和本机连接后重试。")
            route.abort()

    def _respond(self, route: Route) -> None:
        """取得单跳响应，每次导航跳转都重新经过范围检查，不自动重发密码。"""
        req = route.request
        # 受控登录页与匿名探测端使用相同的关键脚本等待预算；提交不重试。
        timeout = _ACTION_MS
        if self.detail_redirects is not None and req.method == "GET":
            if req.resource_type == "script" and not self.submitting_credentials:
                timeout = _PAGE_BUDGET_MS
            elif req.is_navigation_request():
                timeout = _DOCUMENT_TIMEOUT_MS
        response = route.fetch(max_redirects=0, max_retries=0, timeout=timeout)
        try:
            is_document = req.is_navigation_request()
            if req.method == "POST":
                self.post_status = response.status
            if is_document:
                self.main_status = response.status
                self.main_url = req.url
                self.main_method = req.method
            location = response.headers.get("location")
            if location and response.status in (301, 302, 303, 307, 308):
                try:
                    target = urljoin(req.url, location)
                except ValueError:
                    raise PageFailure("unsupported_login", "登录跳转地址无法核对，已停止访问。") from None
                if (self.detail_redirects is not None and is_document and
                        ((req.method == "POST" and response.status in (301, 302, 303))
                         or (req.method == "GET" and req.url in self.detail_redirects))):
                    # 密码提交后的文档跳转只能逐跳读取同源、无参数的稳定地址。
                    if (canonical_entry(target) == target and not urlsplit(target).fragment
                            and _origin(target) == _origin(self.profile.config.login_url)):
                        self.detail_redirects.add(target)
                if not self.profile.config.allows(target, "GET") and target not in (self.detail_redirects or ()):
                    if self.detail_redirects is not None and req.method == "GET" and not is_document:
                        route.abort()
                        return
                    raise PageFailure("out_of_scope", "已在跳转前拦截未授权地址。请核对登录范围。")
                if not is_document or (req.method == "POST" and response.status in (307, 308)):
                    raise PageFailure("unsupported_login", "登录依赖资源跳转或要求重新提交表单。请配置直接入口。")
                self.redirects += 1
                self.redirecting = True
                if self.redirects > 16:
                    raise PageFailure("unsupported_login", "站点重复跳转。请核对登录入口和受保护页面。")
                # 将已校验的 GET 导航交回 Chromium，使后续每一跳仍进入路由钩子。
                target_attr = escape(target, quote=True)
                route.fulfill(status=200, content_type="text/html; charset=utf-8",
                              body=f'<meta http-equiv="refresh" content="0;url={target_attr}">')
                return
            headers = response.headers
            # 服务端通过显式表单和同站资源工作；阻止后台工作线程、插件及额外窗口。
            if is_document:
                policy = ("sandbox allow-forms allow-scripts allow-same-origin; "
                          "worker-src 'none'; object-src 'none'; frame-src 'none'; base-uri 'self'")
                original = headers.get("content-security-policy")
                headers["content-security-policy"] = f"{original}, {policy}" if original else policy
                headers["x-dns-prefetch-control"] = "off"
            route.fulfill(response=response, headers=headers)
        finally:
            response.dispose()


class _LoginSession:
    """以一次密码提交预算完成检查点、表单登录及可选的人工验证。"""

    def __init__(self, page: Page, profile: "SiteProfile", on_waiting: Callable[[], None]):
        """绑定同一可视页面、站点配置和写入等待人工状态的回调。"""
        self.page = page
        self.profile = profile
        self.config = profile.config
        self.on_waiting = on_waiting
        self.traffic = _SiteTraffic(page, profile)
        self.manual_deadline: float | None = None
        self.existing_rejection = False
        page.set_default_timeout(_ACTION_MS)

    def _visible(self, selector: str) -> bool:
        """只识别唯一且可见的标志，空配置表示该标志未提供。"""
        if not selector:
            return False
        locator = self.page.locator(selector)
        return locator.count() == 1 and locator.is_visible()

    def _at(self, url: str) -> bool:
        """按当前同源页面的路径核对入口，忽略登录回跳时附加的查询和片段。"""
        return self.config.at_page(self.page.url, url)

    def _credential_rejection_visible(self) -> bool:
        """只识别当前表单反馈中明确拒绝账号密码的可见短句，不保存或回传网页原文。"""
        return any(item.is_visible() for item in self.page.get_by_text(_CREDENTIAL_REJECTION).all())

    def _check_denial(self) -> None:
        """识别服务端拒绝、授权越界和表单明确给出的凭据错误。"""
        self.traffic.check()
        self.traffic.settle_redirects()
        rejected_in_form = (self.traffic.detail_redirects is not None and 200 <= self.traffic.post_status < 300
                            and self.page.url == self.config.login_url and not self.existing_rejection
                            and self._credential_rejection_visible())
        if self._visible(self.config.invalid_selector) or self.traffic.post_status == 401 or rejected_in_form:
            raise PageFailure("invalid_credentials", "站点拒绝了登录凭据。请在本机配置中更新账号密码后重试。")
        if 403 in (self.traffic.main_status, self.traffic.post_status):
            raise PageFailure("permission_denied", "站点拒绝访问。请核对测试账号对受保护页面的权限。")
        if self.traffic.main_status >= 400 and self.traffic.main_status != 401:
            raise PageFailure("site_unreachable", "站点未正常提供配置的页面。请检查服务和页面地址。")
        if self.traffic.post_status >= 400:
            raise PageFailure("login_blocked", "站点拒绝了登录请求。请检查表单配置和站点状态。")

    def _account_matches(self) -> bool:
        """仅在明确的保护页上读取账号标志，身份不符时保留原会话文件。"""
        # 页面脚本可能只切换地址栏；核对实际收到的文档及浏览器当前地址。
        if self.config.protected_url is None or not all(self.config.at_page(url, self.config.protected_url)
                   and not urlsplit(url).query and not urlsplit(url).fragment
                   for url in (self.page.url, self.traffic.main_url)):
            return False
        if self.traffic.main_method != "GET" or not 200 <= self.traffic.main_status < 300:
            return False
        if not self._visible(self.config.account_selector):
            return False
        if self.page.locator(self.config.account_selector).inner_text().strip() != self.config.account_text:
            raise PageFailure("wrong_account", "受保护页面显示的账号与配置不符。请核对账号标志并重新配置。")
        return True

    def _visit(self, url: str) -> None:
        """实际请求站点页面并完成主文档解析，将被拦导航还原为可处理的原因。"""
        self.traffic.settle_redirects()
        previous_redirects = self.traffic.redirects
        try:
            timeout = _DOCUMENT_TIMEOUT_MS if self.traffic.detail_redirects is not None else _ACTION_MS
            self.page.goto(url, wait_until="commit", timeout=timeout)
        except Error as exc:
            self.traffic.check()
            # Chromium 有时会在 goto 返回前启动已核准的下一跳，原调用会报告被新导航中断。
            expected_redirect = self.traffic.redirects > previous_redirects
            superseded = "interrupted by another navigation" in str(exc) or "net::ERR_ABORTED" in str(exc)
            if not expected_redirect or not superseded:
                raise
        self.traffic.settle_redirects()
        timeout = _PAGE_BUDGET_MS if self.traffic.detail_redirects is not None else _ACTION_MS
        self.page.wait_for_load_state("domcontentloaded", timeout=timeout)
        self.traffic.check()

    def _wait_challenge(self) -> None:
        """通知 DSH 后保留当前窗口，等本人完成可见挑战、关闭窗口或者超时。"""
        if self.manual_deadline is None:
            self.manual_deadline = monotonic() + _MANUAL_SECONDS
            self.on_waiting()
        self.traffic.can_submit = self.traffic.detail_redirects is None
        while self._visible(self.config.challenge_selector):
            self._check_denial()
            if monotonic() >= self.manual_deadline:
                raise PageFailure("manual_timeout", "等待人工验证已超时。请重新发起登录并在浏览器完成验证。")
            self.page.wait_for_timeout(_POLL_MS)
        self.traffic.can_submit = False
        self.traffic.check()

    def _checkpoint(self, *, allow_site_landing: bool = False) -> bool:
        """读取真实受保护页面，审查会话身份并识别回跳登录页、过期或权限不足。"""
        if self.config.protected_url is None:
            return False
        self._visit(self.config.protected_url)
        deadline = monotonic() + _ACTION_MS / 1000
        while True:
            self._check_denial()
            if self._account_matches():
                return True
            if (allow_site_landing and self.traffic.main_url in (self.traffic.detail_redirects or ())
                    and not self._at(self.config.protected_url) and not self._at(self.config.login_url)):
                # 站点主页可按登录态分流。仅当重访原入口确实走到本次提交已观察的地址才接受。
                self._discover_checkpoint()
                return True
            if self._visible(self.config.challenge_selector):
                # 获取新文档的可见挑战之后再判别表单，避免跳转期间混用前一页地址。
                if self._visible(self.config.password_selector) and self._at(self.config.login_url):
                    return False
                self._wait_challenge()
                self._visit(self.config.protected_url)
            elif (self.traffic.main_status == 401 or self._at(self.config.login_url)
                    or (self._at(self.config.protected_url) and
                        (urlsplit(self.page.url).query or urlsplit(self.page.url).fragment))
                    or self._visible(self.config.password_selector) or monotonic() >= deadline):
                return False
            self.page.wait_for_timeout(_POLL_MS)

    def _discover_checkpoint(self) -> None:
        """从页面实际显示的落点重新 GET，SPA 地址栏变化也须经过同样的账号与匿名核对。"""
        target = self.page.url
        redirects = self.traffic.detail_redirects
        if (self.traffic.script_post and 200 <= self.traffic.post_status < 300
                and redirects is not None and canonical_entry(target) == target and not urlsplit(target).fragment
                and _origin(target) == _origin(self.config.login_url) and not self._at(self.config.login_url)):
            # pushState 会改变地址却不请求文档；只把这个实际落点加入下面一次受控 GET 的读取范围。
            redirects.add(target)
        if (not self.traffic.post_status or target not in (redirects or ()) or self._at(self.config.login_url)
                or (not self.traffic.script_post and
                    (target != self.traffic.main_url or self.traffic.main_method != "GET"
                     or not 200 <= self.traffic.main_status < 300))):
            raise PageFailure("checkpoint_missing", "未找到可重新打开并核对当前账号的登录后页面。")
        self.config = replace(self.config, protected_url=target)
        if not self._checkpoint():
            raise PageFailure("checkpoint_missing", "登录后页面未显示可唯一核对的当前账号。")
        with self.page.context.browser.new_context(offline=True, accept_downloads=False,
                                                   service_workers="block") as anonymous:
            page = anonymous.new_page()
            try:
                _LandingTraffic(page, target).observe(target)
            except PageFailure as exc:
                if exc.code in {"login_required", "access_denied"}:
                    return
                raise
            identities = page.locator(self.config.account_selector)
            if self.traffic.script_post and page.url == target:
                # 异步页面在匿名和已登录窗口均有机会加载账号，避免仅凭匿名首屏暂时空白误报成功。
                try:
                    identities.first.wait_for(state="visible", timeout=_ACTION_MS)
                except PlaywrightTimeoutError:
                    pass
            if any(item.is_visible() and item.inner_text().strip() == self.config.account_text
                   for item in identities.all()):
                raise PageFailure("public_checkpoint", "匿名打开登录后的页面也可见相同账号，无法确认登录成功。")

    def authenticate(self, had_state: bool) -> str:
        """先检查登录态，只在需要时提交一次凭据，再次读取保护页以验证结果。"""
        if self._checkpoint():
            if had_state:
                return "已复用有效登录态，受保护页面与测试账号均已核对。"
            if self.manual_deadline is not None:
                return "已完成人工登录并核对受保护页面与测试账号。"
            raise PageFailure("public_checkpoint", "匿名访问即可看到配置的账号标志。请改用需要登录的受保护页面。")
        self._visit(self.config.login_url)
        if (self.traffic.detail_redirects is None and self._visible(self.config.challenge_selector)
                and not self._visible(self.config.password_selector)):
            self._wait_challenge()
            if self._checkpoint():
                return "已完成人工登录并核对受保护页面与测试账号。"
            self._visit(self.config.login_url)
        self._check_denial()
        if not self._at(self.config.login_url):
            raise PageFailure("unsupported_login", "登录表单地址与配置不符。请配置表单实际所在的同站地址。")
        try:
            if self.traffic.detail_redirects is not None:
                # 新的登录窗口可能重新默认显示验证码，须在写入凭据前重新找到同一模式和接收方。
                budget = _PAGE_BUDGET_MS if self.page.locator("script[src]").count() else _ACTION_MS
                deadline = monotonic() + budget / 1000
                switched = False
                while not self.page.locator("input[type=password]:visible").count() and monotonic() < deadline:
                    self.traffic.check()
                    if not self._at(self.config.login_url):
                        raise PageFailure("unsupported_login", "密码登录页面已跳转，无法核对原登录表单。")
                    if not switched and switch_password_mode(self.page):
                        switched = True
                    self.page.wait_for_timeout(_POLL_MS)
                if not self._at(self.config.login_url):
                    raise PageFailure("unsupported_login", "密码登录页面已跳转，无法核对原登录表单。")
                candidates = login_controls(self.page, include_hidden_submit=True)
                gated_button = candidates[2] if candidates and not candidates[2].is_visible() else None
                if gated_button and not check_login_agreements(self.page, click=False):
                    raise PageFailure("unsupported_login", "页面没有显示可操作的登录按钮。")
                check_login_agreements(self.page)
                self.traffic.check()
                if gated_button:
                    wait_for_login_button(gated_button, _ACTION_MS)
                controls = login_controls(self.page)
                if not controls:
                    raise PageFailure("unsupported_login", "无法唯一识别账号框、密码框和登录按钮，已停止填写。")
                if not self._at(self.config.login_url) or login_form_action(self.page) != self.traffic.detail_action:
                    raise PageFailure("out_of_scope", "网页的登录方式自选择账号后发生变化，请重新发起登录。")
                username, password, submit = controls
                self.existing_rejection = self._credential_rejection_visible()
            else:
                username = self.page.locator(self.config.username_selector)
                password = self.page.locator(self.config.password_selector)
                submit = self.page.locator(self.config.submit_selector)
            self.traffic.submitting_credentials = True
            username.fill(self.profile.username)
            password.fill(self.profile.password)
            self.traffic.check()
            if self._visible(self.config.challenge_selector):
                self._wait_challenge()
            # 合并表单由本人提交时，后续只核对结果；答案就绪但尚未提交时由工具点击一次。
            if not self.traffic.post_status:
                if self.traffic.detail_redirects is not None:
                    if (not self._at(self.config.login_url) or not login_controls(self.page)
                            or login_form_action(self.page) != self.traffic.detail_action
                            or check_login_agreements(self.page, click=False)):
                        raise PageFailure("unsupported_login", "填写后登录控件或协议状态发生变化，已停止提交。")
                    # 用闭包观察实际按钮的受信点击；填写、勾选及按钮等待期间发起的脚本写入不能出网。
                    self.traffic.button_clicked = submit.evaluate_handle("""button => {
                        let clicked = false;
                        button.addEventListener('click', event => { clicked = event.isTrusted; }, {capture:true, once:true});
                        return () => clicked;
                    }""")
                self.traffic.can_submit = True
                submit.click()
        except Error:
            self.traffic.check()
            raise PageFailure("unsupported_login", "无法操作配置的登录表单。请检查账号、密码和提交按钮的定位。") from None

        # 给异步表单时间展示挑战或错误；成功跳到普通首页时仍重新核对保护页。
        deadline = monotonic() + _ACTION_MS / 1000
        while True:
            self._check_denial()
            if self._visible(self.config.challenge_selector):
                self._wait_challenge()
                break
            if self._account_matches():
                break
            if self.traffic.post_status and not self._at(self.config.login_url) and 200 <= self.traffic.main_status < 300:
                break
            if monotonic() >= deadline:
                break
            self.page.wait_for_timeout(_POLL_MS)
        self.traffic.can_submit = False
        self.traffic.submitting_credentials = False
        if self.traffic.detail_redirects is not None and not self.traffic.post_status:
            raise PageFailure("checkpoint_missing", "已点击登录按钮，但网页没有发送可识别的登录请求。")
        if self.config.protected_url is None:
            self._discover_checkpoint()
        elif not self._checkpoint(allow_site_landing=getattr(self.profile, "site_login", False)):
            raise PageFailure("checkpoint_missing", "提交后仍无法核对受保护页面上的账号。请检查登录方式及账号标志。")
        if had_state:
            return "原登录态已失效，已重新登录并核对受保护页面与测试账号。"
        return "已首次登录并核对受保护页面与测试账号。"


def execute_login(profile: "SiteProfile", on_waiting: Callable[[], None], *, evidence: dict | None = None) -> str:
    """打开隔离的 Chromium 登录窗口，仅在账号核对成功后保存加密会话。"""
    channel = os.getenv("WEBTEST_ATLAS_BROWSER_CHANNEL", "chrome")
    if channel not in {"chrome", "msedge"}:
        raise PageFailure("browser_error", "浏览器通道应配置为 chrome 或 msedge。")
    state = profile.load_state()
    try:
        with sync_playwright() as driver, driver.chromium.launch(
            channel=channel, headless=os.getenv("WEBTEST_ATLAS_HEADED", "1") == "0",
            args=["--no-proxy-server", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
        ) as browser:
            with browser.new_context(storage_state=state, offline=True, accept_downloads=False,
                                     service_workers="block") as context:
                session = _LoginSession(context.new_page(), profile, on_waiting)
                if evidence is not None:
                    session.traffic.detail_redirects = set()
                    session.traffic.detail_action = profile.action_url
                try:
                    result = session.authenticate(state is not None)
                    session.traffic.check()
                    if evidence is not None:
                        evidence["checkpoint_url"] = session.config.protected_url
                        headings = session.page.locator("h1:visible,[role=heading][aria-level='1']:visible").first.all_inner_texts()
                        for key, raw in (("title", session.page.title()), ("marker", headings[0] if headings else "")):
                            clean = _public_text(raw)
                            if any(secret.casefold() in clean.casefold() for secret in (profile.username, profile.password)):
                                clean = ""
                            evidence[key] = clean
                    profile.save_state(context.storage_state(indexed_db=True))
                    return result
                except (PageFailure, Error) as exc:
                    failure = session.traffic.failure or exc
                    if evidence is not None and session.traffic.post_started:
                        if not session.traffic.post_status:
                            raise PageFailure("site_unreachable", "已尝试发送登录请求，但没有收到站点答复，登录结果未知。") from None
                        if isinstance(failure, PageFailure) and failure.code in {
                            "invalid_credentials", "permission_denied", "login_blocked",
                        }:
                            raise failure
                        reason = str(failure) if isinstance(failure, PageFailure) else "浏览器执行中断。"
                        raise PageFailure(getattr(failure, "code", "browser_error"),
                                          "已提交登录请求，尚未确认登录成功。" + reason) from None
                    raise failure
    except PlaywrightTimeoutError:
        raise PageFailure("site_unreachable", "等待站点响应超时。请检查站点和配置后重试。") from None
    except Error:
        raise PageFailure("browser_error", "登录窗口或浏览器执行中断。请检查本机浏览器后重试。") from None
