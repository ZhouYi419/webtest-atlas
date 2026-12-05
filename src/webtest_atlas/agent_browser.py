"""一个运行使用一个真实浏览器，以页面快照中的临时引用操作当前控件。"""

import html
import ipaddress
import json
import os
import re
import sys
from contextlib import ExitStack, suppress
from time import monotonic
from urllib.parse import quote, quote_plus, urlsplit
from uuid import uuid4

from playwright.sync_api import Error, sync_playwright

from .agent_transport import BrowserTaskError, call_worker, launch_worker, serve
from .business_slider import set_slider
from .human_verification import BIND_VERIFICATION, FIND_VERIFICATION, FRAME_DESCRIPTION
from .captioned_image import bind_captioned_image, current_captioned_image


_STALE = "页面或控件已经变化，请重新观察当前页面，再按新的控件引用继续。"
_PRIVATE = "请在当前登录页面通过本机身份卡填写账号或密码。"
_REF = re.compile(r"\[ref=((?:f\d+)?e\d+)\]")
_NODE = re.compile(r'^\s*-\s+([\w-]+)(?:\s+"((?:[^"\\]|\\.)*)")?')
_WEB_URL = re.compile(r"""https?://[^\s<>"'\]]+""", re.I)
_EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[a-z]{2,}", re.I)
_TOKEN = re.compile(r"(?i)\b(?:bearer\s+[^\s]+|eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+)")
_SNAPSHOT_SIZE = 20000
_ISSUE_CODE = re.compile(r"(?:获取|发送|收取|接收|重发).{0,6}(?:验证码|短信码)|(?:send|request|resend|get).{0,10}(?:code|otp)", re.I)
_SHORT_RESEND = re.compile(r"^(?:重发|重新获取|重新发送|resend)(?:\s|$)", re.I)
_CODE_SEND_ERROR = re.compile(r"(?:发送|获取|下发)(?:短信|邮件|验证码)?.{0,5}(?:失败|频繁|受限|次数已达上限)|"
                              r"(?:手机号|手机号码|邮箱)(?:地址|格式)?.{0,3}(?:错误|不正确|无效)|"
                              r"(?:failed to|could not|unable to) (?:send|deliver)|too many (?:requests|attempts)", re.I)
_CODE_SENDING = re.compile(r"(?:正在发送|发送中|正在获取)(?:验证码|短信|邮件)?|sending (?:a |the )?(?:code|message)", re.I)
_CODE_SENT = re.compile(r"(?:验证码|短信|邮件)已(?:成功)?发送|发送成功|\bcode (?:was |has been )?sent\b", re.I)
_OBSERVE_RENDER_SECONDS = 6
_WAIT_RENDER_SECONDS = 20
_WAIT_VERIFICATION_SECONDS = 12
_RENDER_TIMEOUT_SECONDS = 60
_RENDER_POLL_SECONDS = .25
_START_WORKER_SECONDS = 52  # IPC 限时 65 秒，余量供最后一次快照和结果传输。


# 在当前文档内识别已绘制的内容，只带回枚举和主文档响应码。
_RENDER_SIGNAL = r"""() => {
    const title = document.title.trim();
    const loading = /^(?:(?:正在|页面|数据|资源|内容|努力|拼命|飞速|正在为您)*加载(?:中)?|请稍[候后等]|loading(?:\s+(?:the\s+)?(?:page|data|content))?|please\s+wait|\d{1,3}\s*%|[\s.,，。…!！·—-])+$/i;
    const controls = 'a[href],button,input:not([type=hidden]),textarea,select,summary,[contenteditable=true],[role=button],[role=link],[role=tab],[role=textbox],[role=combobox],[role=checkbox],[role=radio]';
    const indicators = 'progress,[role=progressbar],[aria-busy=true],[class*=spinner i],[class*=skeleton i],[class~=loading i]';
    const visible = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        Array.from(el.getClientRects()).some(rect => rect.width > 0 && rect.height > 0);
    const placeholder = text => loading.test(text) ||
        (title && text.startsWith(title) && loading.test(text.slice(title.length).trim()));
    const chrome = 'header,nav,footer,[role=banner],[role=navigation],[role=contentinfo]';
    const loadingMain = Array.from(document.querySelectorAll('main,[role=main]')).find(main =>
        main.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) && (
            main.getAttribute('aria-busy') === 'true' ||
            Array.from(main.querySelectorAll(indicators)).some(visible) ||
            (main.innerText || '').split(/\r?\n/).some(line => placeholder(line.trim()))));
    // 主区仍在挂载时，站点页头的“官网”链接不能代表主区就绪；主区的可用表单仍优先。
    const roots = [loadingMain || document];
    const ignoreChrome = !loadingMain && Array.from(document.querySelectorAll(indicators)).some(
        el => !el.closest(chrome) && visible(el));
    let signal = loadingMain || ignoreChrome ? 'loading_indicator' : 'blank';
    for (const root of roots) {
        if (Array.from(root.querySelectorAll(controls)).some(el =>
            visible(el) && !el.matches(':disabled') && !el.closest('[inert],[aria-disabled=true],[aria-hidden=true]') &&
            !(ignoreChrome && el.closest(chrome)) &&
            !loading.test((el.getAttribute('aria-label') || el.innerText || '').trim()))) {
            signal = 'interactive';
            break;
        }
        // innerText 反映用户能读到的正文，单独重复的标签页标题不代表应用已挂载。
        const blocks = root instanceof ShadowRoot ? Array.from(root.children) : [root === document ? document.body : root];
        for (const block of blocks) {
            if (!block || block.closest('[aria-hidden=true]')) continue;
            for (const line of (block.innerText || '').split(/\r?\n/)) {
                const text = line.trim();
                if (!text || text === title) continue;
                if (placeholder(text)) { signal = 'loading_indicator'; continue; }
                // innerText 包含透明占位层，确认至少有一段真正显示的文字再交给 Agent。
                const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
                while (walker.nextNode()) {
                    const node = walker.currentNode, label = node.textContent.trim();
                    if (!label || label === title || placeholder(label)) continue;
                    const el = node.parentElement;
                    if (!el || el.closest('script,style,noscript,template,[aria-hidden=true]')) continue;
                    if (ignoreChrome && el.closest(chrome)) continue;
                    let box = el;
                    while (box && getComputedStyle(box).display === 'contents') box = box.parentElement;
                    if (box && visible(box)) { signal = 'content'; break; }
                }
                break;
            }
            if (signal === 'content') break;
        }
        if (signal === 'content') break;
        if (Array.from(root.querySelectorAll(indicators)).some(visible)) signal = 'loading_indicator';
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot);
    }
    return {signal, status:performance.getEntriesByType('navigation')[0]?.responseStatus || 0};
}"""

# 仅用固定代码判断模型指认的输入控件用途；不采集表单值，不猜测接收请求的地址。
_FIELD_INFO = r"""(el, codeRequested = false) => {
    const type = (el.type || '').toLowerCase();
    const auto = (el.autocomplete || '').toLowerCase();
    const labels = Array.from(el.labels || [], label => label.innerText).join(' ');
    const labelIds = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    const referencedLabels = labelIds.map(id => el.getRootNode().getElementById?.(id)?.textContent || '').join(' ');
    const visibleHint = [el.placeholder, el.getAttribute('aria-label'), labels, referencedLabels].join(' ');
    const hint = [el.name, el.id, visibleHint, auto].join(' ');
    const text = el.tagName === 'INPUT' && ['text', 'email', 'tel', 'number', 'search'].includes(type);
    const form = el.form || el.closest('[role="dialog"]') || el.ownerDocument.body;
    const hasPassword = !!form.querySelector('input[type="password"]');
    const loginText = [el.ownerDocument.title, location.pathname, (form.innerText || '').slice(0, 4000)].join(' ');
    const namedLogin = /登录|登陆|sign[ -]?in|log[ -]?in|authentication/i.test(loginText);
    const account = type === 'tel' || /user.?name|account|e-?mail|phone|mobile|手机号|手机号码|邮箱|帐户|账号|账户|用户名|登录名/i.test(hint);
    const group = el.closest('fieldset,[role="group"]');
    const groupName = group && [group.getAttribute('aria-label'), group.querySelector('legend')?.innerText].join(' ');
    const codeHint = [hint, el.maxLength === 1 ? groupName : ''].join(' ');
    const explicitOtp = /one.?time.?(?:code|password)|otp|(?:sms|e.?mail).?code|(?:短信|手机|邮箱|邮件)(?:验证码|校验码|码)|动态口令/i.test(codeHint);
    const codeLabel = /(?:verification|security).?code|passcode|验证码|校验码/i;
    const challenge = explicitOtp || codeLabel.test(codeHint) || /captcha|otp/i.test(codeHint);
    // 很多站点把短信输入框命名为 captcha。发码与用户可见的标签可以确定用途，图形挑战仍单独识别。
    const otherChallenge = /图[片形像](?:验证|校验)?码|算术验证|交易密码|支付密码|(?:img|image|picture|graphic|math)[_-]?captcha|captcha[_-]?(?:img|image|picture)|(?:image|picture) (?:verification )?code|recaptcha|hcaptcha/i.test(codeHint);
    let hasCodeImage = false;
    for (let box = el.parentElement; challenge && box && !box.matches('form,body'); box = box.parentElement) {
        if (box.querySelectorAll('input:not([type=hidden]),textarea').length > 1) break;
        hasCodeImage = Array.from(box.querySelectorAll('img,canvas')).some(image =>
            image.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) && image.getClientRects().length && (image.tagName === 'CANVAS' ||
                /captcha|验证码|校验码/i.test([image.id,image.alt,image.title,image.getAttribute('aria-label'),image.className].join(' '))));
        if (hasCodeImage) break;
    }
    const captchaName = /captcha/i.test(codeHint);
    const codeField = (text || type === 'password' || el.tagName === 'TEXTAREA') && !otherChallenge && !hasCodeImage &&
        (explicitOtp || (codeLabel.test(codeHint) && (!captchaName || (codeRequested && codeLabel.test(visibleHint)))));
    const isPrivatePassword = el.tagName === 'INPUT' && (type === 'password' || auto === 'current-password');
    return {
        password: isPrivatePassword && auto !== 'new-password',
        account: text && !challenge && (auto === 'username' || hasPassword || (account && namedLogin)),
        privateInput: isPrivatePassword || (text && !challenge && (auto === 'username' || (account && (hasPassword || namedLogin)))),
        challenge, codeField,
        editable: el.isConnected && !el.disabled && !el.readOnly && el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
            !el.closest('[inert],[aria-disabled=true],[aria-readonly=true]') &&
            el.getClientRects().length > 0
    };
}"""

# 读取当前确实可操作的认证控件。页面文案和字段值留在 Chromium，只传回枚举及显示状态。
_LOGIN_OPTIONS = r"""() => {
    const info = FIELD_INFO;
    const visible = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) && el.getClientRects().length;
    const methods = new Set();
    const active = new Set();
    let more = false;
    const controls = 'input,button,a[href],label,summary,select,option,[role=tab],[role=button],[role=link],[role=radio],[tabindex],[onclick]';
    const code = /(?:短信|邮箱|邮件|手机)?验证码登[录陆]|(?:发送|获取|接收).{0,6}验证码|短信登[录陆]|one[- ]time (?:code|passcode|password)|(?:email|text|sms|verification|sign.in) code|(?:send|request).{0,8}(?:code|otp)|sign in (?:with|by) (?:sms|code)|\botp\b/i;
    const password = /(?:密码|口令)登[录陆]|(?:用|使用|输入|通过)(?:账号)?密码|(?:sign.in|log.in|use|with|enter).{0,12}password|password (?:login|sign.in)|^password$|^密码$/i;
    const expand = /(?:其他|更多|其它|切换).{0,8}(?:登录|登陆|方式|选项)|(?:other|more|alternative|different).{0,14}(?:options?|methods?|ways?|sign.in)|sign.in options/i;
    const roots = [document];
    for (const root of roots) {
      for (const host of root.querySelectorAll('*')) if (host.shadowRoot) roots.push(host.shadowRoot);
      for (const el of root.querySelectorAll(controls)) {
        if (!visible(el) || el.disabled || el.closest('[inert]')) continue;
        if (el.tagName === 'INPUT') {
            const field = info(el);
            if (field.password && field.editable) active.add('password');
            if (field.codeField && field.editable) active.add('verification_code');
        }
        const label = (el.getAttribute('aria-label') || el.innerText || el.getAttribute('title') || '').trim();
        if (!label || label.length > 100) continue;
        if (code.test(label)) methods.add('verification_code');
        else if (password.test(label)) methods.add('password');
        if (el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true') {
            if (code.test(label)) active.add('verification_code');
            else if (password.test(label)) active.add('password');
        }
        if (/(?:发送|获取|接收).{0,6}验证码|(?:send|request).{0,8}(?:code|otp)/i.test(label)) active.add('verification_code');
        if (expand.test(label) && el.getAttribute('aria-expanded') !== 'true' && !(el.tagName === 'SUMMARY' && el.parentElement.open)) more = true;
      }
    }
    return {methods:[...new Set([...methods, ...active])], active:[...active], more};
}""".replace("FIELD_INFO", _FIELD_INFO)


def _visible_frame(frame) -> bool:
    """只有各层宿主均可见时，内嵌文档才可作为当前页面的证据。"""
    while frame.parent_frame:
        element = frame.frame_element()
        try:
            if not element.evaluate("""el => !el.closest('[inert],[aria-hidden=true]') &&
                    el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) && el.getClientRects().length > 0"""):
                return False
        finally:
            element.dispose()
        frame = frame.parent_frame
    return True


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
        self.identity_filled = False
        self.identity_origin = None
        self.code_requested = False
        self.code_wait_started = None
        self.resend_refs = set()
        self.code_card = None
        self.completed_code_card = None
        self.code_submit_guard = None
        self.transient_codes = set()
        self.tabs = {}
        self.tab = 0
        self.observed_page = None
        self.clicked_link = None
        self.redirects = {}
        self.protected_url = None
        self.pending_origin = None
        self.generation = 0
        self.refs = {}
        self.captioned_images = {}
        self.pending = {}
        self.secrets = set()
        self.query_values = set()
        self.loading_page = None
        self.loading_since = None
        self.verification_since = None
        self.verification_anchor = None

    def _mask_entered_code(self, source, value):
        """只在本机内存遮盖本人输入的验证码，防止站点在标题或提示中回显原值。"""
        if isinstance(value, str) and 4 <= len(value) <= 32 and _origin(source["frame"].url):
            self.transient_codes.add(value)
            self.secrets.update(_secret_forms((value,)))

    def _observe_code_input(self):
        """记录明确验证码控件的真人输入供脱敏，覆盖分格输入和填写后立即跳转的页面。"""
        binding = "__atlas_mask_" + uuid4().hex
        self.context.expose_binding(binding, self._mask_entered_code)
        self.context.add_init_script("""(() => {
            const mask = window[BINDING], info = FIELD_INFO;
            document.addEventListener('input', event => {
                const el = event.composedPath()[0];
                if (!event.isTrusted || !(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) || !info(el).challenge) return;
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
        for element in (*self.pending.values(), *self.captioned_images.values()):
            with suppress(Error):
                element.dispose()
        self.pending.clear()
        self.captioned_images.clear()
        self.pending_origin = None
        self.code_card = None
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
        started = monotonic()
        if self.context is not None or not _origin(url):
            raise BrowserTaskError("请使用 HTTP 或 HTTPS 站点地址启动一个新任务。")
        channel = os.environ.get("WEBTEST_ATLAS_BROWSER_CHANNEL", "chrome")
        if channel not in {"chrome", "msedge", "chromium"}:
            raise BrowserTaskError("请检查本机 Chromium 浏览器通道配置。")
        if login_method and storage_state is not None:
            raise BrowserTaskError("本次已指定登录方式，请从新的站点登录页面开始。")
        self.login_method = login_method
        self._mask_identity(storage_state, secrets)
        self.entry_url = url
        driver = self.resources.enter_context(sync_playwright())
        browser = driver.chromium.launch(channel=channel, headless=os.getenv("WEBTEST_ATLAS_HEADED", "1") == "0",
                                         timeout=25000)
        self.resources.callback(browser.close)
        self.context = browser.new_context(storage_state=storage_state, accept_downloads=False)
        # 方式可能在账号卡内才选定；在站点脚本运行前安装回显脱敏，覆盖原页和随后导航。
        self._observe_code_input()
        self.context.set_default_timeout(4000)
        self.context.on("page", self._new_tab)
        self.context.on("request", self._navigation)
        page = self.context.new_page()
        page.goto(url, wait_until="commit", timeout=25000)
        budget = min(_WAIT_RENDER_SECONDS, max(0, _START_WORKER_SECONDS - (monotonic() - started)))
        return self.observe(wait_seconds=budget)

    def _render_signal(self, page):
        """检查主文档和已显示的内嵌页，区分可用内容、加载提示与空壳。"""
        primary = page.main_frame.evaluate(_RENDER_SIGNAL)
        signal = primary["signal"]
        status = primary["status"]
        if 400 <= status <= 599:
            return "http_error", status
        if signal not in {"interactive", "content"}:
            for frame in page.frames:
                if frame == page.main_frame:
                    continue
                try:
                    if not _visible_frame(frame):
                        continue
                    inner = frame.evaluate(_RENDER_SIGNAL)["signal"]
                except Error:
                    if frame.is_detached():
                        continue
                    raise
                if inner in {"interactive", "content"}:
                    signal = inner
                    break
                if inner == "loading_indicator":
                    signal = inner
        if signal == "blank" and self._human_verification(page):
            signal = "interactive"
        return signal, None

    def _verification_frames(self, page):
        """取得可见文档、外层方式切换和真实窗口语义，用于区分默认登录面板与已发起的验证。"""
        contexts = {}
        for frame in page.frames:
            try:
                context = {"name": "", "switchable": False}
                if frame.parent_frame:
                    if not _visible_frame(frame):
                        continue
                    host = frame.frame_element()
                    try:
                        context = host.evaluate(FRAME_DESCRIPTION)
                        if not context["modal"] and contexts.get(frame.parent_frame, {}).get("switchable"):
                            context["switchable"] = True
                    finally:
                        host.dispose()
                context["otherMethodSelected"] = self.login_method in {"password", "verification_code"}
                contexts[frame] = context
                yield frame, context
            except Error as exc:
                if frame.is_detached() or "Execution context was destroyed" in str(exc):
                    continue
                raise

    def _human_verification(self, page):
        """原窗口中尚有活动的本人验证时暂停工具，离开或改写已绑定的短提示后重新观察。"""
        frames = dict(self._verification_frames(page))
        if self.verification_anchor:
            saved_frame, element, prompt = self.verification_anchor
            try:
                if saved_frame in frames and element.evaluate(BIND_VERIFICATION, [frames[saved_frame], prompt]):
                    return True
            except Error as exc:
                if not saved_frame.is_detached() and "Execution context was destroyed" not in str(exc):
                    raise
            with suppress(Error):
                element.dispose()
            self.verification_anchor = None
        for frame, context in frames.items():
            try:
                if frame.evaluate(FIND_VERIFICATION, context):
                    return True
            except Error as exc:
                if not frame.is_detached() and "Execution context was destroyed" not in str(exc):
                    raise
        return False

    def _observe_user_step(self, ref, hint):
        """核对当前快照中的验证区域或可见的唯一提示；只观察站点状态，不操作验证控件。"""
        page = self._active()
        if self._human_verification(page) or not (ref or hint):
            return self.observe()
        if hint is not None and (not isinstance(hint, str) or not 1 <= len(hint.strip()) <= 280):
            return self.observe()
        hint = hint.strip() if hint else None
        frames = dict(self._verification_frames(page))
        control = None
        if ref:
            if ref not in self.refs or page is not self.observed_page:
                return self.observe()
            control, _, _ = self._control(ref)
        elif hint:
            matches = [item for frame in frames for item in frame.get_by_text(hint, exact=True).all() if item.is_visible()]
            if len(matches) == 1:
                control = matches[0]
        if control is not None:
            element = control.element_handle(timeout=1000) if control.count() == 1 else None
            if element is not None:
                try:
                    frame = element.owner_frame()
                    prompt = element.evaluate(BIND_VERIFICATION, [frames[frame], hint]) if frame in frames else None
                    if prompt:
                        self.verification_anchor = (frame, element, prompt)
                finally:
                    if not self.verification_anchor:
                        element.dispose()
        return self.observe()

    def _wait_for_render(self, budget: float, restart: bool):
        """在同一加载段按实耗时间被动观察，窗口、表单输入和站点动作均由原任务持有。"""
        deadline = monotonic() + budget
        while True:
            page = self._active()
            if not _origin(page.url) and page.url != "about:blank":
                raise BrowserTaskError("当前标签页不是网站页面，请切回任务的网站标签页。")
            try:
                signal, status = self._render_signal(page)
            except Error as exc:
                # 主框架或子框架切换文档时可能暂时无法读 DOM，继续等待新文档。
                if page.is_closed():
                    continue
                if "Execution context was destroyed" not in str(exc) and "Frame was detached" not in str(exc):
                    raise
                signal, status = "blank", None
            if page != self._active():
                continue
            now = monotonic()
            # 同一窗口连续重定向时仍是同一段等待；真正出现内容后，下次加载才重新计时。
            if page != self.loading_page or self.loading_since is None:
                self.loading_page, self.loading_since = page, now
            elapsed = now - self.loading_since
            if signal in {"interactive", "content", "http_error"}:
                self.loading_since = None
                result = {"state": "ready", "signal": signal, "waited_seconds": int(elapsed)}
                if status is not None:
                    result["http_status"] = status
                return page, result
            if restart and elapsed >= _RENDER_TIMEOUT_SECONDS:
                self.loading_since, elapsed = now, 0
            restart = False
            remaining = _RENDER_TIMEOUT_SECONDS - elapsed
            if remaining <= 0 or now >= deadline:
                return page, {"state": "timed_out" if remaining <= 0 else "loading",
                              "signal": signal, "waited_seconds": int(elapsed)}
            try:
                page.wait_for_timeout(min(_RENDER_POLL_SECONDS, deadline - now, remaining) * 1000)
            except Error:
                if not page.is_closed():
                    raise

    def observe(self, offset: int = 0, *, wait_seconds=None, restart: bool = False, wait_verification: bool = False) -> dict:
        """在当前窗口读取验证及发码反馈；明确的本人验证优先于被遮挡的验证码框。"""
        if restart and self.code_wait_started is not None:
            self.code_wait_started = monotonic()
        observation = self._snapshot(offset, wait_seconds, restart)
        if wait_verification and observation.get("human_verification") and observation["render"]["state"] == "loading":
            deadline = min(monotonic() + _WAIT_VERIFICATION_SECONDS, self.verification_since + _RENDER_TIMEOUT_SECONDS)
            while monotonic() < deadline and self._human_verification(self._active()):
                self._active().wait_for_timeout(max(0, min(_RENDER_POLL_SECONDS, deadline - monotonic())) * 1000)
            observation = self._snapshot(offset, 0, False)
        if self.code_wait_started is None:
            return observation
        # 站点可能先显示原表单，再异步拒绝发码。给页面反馈和迟挂载的输入框留出时间。
        deadline = monotonic() + 4
        while True:
            if observation.get("human_verification"):
                return observation
            elapsed = monotonic() - self.code_wait_started
            failure = _CODE_SEND_ERROR.search(observation["snapshot"])
            if failure:
                self.code_wait_started = None
                observation["otp_input"] = {"state": "send_error", "reason": failure[0]}
                return observation
            refs = self.code_fields()
            feedback = observation["snapshot"]
            if refs and (_CODE_SENT.search(feedback) or elapsed >= 1 and not _CODE_SENDING.search(feedback)):
                observation["otp_input"] = {"state": "ready", "refs": refs, "waited_seconds": int(elapsed)}
                return observation
            if monotonic() >= deadline or elapsed >= _RENDER_TIMEOUT_SECONDS:
                observation["otp_input"] = {"state": "waiting", "waited_seconds": int(elapsed)}
                return observation
            self._active().wait_for_timeout(250)
            observation = self._snapshot(offset, 0, False)

    def _snapshot(self, offset: int, wait_seconds, restart: bool) -> dict:
        """用 Playwright 的 AI 快照读取实际可访问内容，每次仅公开这一页快照的引用。"""
        page, render = self._wait_for_render(_OBSERVE_RENDER_SECONDS if wait_seconds is None else wait_seconds, restart)
        self._clear_refs()
        self.generation += 1
        self.observed_page = page
        verification = self._human_verification(page)
        text = page.aria_snapshot(mode="ai")
        lines, size, next_offset = [], 0, None
        code_control = code_available = False
        short_resends = {}
        self.resend_refs.clear()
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
                if not verification and role == "figure" and name:
                    image = bind_captioned_image(page.locator(f"aria-ref={match[1]}"), name)
                    if image is not None:
                        self.captioned_images[public_ref] = image
                if role in {"button", "link"} and _ISSUE_CODE.search(name):
                    code_control = True
                    code_available |= "[disabled]" not in line[node.end():]
                elif role in {"button", "link"} and _SHORT_RESEND.search(name):
                    short_resends[public_ref] = "[disabled]" not in line[node.end():]
                if role in {"textbox", "searchbox", "combobox", "spinbutton"}:
                    end = re.sub(r":.*$", "", end)
                line = self._text(line[:match.start()]) + f"[ref={public_ref}]" + self._text(end)
            else:
                line = self._text(line)
            lines.append(line[:_SNAPSHOT_SIZE])
            size += len(lines[-1]) + 1
        # title() 等待驱动期间可能派发新标签事件。本次使用已知列表，下次观察再包含新标签。
        tabs = [{"id": key, "title": self._text(p.title())[:220], "origin": self._text(_origin(p.url))}
                for key, p in tuple(self.tabs.items()) if not p.is_closed()]
        observation = {"title": self._text(page.title())[:220], "origin": self._text(_origin(page.url)),
                       "tab": self.tab, "tabs": tabs, "snapshot": "\n".join(lines), "next_offset": next_offset,
                       "render": render}
        if self.captioned_images:
            observation["image_choices"] = [{"ref": ref, "caption": self._text(self.refs[ref][2])}
                                            for ref in self.captioned_images]
        if verification:
            now = monotonic()
            if restart or self.verification_since is None:
                self.verification_since = now
            elapsed = now - self.verification_since
            observation["human_verification"] = verification
            observation["render"] = {"state": "timed_out" if elapsed >= _RENDER_TIMEOUT_SECONDS else "loading",
                                     "signal": "human_verification", "waited_seconds": int(elapsed)}
        elif self.verification_since is not None:
            self.verification_since = None
            if self.code_wait_started is not None:
                # 人工验证结束才重新计算短信框挂载时间，原发码动作保持已执行。
                self.code_wait_started = monotonic()
        if self.login_method:
            observation["login_method"] = self.login_method
        if self.code_requested:
            observation["code_requested"] = True
        # 业务页面同样会有“重新获取”按钮。只有当前身份的验证码表单才能把它用作重发。
        if short_resends and not verification and self.code_fields():
            self.resend_refs.update(short_resends)
            code_control = True
            code_available |= any(short_resends.values())
        if code_control:
            observation["code_request_control"] = True
        if code_available:
            observation["code_request_available"] = True
        return observation

    def _control(self, ref: str):
        """只接受最近一次公开快照中的控件引用，拒绝页面选择器及任意表达式。"""
        entry = self.refs.get(ref)
        page = self._active()
        if entry is None or page is not self.observed_page:
            raise BrowserTaskError(_STALE)
        native, role, name = entry
        return page.locator(f"aria-ref={native}"), role, name

    def _guard_code_submit(self, control, enter):
        """同一次填码后拦住重复登录；页面换表单或实际修改协议选择后可继续。"""
        frame, guard = self.code_submit_guard
        element = control.element_handle(timeout=1500)
        if element is None:
            raise BrowserTaskError(_STALE)
        try:
            if element.owner_frame() is not frame or frame.is_detached():
                return
            # 导航后旧文档已销毁；将其与新页面的控件分开，避免误伤登录后的业务提交。
            try:
                same_document = guard.evaluate("s => s.field.isConnected && !!s.field.getClientRects().length")
            except Error:
                self.code_submit_guard = None
                return
            if same_document and not element.evaluate(r"""(el, [state, enter]) => {
                if (!state.scope.contains(el)) return true;
                const name = (el.getAttribute('aria-label') || el.innerText || (el.type === 'submit' ? el.value : '')).trim();
                const submit = (el.form && el.form === state.field.form && el.type === 'submit') || (enter && el === state.field) ||
                    /^(?:登\s*[录陆]|确认登录|立即登录|验证并登录|log\s*in|sign\s*in|verify|submit)$/i.test(name);
                if (!submit) return true;
                const current = state.selection();
                if (state.attempt === current) return false;
                state.attempt = current;
                return true;
            }""", [guard, enter]):
                raise BrowserTaskError("本次验证码已尝试提交登录，请先观察站点结果。站点提示错码或过期时重新打开验证码卡。")
        finally:
            element.dispose()

    def login_options(self, method_refs=None):
        """从当前页和可见内嵌页核实方式，允许 Agent 用当前观察中的真实控件说明特殊命名。"""
        page = self._active()
        methods = {}
        active = set()
        more = False
        for frame in page.frames:
            if not _origin(frame.url):
                continue
            try:
                if not _visible_frame(frame):
                    continue
                data = frame.evaluate(_LOGIN_OPTIONS)
                for method in data["methods"]:
                    methods.setdefault(method, _origin(frame.url))
                active.update(data["active"])
                more |= data["more"]
            except Error:
                if frame is page.main_frame:
                    raise
        if method_refs is not None and (not isinstance(method_refs, dict)
                                        or set(method_refs) - {"password", "verification_code"}):
            raise BrowserTaskError("请用当前页面的密码或验证码方式控件说明可选项。")
        for method, ref in (method_refs or {}).items():
            control, role, _ = self._control(ref)
            if not control.is_visible() or role not in {"button", "tab", "link", "radio", "textbox",
                                                        "combobox", "option", "menuitem", "generic"}:
                raise BrowserTaskError(_STALE)
            element = control.element_handle(timeout=1500)
            if not element:
                raise BrowserTaskError(_STALE)
            try:
                frame = element.owner_frame()
                if not frame:
                    raise BrowserTaskError(_STALE)
                methods[method] = _origin(frame.url)
            finally:
                element.dispose()
        sources = set(methods.values())
        return {"origin": sources.pop() if len(sources) == 1 else _origin(page.url),
                "methods": [key for key in ("password", "verification_code") if key in methods],
                "active_method": active.pop() if len(active) == 1 else None,
                "more_options": bool(more and len(methods) < 2)}

    def select_login_method(self, method):
        """记住本机卡确认的方式并刷新观察，先前的字段引用随旧快照失效。"""
        if method not in {"password", "verification_code"}:
            raise BrowserTaskError("请选择当前页面提供的登录方式。")
        self.login_method = method
        return self.observe()

    def action(self, action: str, ref: str | None = None, value: str | None = None, tab: int | None = None) -> dict:
        """执行一次模型选定的页面动作，再返回真实的新页面和可复用的动作语义。"""
        if action == "observe":
            if value is not None and not str(value).isdigit():
                raise BrowserTaskError("请使用上一份观察给出的下一段位置。")
            return self.observe(int(value or 0))
        page = self._active()
        role, name = "", ""
        if action == "wait_for_user":
            return self._observe_user_step(ref, value)
        # 验证可能在上个快照之后才出现；先重新核对，再决定能否点击、按键或填表。
        if self._human_verification(page):
            return self.observe()
        if action == "set_slider":
            control, role, name = self._control(ref)
            if role != "slider":
                raise BrowserTaskError("请使用本次观察中业务数值滑块的控件引用。")
            measured = set_slider(control, value)
            self.query_values.add(str(value))
        elif action in {"click", "fill", "press", "select", "resend_code"}:
            control, role, name = self._control(ref)
            if action == "click" and ref in self.captioned_images:
                control = current_captioned_image(control, name, self.captioned_images[ref])
            # 按钮名来自当前快照。通用点击或回车也要遵守用户已确认的发码选择。
            if not name and role in {"generic", "button", "link"} and action in {"click", "press", "resend_code"}:
                # 有些站点把发码按钮写成可点击的 span；快照的引用有时只有下级可见文字。
                label = control.evaluate("el => (el.innerText || '').trim().slice(0, 80)")
                if _ISSUE_CODE.fullmatch(label):
                    name = label
            issues_code = bool(_ISSUE_CODE.search(name)) or ref in self.resend_refs
            if action == "resend_code" and not issues_code:
                raise BrowserTaskError("请先观察本次已发验证码的站点和重发控件。")
            if issues_code and (action in {"click", "resend_code"} or action == "press" and value in {"Enter","Space"}):
                if not self.identity_filled or not self.login_method:
                    raise BrowserTaskError("请先确认登录方式与账号，并通过本机卡填写该身份。")
                if self.code_requested and action != "resend_code":
                    raise BrowserTaskError("本次已操作发码，请等待本人验证；明确要求重新发送时使用 resend_code。")
                self.code_requested = True
                self.code_wait_started = monotonic()
            elif self.code_submit_guard and (action == "click" or action == "press" and value in {"Enter", "Space"}):
                self._guard_code_submit(control, action == "press" and value == "Enter")
            if action in {"click", "resend_code"}:
                if role == "link" or ref in self.captioned_images:
                    href = control.evaluate("el => el.closest('a[href]')?.href || ''")
                    self.clicked_link = href if _origin(href) else None
                control.click(timeout=6500)
            elif action == "fill":
                info = control.evaluate(_FIELD_INFO)
                if info["challenge"]:
                    raise BrowserTaskError("短信或邮箱验证码请用 request_code 打开本机卡。站点要求的其他人工验证请在原窗口完成。")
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
        if action == "set_slider":
            observed["performed"]["value"] = measured
        return observed

    def _target(self, ref, kind):
        """检查真实控件类型和所属文档，保存精确元素防止等待卡片时重定向或替换。"""
        control, _, _ = self._control(ref)
        element = control.element_handle(timeout=1500)
        if element is None:
            raise BrowserTaskError(_STALE)
        info = element.evaluate(_FIELD_INFO, self.code_requested)
        owner = element.owner_frame()
        if not owner or not info[kind] or not info["editable"]:
            element.dispose()
            if kind == "codeField":
                raise BrowserTaskError("所选控件与短信或邮箱验证码框不符，请重新观察。")
            raise BrowserTaskError("所选控件与登录字段不符，请重新观察并选择账号或密码框。")
        try:
            return element, _private_origin(owner.url)
        except BrowserTaskError:
            element.dispose()
            raise

    def inspect(self, username_ref=None, password_ref=None) -> str:
        """从浏览器读取填写来源，供本机卡片显示；不读取账号或密码。"""
        if self.login_method == "verification_code" and password_ref:
            raise BrowserTaskError("本次使用验证码登录，请选择手机号或邮箱框。通过本机验证码卡另行填写验证码。")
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
                     username_ref=None, password_ref=None, login_method=None) -> dict:
        """仅填写刚才核实且仍然挂载在同一来源的精确元素，之后只返回脱敏观察。"""
        if login_method is not None:
            if login_method not in {"password","verification_code"}:
                raise BrowserTaskError("请选择当前页面提供的登录方式。")
            self.login_method = login_method
        if self.login_method == "verification_code" and password_ref:
            raise BrowserTaskError("验证码登录的身份卡只填写账号，验证码请使用本机验证码卡。")
        fields = [(ref, kind, value) for ref, kind, value in
                  ((username_ref, "account", username), (password_ref, "password", password)) if ref]
        if not fields or set(self.pending) != {ref for ref, _, _ in fields}:
            raise BrowserTaskError(_STALE)
        self.secrets.update(_secret_forms((username, password)))
        for ref, kind, value in fields:
            # 本人验证可能在身份卡打开期间或刚填完账号时出现；将当前现场交回原运行。
            if self._human_verification(self._active()):
                return self.observe()
            pinned = self.pending[ref]
            owner = pinned.owner_frame()
            info = pinned.evaluate(_FIELD_INFO)
            if not owner or _private_origin(owner.url) != expected_origin or not info[kind] or not info["editable"]:
                raise BrowserTaskError(_STALE)
            pinned.fill(value, timeout=3000)
        self.identity_filled = True
        self.identity_origin = expected_origin
        result = self.observe()
        result["performed"] = {"action": "fill_private", "role": "textbox", "name": "本机身份填写"}
        return result

    def code_fields(self):
        """从最近的真实快照找出可输入的一次性验证码框，只返回控件引用。"""
        if not self.identity_filled or self._active() is not self.observed_page or self._human_verification(self.observed_page):
            return []
        fields = []
        for ref, (_, role, _) in self.refs.items():
            if role not in {"textbox", "spinbutton", "searchbox", "combobox"}:
                continue
            control, _, _ = self._control(ref)
            if control.count() != 1:
                continue
            element = control.element_handle(timeout=1500)
            if element is None:
                continue
            try:
                owner = element.owner_frame()
                info = element.evaluate(_FIELD_INFO, self.code_requested)
                if (owner and _origin(owner.url) == self.identity_origin and _visible_frame(owner)
                        and info["codeField"] and info["editable"] and element.is_visible()):
                    fields.append(ref)
            finally:
                element.dispose()
        if len(fields) > 1:
            try:
                targets = self._code_targets(fields, self.identity_origin)
            except BrowserTaskError:
                # 多个完整框或不同表单各有一部分时，无法自动决定应将哪一组交给私有卡。
                return []
            for element in targets.values():
                element.dispose()
        return fields

    def inspect_code(self, refs, card_id, expected_origin):
        """把本次验证码卡绑定到原标签页和真实可见的验证码元素，不读取元素值。"""
        if not self.identity_filled or not isinstance(card_id, str) or not card_id:
            raise BrowserTaskError("请先在本运行确定登录身份，再打开验证码卡。")
        if self._human_verification(self._active()):
            self.code_wait_started = monotonic()
            raise BrowserTaskError("原页面当前需本人验证，完成后继续验证码步骤。")
        targets = self._code_targets(refs, expected_origin)
        for old in self.pending.values():
            old.dispose()
        self.pending = targets
        self.pending_origin = expected_origin
        self.code_card = card_id
        self.code_wait_started = None
        return expected_origin

    def _code_targets(self, refs, expected_origin):
        """核实同一登录来源的单框或同一表单中按页面顺序排列的单字符格，调用方使用后释放元素。"""
        if not isinstance(refs, list) or not 1 <= len(refs) <= 32 or not all(isinstance(r, str) for r in refs) or len(set(refs)) != len(refs):
            raise BrowserTaskError("请指明当前页面的验证码框，分格验证码按页面顺序提供各格。")
        targets = {}
        first_frame = None
        try:
            previous = None
            for ref in refs:
                element, origin = self._target(ref, "codeField")
                targets[ref] = element
                owner = element.owner_frame()
                if origin != expected_origin or (first_frame is not None and first_frame is not owner):
                    raise BrowserTaskError("验证码框所在页面与本次账号的登录页面不符。")
                first_frame = owner
                if not element.is_visible() or (len(refs) > 1 and element.evaluate("el => el.maxLength") != 1):
                    raise BrowserTaskError("请指明实际可见的验证码框，只有单字符分格可合并填写。")
                if previous is not None and not element.evaluate("""(el, previous) =>
                    el.form === previous.form && el.getRootNode() === previous.getRootNode() &&
                    el.closest('fieldset,[role=group]') === previous.closest('fieldset,[role=group]') &&
                    Boolean(previous.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)""", previous):
                    raise BrowserTaskError("请按同一表单、同一组的显示顺序选择验证码输入格。")
                previous = element
            return targets
        except (Error, BrowserTaskError):
            for element in targets.values():
                with suppress(Error):
                    element.dispose()
            raise

    def fill_code(self, card_id, code, expected_origin):
        """将卡片交来的码一次性填入原控件；站点自动提交或回执重试时不会再填。"""
        if card_id and card_id == self.completed_code_card:
            return
        if not card_id or self.code_card != card_id or self.pending_origin != expected_origin or self._active() is not self.observed_page:
            raise BrowserTaskError(_STALE)
        if not isinstance(code, str) or not 1 <= len(code) <= 64 or not code.isprintable() or not code.strip():
            raise BrowserTaskError("请填写本次收到的验证码。")
        if self._human_verification(self._active()):
            self.code_wait_started = monotonic()
            raise BrowserTaskError("原页面当前需本人验证，完成后继续验证码步骤。")
        elements = list(self.pending.values())
        if not elements or (len(elements) > 1 and len(code) != len(elements)):
            raise BrowserTaskError("验证码长度与页面提供的输入格数不符。")
        # 页面有时会在最后一个输入事件自动登录。开始填写即消费绑定，超时后只允许重新观察。
        self.code_card = None
        self.transient_codes.add(code)
        self.secrets.update(_secret_forms((code,)))
        if self.code_submit_guard:
            with suppress(Error):
                self.code_submit_guard[1].evaluate("s => s.detach()")
                self.code_submit_guard[1].dispose()
        self.code_submit_guard = None
        for index, element in enumerate(elements):
            owner = element.owner_frame()
            info = element.evaluate(_FIELD_INFO, self.code_requested)
            if (not owner or owner.page is not self._active() or _private_origin(owner.url) != expected_origin
                    or not info["codeField"] or not info["editable"] or not element.is_visible()):
                raise BrowserTaskError(_STALE)
            if index == 0:
                # 自动提交的表单也留下本次尝试标记，不采集请求、表单值或协议文字。
                guard = element.evaluate_handle("""field => {
                    const scope = field.form || field.closest('[role=dialog]') || field.ownerDocument;
                    const selection = () => [...scope.querySelectorAll('input[type=checkbox],[role=checkbox]')]
                        .map(el => el.checked || el.getAttribute('aria-checked') === 'true' ? '1' : '0').join('');
                    const state = {field, scope, selection, attempt:null};
                    const submitted = () => { state.attempt = selection() };
                    state.detach = () => field.form?.removeEventListener('submit', submitted, true);
                    field.form?.addEventListener('submit', submitted, {capture:true, once:true});
                    return state;
                }""")
                self.code_submit_guard = (owner, guard)
            element.fill(code if len(elements) == 1 else code[index], timeout=3000)
        self.completed_code_card = card_id

    def export_state(self):
        """导出可复用的会话，排除站点在表单或本地存储回显过的一次性验证码。"""
        state = self.context.storage_state()
        if self.transient_codes:
            forbidden = _secret_forms(self.transient_codes)
            for entries in [state["cookies"], *(origin["localStorage"] for origin in state["origins"])]:
                entries[:] = [item for item in entries if not any(
                    secret in item["name"] or secret in item["value"] for secret in forbidden)]
        return state

    def restore(self, storage_state: dict, secrets, expected_origin=None) -> dict:
        """在已核实登录来源的原上下文恢复选中身份，使用 GET 重新读取原业务目标。"""
        if self.login_method == "verification_code":
            raise BrowserTaskError("本次指定了验证码登录，请继续当前页面上的验证。")
        if self._active() is not self.observed_page:
            raise BrowserTaskError(_STALE)
        if not self.pending and (not expected_origin or self.login_options()["origin"] != expected_origin):
            raise BrowserTaskError(_STALE)
        for element in self.pending.values():
            owner = element.owner_frame()
            if (not owner or _private_origin(owner.url) != self.pending_origin
                    or not element.evaluate("el => el.isConnected")):
                raise BrowserTaskError(_STALE)
        self._mask_identity(storage_state, secrets)
        page, tab = self._active(), self.tab
        target = self.protected_url or self.entry_url
        self._clear_refs()
        self.context.set_storage_state(storage_state)
        self.tab = tab
        page.goto(target, wait_until="commit", timeout=15000)
        return self.observe()

    def dispatch(self, operation: str, arguments: dict):
        """分派有限的本地指令，阻断带有 URL、输入值或调用栈的驱动错误。"""
        try:
            if operation == "start":
                return self.start(**arguments)
            if operation == "action":
                return self.action(**arguments)
            if operation == "wait_for_render" and self.context:
                return self.observe(wait_seconds=_WAIT_RENDER_SECONDS, restart=arguments.get("restart", False),
                                    wait_verification=True)
            if operation == "inspect":
                return self.inspect(**arguments)
            if operation == "login_options":
                return self.login_options(**arguments)
            if operation == "select_login_method":
                return self.select_login_method(**arguments)
            if operation == "private":
                return self.fill_private(**arguments)
            if operation == "code_fields":
                return self.code_fields()
            if operation == "inspect_code":
                return self.inspect_code(**arguments)
            if operation == "fill_code":
                return self.fill_code(**arguments)
            if operation == "state" and self.context:
                return self.export_state()
            if operation == "restore" and self.context:
                return self.restore(**arguments)
            if operation == "method" and self.context:
                return self._text(arguments["method"], semantic=True)
            if operation == "close":
                return True
        except (Error, OSError, TypeError, ValueError, OverflowError):
            if operation in {"private", "inspect", "action", "code_fields", "inspect_code", "fill_code"}:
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


def wait_for_render(handle: dict, *, restart: bool = False) -> dict:
    """分段等待原窗口出现可用内容；明确续办时可以为已超时的加载段重新计时。"""
    return call_worker(handle, "wait_for_render", restart=restart)


def inspect_private(handle: dict, *, username_ref=None, password_ref=None) -> str:
    """让可信端核对本机身份卡需要展示的真实登录来源。"""
    return call_worker(handle, "inspect", username_ref=username_ref, password_ref=password_ref)


def login_options(handle: dict, *, method_refs=None) -> dict:
    """读取任务当前页面确认的方式与来源，候选不触发点击或发送。"""
    return call_worker(handle, "login_options", method_refs=method_refs)


def select_login_method(handle: dict, method: str) -> dict:
    """把本次选择交给原浏览器，返回下一步使用的新观察。"""
    return call_worker(handle, "select_login_method", method=method)


def code_fields(handle: dict) -> list[str]:
    """在当前运行上查找可用于本机验证码卡的真实字段引用。"""
    return call_worker(handle, "code_fields")


def inspect_code(handle: dict, refs: list[str], card_id: str, expected_origin: str) -> str:
    """在当前账号已授权的登录来源固定一次性验证码字段。"""
    return call_worker(handle, "inspect_code", refs=refs, card_id=card_id, expected_origin=expected_origin)


def fill_code(handle: dict, card_id: str, code: str, expected_origin: str) -> None:
    """仅在本机认证连接内传递验证码，对外只确认是否已填写。"""
    return call_worker(handle, "fill_code", card_id=card_id, code=code, expected_origin=expected_origin)


def fill_private(handle: dict, *, username_ref=None, password_ref=None, username: str, password: str | None,
                 expected_origin: str, login_method=None) -> dict:
    """通过私有本机连接填入用户确认的字段，返回与普通操作相同的脱敏观察。"""
    return call_worker(handle, "private", username_ref=username_ref, password_ref=password_ref,
                       username=username, password=password, expected_origin=expected_origin, login_method=login_method)


def export_state(handle: dict) -> dict:
    """仅供可信端将已确认身份的会话保存到该账号的本机加密存储。"""
    return call_worker(handle, "state")


def restore_session(handle: dict, *, storage_state: dict, secrets=(), expected_origin=None) -> dict:
    """将一个已选账号的获准会话装回原任务，并重新观察此前的业务 GET 目标。"""
    return call_worker(handle, "restore", storage_state=storage_state, secrets=secrets, expected_origin=expected_origin)


def clean_method(handle: dict, method: str) -> str:
    """持久化查询方法前去除本次实际输入、身份秘密和完整临时网址。"""
    return call_worker(handle, "method", method=method)


def close_browser(handle: dict) -> None:
    """结束该运行，释放 Chromium 及工作进程持有的私有状态。"""
    call_worker(handle, "close")


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    with ExitStack() as stack:
        serve(_Session(stack).dispatch)
