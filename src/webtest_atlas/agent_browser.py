"""一个运行使用一个真实浏览器，以页面快照中的临时引用操作当前控件。"""

import html
import hashlib
import json
import os
import re
import sys
from contextlib import ExitStack, suppress
from datetime import UTC, datetime, timedelta
from time import monotonic
from urllib.parse import quote, quote_plus, unquote, urljoin, urlsplit
from uuid import uuid4

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout, sync_playwright

from .action_completion import wait_action, watch_action
from .agent_transport import BrowserTaskError, ControlDenied, call_worker, launch_worker, serve
from .static_assets import StaticAssets
from .auth_receivers import can_request, origin as _origin, permits, private_origin
from .browser_controls import (
    AGREEMENT_LABEL, AGREEMENT_STATE, BIND_LOGIN, CONTROL_INFO, FORM_NATIVE, PANEL_METHOD, auth_entry, check_submit, check_write,
    labels, read_access, unsafe_login_label, write_target,
)
from .business_slider import SLIDER_UNAVAILABLE, set_slider
from .human_verification import BIND_VERIFICATION, FIND_VERIFICATION, FRAME_DESCRIPTION
from .captioned_image import bind_captioned_image, current_captioned_image
from .query_page import evidence_image, observe_query, redact_observation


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
_RECEIVER_TIMEOUT_SECONDS = 180
_WAIT_RENDER_SECONDS = 20
_WAIT_VERIFICATION_SECONDS = 12
_RENDER_TIMEOUT_SECONDS = 60
_RENDER_POLL_SECONDS = .25
_START_WORKER_SECONDS = 52  # IPC 限时 65 秒，余量供最后一次快照和结果传输。
_REQUEST_TYPES = {"document", "xhr", "fetch"}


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
    const scripted = Array.from(document.scripts).some(s => !s.type || s.type === 'module' ||
        s.type.includes('javascript') || s.type.includes('ecmascript'));
    const chrome = 'header,nav,footer,aside,[role=banner],[role=navigation],[role=contentinfo],[role=complementary]';
    const available = el => !el.closest('[inert],[aria-hidden=true]') &&
        el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true});
    const explicitMain = Array.from(document.querySelectorAll('main,[role=main]')).find(available);
    // 没有主区域地标的应用也要排除通用导航和装饰标题。
    const shell = scripted && document.querySelector(chrome) && document.querySelector('h1,h2,h3,[role=heading]');
    const main = explicitMain || (shell && document.body);
    // 有些页面挂载后遗留 busy 属性。用实际加载反馈交叉核实，不能把旧数据当作新结果。
    if (main && main.getAttribute('aria-busy') === 'true' &&
        (Array.from(main.querySelectorAll(indicators)).some(visible) ||
         (main.innerText || '').split(/\r?\n/).some(line => placeholder(line.trim())))) {
        return {signal:'loading_indicator', scripted, scoped:true,
            status:performance.getEntriesByType('navigation')[0]?.responseStatus || 0};
    }
    const busy = main && (main.getAttribute('aria-busy') === 'true' ||
        Array.from(main.querySelectorAll(indicators)).some(visible) ||
        (main.innerText || '').split(/\r?\n/).some(line => placeholder(line.trim())));
    // 脚本路由会先留下公共侧栏和标题。只用主区域里的正文、实际表单或可操作内容判断。
    // 可见对话框、独立登录表单和明确的状态反馈也可以成为下一步的操作对象。
    const scoped = main && (scripted || busy);
    const roots = scoped ? [main, ...Array.from(document.querySelectorAll(
        'dialog[open],[role=dialog],[role=alertdialog],[role=alert],form')).filter(el =>
            !main.contains(el) && available(el) && !el.closest(chrome))] : [document];
    const ignoreChrome = !scoped && Array.from(document.querySelectorAll(indicators)).some(
        el => !el.closest(chrome) && visible(el));
    const decoration = 'h1,h2,h3,h4,h5,h6,[role=heading],[role=toolbar]';
    // 标题旁的消息图标和悬浮按钮不能证明正文已到达。
    const auxiliary = el => {
        if (!scoped || !main.contains(el)) return false;
        const container = el.closest(chrome + ',' + decoration);
        if (container && main.contains(container)) return true;
        const tool = el.closest('button,[role=button],a[href]');
        return tool && !tool.closest('form') && (!tool.innerText.trim() ||
            (tool.hasAttribute('aria-label') && tool.innerText.trim().length === 1) ||
            getComputedStyle(tool).position === 'fixed');
    };
    let signal = busy || ignoreChrome ? 'loading_indicator' : scoped ? 'main_pending' : 'blank';
    for (const root of roots) {
        if (Array.from(root.querySelectorAll(controls)).some(el =>
            visible(el) && !el.matches(':disabled') && !el.closest('[inert],[aria-disabled=true],[aria-hidden=true]') &&
            !auxiliary(el) && !(ignoreChrome && el.closest(chrome)) &&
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
                    if (auxiliary(el) || ignoreChrome && el.closest(chrome)) continue;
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
    return {signal, scripted, scoped:!!scoped, status:performance.getEntriesByType('navigation')[0]?.responseStatus || 0};
}"""

# 登录后工作台可能只挂载了公共导航。要求入口本身能命中鼠标，不接受空侧栏、装饰图或被遮挡的按钮。
_LANDING_NAVIGATION = r"""() => {
    const visible = el => el.getClientRects().length &&
        el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true});
    if ([...document.querySelectorAll('input[type=password],input[autocomplete~=one-time-code],dialog[open],[aria-modal=true]')]
        .some(visible)) return false;
    const shell = 'nav,aside,header,[role=navigation],[role=complementary],[role=banner]';
    const targets = 'a[href],button,[role=button],[role=menuitem],[aria-haspopup],img[alt],[role=img][aria-label]';
    for (const zone of document.querySelectorAll(shell)) {
        if (zone.closest('main,[role=main]') || !visible(zone)) continue;
        for (const el of zone.querySelectorAll(targets)) {
            if (!visible(el) || el.closest('form,[inert],[aria-hidden=true],[aria-disabled=true],:disabled')) continue;
            if (el.matches('img,[role=img]') && getComputedStyle(el).cursor !== 'pointer') continue;
            if (!(el.getAttribute('aria-label') || el.alt || el.innerText || '').trim()) continue;
            const b = el.getBoundingClientRect();
            const hit = document.elementFromPoint(b.x+b.width/2,b.y+b.height/2);
            if (hit && el.contains(hit)) return true;
        }
    }
    return false;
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
    const isPrivatePassword = el.tagName === 'INPUT' && (type === 'password' || auto.split(' ').includes('current-password'));
    return {
        password: isPrivatePassword && !codeField && !auto.split(' ').includes('new-password'),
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
        const linked = (PANEL_METHOD)(el);
        if (linked) {
            methods.add(linked);
            if (el.getAttribute('aria-selected') === 'true') active.add(linked);
            continue;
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
}""".replace("FIELD_INFO", _FIELD_INFO).replace("PANEL_METHOD", PANEL_METHOD)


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


def _private_origin(url: str) -> str:
    """私有字段与认证接收方统一使用安全来源判定。"""
    origin = private_origin(url)
    if not origin:
        raise BrowserTaskError("该登录控件未处于 HTTPS 或本机回环页面，无法填写身份。")
    return origin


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
        self.code_field_available_before = False
        self.issue_response = None
        self.issuing_code = False
        self.code_wait_started = None
        self.resend_refs = set()
        self.code_card = None
        self.completed_code_card = None
        self.login_binding = None
        self.post_frame = None
        self.denied_controls = set()
        self.transient_codes = set()
        self.tabs = {}
        self.tab = 0
        self.observed_page = None
        self.business_history = []
        self.tab_recovery = None
        self.protect_entry = False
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
        self.unfinished_action = None
        self.blocked_submission = False
        self.post_scope = None
        self.business_origin = None
        self.authentication_action = False
        self.business_redirect = None
        self.business_navigation_error = None
        self.reentry_url = None
        # 只在当前操作中核对控件声明的导航地址和收到的候选，不保留查询参数、头或正文。
        self.action_requests = None
        self.action_document = None
        self.functional_action = None
        self.functional_trail = []
        self.record_reads = {}
        self.navigation_read = None
        self.assets = None
        # 只在登录动作中按实际请求对象配对响应。动作结束后仅保留脱敏结论。
        self.login_posts = None
        self.last_login_transport = None
        self.late_login_request = None
        self.receiver_scope = None
        self.receiver_cards = False
        self.pending_receiver = None
        self.approved_receiver = None
        self.activity = None
        self.submission_pending = None
        self.login_landing = None
        self.guarded_targets = set()
        self.blocked_redirect = False
        self.code_autosubmit = False

    def pump(self):
        """空闲时让驱动派发异步请求和页面事件。保持原有路由守卫，不切换窗口或主动读取表单。"""
        page = next((p for p in tuple(self.tabs.values()) if not p.is_closed()), None)
        if page is not None:
            try:
                page.wait_for_timeout(40)
            except Error:
                # 使用者可能在等待期间关掉了标签。驱动本身异常则交由工作进程的退出逻辑处理。
                if not page.is_closed() and self.context.browser.is_connected():
                    raise

    def _guard_redirects(self, frame):
        """由 Chromium 使用原连接、CORS 和 Cookie。独立回读不能改址，认证和提交不能随跳转重放。"""
        # 跨站 iframe 可能有独立的 Chromium 网络进程。只给顶层页挂监听会漏掉该框架的重定向。
        # 同进程子框架由父级会话负责，只有驱动明确说明共享时才回到父级，其他错误停止填表。
        owner = frame
        while True:
            try:
                session = self.context.new_cdp_session(owner)
                break
            except Error as exc:
                if not owner.parent_frame or "does not have a separate CDP session" not in str(exc):
                    raise
                owner = owner.parent_frame
        target = session.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        if target in self.guarded_targets:
            session.detach()
            return

        def check_response(event):
            """在浏览器跟随前阻止独立重读改址。写请求不得重放原文，只接受同源无参数回跳。"""
            key = {"requestId": event["requestId"]}
            method, status = event["request"]["method"], event.get("responseStatusCode")
            if (self.reentry_url and method == "GET" and event.get("resourceType") == "Document"
                    and event["request"]["url"] == self.reentry_url and status in {301, 302, 303, 307, 308}):
                self.business_navigation_error = "重进时原地址发生跳转，已在跟随前停止。"
                session.send("Fetch.failRequest", {**key, "errorReason": "BlockedByClient"})
                return
            blocked = status in (307, 308)
            if self.functional_action and status in (301, 302, 303):
                locations = [h["value"] for h in event.get("responseHeaders", []) if h["name"].lower() == "location"]
                target = urljoin(event["request"]["url"], locations[0]) if len(locations) == 1 else ""
                blocked = (not target or method != "POST" and status != 303 or urlsplit(target).query
                           or _origin(target) != _origin(self.functional_action.group["url"]) or write_target(target))
            if method in {"POST", "PUT", "PATCH"} and blocked:
                self.blocked_redirect = True
                session.send("Fetch.failRequest", {**key, "errorReason": "BlockedByClient"})
            else:
                session.send("Fetch.continueRequest", key)

        session.on("Fetch.requestPaused", check_response)
        session.send("Fetch.enable", {"patterns": [
            {"resourceType": kind, "requestStage": "Response"} for kind in ("Document", "XHR", "Fetch")
        ]})
        self.guarded_targets.add(target)

    def _can_ask(self, source, target, purpose):
        """只询问已绑定登录表单的有效来源，不允许网页用私密值构造提示地址。"""
        return (self.receiver_cards and self.approved_receiver is None and source == self.identity_origin
                and self.login_binding and self._text(target) == target
                and can_request(self.receiver_scope, source, target, purpose))

    def _hold_receiver(self, frame, target, purpose, *, route=None, intent=None):
        """仅浏览器保留请求或尚未执行的动作。卡片只得到实际来源、用途、期限和一次性编号。"""
        fields = {"purpose": "receiver", "card_id": str(uuid4()), "target": target, "use": purpose,
                  "source": self.identity_origin, "deadline_at": (datetime.now(UTC) + timedelta(seconds=_RECEIVER_TIMEOUT_SECONDS)).isoformat()}
        self.pending_receiver = {"fields": fields, "frame": frame, "route": route, "intent": intent,
                                 "until": monotonic() + _RECEIVER_TIMEOUT_SECONDS, "url": frame.url}
        if self.activity and (watcher := self.activity.get("watcher")):
            with suppress(Error):
                watcher.evaluate("watch => watch.pause()")

    def _discard_receiver(self):
        """卡片失效或出现其他候选时取消原请求，不再尝试提交。"""
        held, self.pending_receiver = self.pending_receiver, None
        if held and held["route"]:
            with suppress(Error):
                held["route"].abort()

    def receiver_current(self, fields):
        """绑定原文档和卡片版本。换页、请求取消、页面重新指定表单接收方都不能沿用旧确认。"""
        held = self.pending_receiver
        if not held or fields != held["fields"] or monotonic() >= held["until"]:
            return False
        frame = held["frame"]
        try:
            if (not self._login_state(frame) or frame.page is not self._active() or frame.url != held["url"]
                    or not _visible_frame(frame) or self._human_verification(frame.page)):
                return False
            if held["route"]:
                req = held["route"].request
                return not held.get("failed") and req.frame is frame and _origin(req.url) == fields["target"]
            action, ref, value = held["intent"]
            control, _, _ = self._control(ref)
            info = control.evaluate(CONTROL_INFO, [self.login_binding[1], action == "press" and value == "Enter"])
            return (info["valid"] and info["same"] and info["native"] and info["postMethod"]
                    and not info["unsafeTarget"] and _origin(info["action"]) == fields["target"])
        except (Error, BrowserTaskError):
            return False

    def resume_receiver(self, fields, decision):
        """只消费原卡一次。原生表单首次执行原动作，脚本提交直接恢复截停的那一个请求。"""
        if decision == "review":
            self._discard_receiver()
            self.code_wait_started = None
            return self.observe()
        if decision not in {"once", "remember"} or not self.receiver_current(fields):
            self._discard_receiver()
            raise ControlDenied("本次确认已失效，未发送原请求。请检查当前页面。")
        if decision == "remember" and not permits(self.receiver_scope, fields["source"], fields["target"], fields["use"]):
            self._discard_receiver()
            raise ControlDenied("本机授权已撤销或不可读，原请求未发送。")
        held, self.pending_receiver = self.pending_receiver, None
        if held["intent"]:
            self.approved_receiver = fields
            try:
                return self.action(*held["intent"])
            finally:
                self.approved_receiver = None
        route = held["route"]
        self.login_posts = {route.request: "pending"}
        self.blocked_redirect = False
        issue = fields["use"] == "issue"
        try:
            # 唯一的放行点。请求可能已经送达，观察超时也不能复制报文、再次点击或自动发码。
            try:
                with held["frame"].page.expect_event("requestfinished", predicate=lambda r: r is route.request,
                                                      timeout=_OBSERVE_RENDER_SECONDS * 1000):
                    route.continue_()
            except PlaywrightTimeout:
                pass  # 继续交给真实响应、失败事件和原页面共同判定。
            if issue:
                self.issue_response = self._issue_result(False)
                self.code_wait_started = monotonic()
            observed = self.observe()
            report = self._login_report() if issue else self._remember_login_report()
            observed["code_transport" if issue else "login_transport"] = report
            observed["performed"] = held["performed"]
            return observed
        finally:
            self.login_posts = None

    def _auth_target(self, source, target, purpose):
        """只给当前身份所属登录来源和指定用途增加接收方，普通查询永远不借用。"""
        if not source or source != self.identity_origin:
            return False
        if grant := self.approved_receiver:
            # 这次确认只覆盖卡上那一笔，即使另一个地址曾被记住也不适用。
            return not grant.get("used") and target == grant["target"] and purpose == grant["use"]
        return permits(self.receiver_scope, source, target, purpose)

    def _read_route(self, route):
        """先核实请求与写入边界。仅已放行的同源静态文件可以复用本次任务取得的公开内容。"""
        request = route.request
        method = request.method
        if self.functional_action is not None and self.functional_action.intercept(route):
            return
        guarded = self.business_origin and not self.authentication_action and request.is_navigation_request()
        main = False
        if guarded:
            try:
                main = request.frame.parent_frame is None
            except Error:
                # 未挂载的弹窗也不能用普通业务动作打开陌生站点。
                main = True
            if main and _origin(request.url) != self.business_origin:
                self.business_navigation_error = "业务导航尝试打开另一个来源，已停止。请使用原部署的入口。"
                route.abort()
                return
        same_frame = False
        if method == "POST" and self.post_scope:
            with suppress(Error):
                same_frame = request.frame is self.post_frame and _origin(request.frame.url) == self.post_scope
        target = _origin(request.url)
        same_origin = self.post_scope == target
        candidate = same_frame and request.resource_type in _REQUEST_TYPES
        purpose = "issue" if self.issuing_code else "login"
        auth = self.login_posts is not None or self.code_autosubmit
        allowed_post = candidate and (same_origin or auth and self._auth_target(self.post_scope, target, purpose))
        write = request.resource_type in _REQUEST_TYPES and write_target(request.url)
        if self.login_posts is not None and candidate and len(self.login_posts) < 8:
            # 即使脚本临时改了目的地，也按实际请求判断，不信任按钮声明。
            self.login_posts[request] = "blocked_origin" if not allowed_post else "blocked_write" if write else "pending"
            if self.pending_receiver and len(self.login_posts) > 1:
                self._discard_receiver()
        if write:
            route.abort()
        elif (self.post_scope or self.login_binding) and method in {"GET", "POST"} and self._private_query(request.url):
            # 避免原生 GET 表单把本机私密字段写进 URL。
            if self.login_posts is not None and (candidate or request.is_navigation_request()):
                self.login_posts[request] = "blocked_private_url"
            route.abort()
        elif (candidate and not allowed_post and self.login_posts is not None and len(self.login_posts) == 1
              and request.resource_type in {"xhr", "fetch"} and self._can_ask(self.post_scope, target, purpose)):
            self._hold_receiver(request.frame, target, purpose, route=route)
        elif method in {"GET", "HEAD", "OPTIONS"} or allowed_post:
            if allowed_post and not same_origin and self.approved_receiver:
                self.approved_receiver["used"] = True
            if (main and method == "GET" and request.url == self.reentry_url
                    and not request.redirected_from and request.frame.page == self.observed_page):
                # 独立回读只允许已核实的地址。由当前窗口的响应拦截阻止重定向，复用页面自己的连接。
                route.continue_()
            elif main:
                self._business_document(route)
            elif not self.assets or not self.assets.serve(route):
                route.continue_()
        else:
            # 模糊控件只可改变当前视图。拦下它实际发出的提交，并把结果交还模型。
            if self.post_frame and not self.post_scope and request.resource_type in _REQUEST_TYPES:
                with suppress(Error):
                    self.blocked_submission |= request.frame is self.post_frame
            route.abort()

    def _private_query(self, url):
        """仅在请求发出前比对 URL 的参数，避免短账号误伤普通路径或端口。"""
        query = urlsplit(url).query
        return bool(query and any(secret in query for secret in self.secrets))

    def _login_response(self, response):
        """只记录本次登录窗口内放行的候选请求的 HTTP 状态，不读取报文或地址。"""
        if self.login_posts and self.login_posts.get(response.request) == "pending":
            self.login_posts[response.request] = response.status
        elif response.request is self.late_login_request:
            self.last_login_transport = {"state": "response", "http_status": response.status}

    def _login_failure(self, request):
        """浏览器连接失败时保留网络故障标记，不能覆盖 Atlas 自己的拦截原因。"""
        if self.pending_receiver and (route := self.pending_receiver["route"]) and route.request is request:
            self.pending_receiver["failed"] = True
        if self.login_posts and self.login_posts.get(request) == "pending":
            self.login_posts[request] = "failed"
        elif request is self.late_login_request:
            self.last_login_transport = {"state": "failed"}

    def _remember_login_report(self):
        """仅保留尚未返回的唯一登录请求用于事件匹配。放行范围仍随原操作关闭，不能用于再次发送。"""
        report = self._login_report()
        self.last_login_transport = report
        self.late_login_request = next(iter(self.login_posts)) if report["state"] == "pending" else None
        return report

    def _login_report(self):
        """给模型和运行步骤提供有限状态，HTTP 成功不代表身份验证成功。"""
        if self.blocked_redirect:
            return {"state": "blocked_redirect"}
        results = list(self.login_posts.values())
        if not results:
            return {"state": "not_observed"}
        if len(results) > 1:
            return {"state": "multiple", "blocked": any(str(value).startswith("blocked_") for value in results)}
        result = results[0]
        if isinstance(result, int):
            return {"state": "response", "http_status": result}
        return {"state": result}

    def _business_document(self, route):
        """逐跳核对响应。已核实的只读菜单可等待慢文档，跨站重定向仍在跟随前停止。"""
        try:
            menu = self.navigation_read and self.navigation_read.owns_document(route.request)
            response = route.fetch(max_redirects=0, max_retries=0, timeout=25000 if menu else 6500)
            try:
                location = response.headers.get("location")
                if response.status not in {301, 302, 303, 307, 308} or not location:
                    route.fulfill(response=response)
                    return
                target = urljoin(route.request.url, location)
                if _origin(target) != self.business_origin:
                    self.business_navigation_error = "业务导航重定向到了另一个来源，已在跟随前停止。"
                elif response.status in {307, 308} and route.request.method == "POST":
                    self.business_navigation_error = "查询要求在新地址重复 POST，本次未重发。请从站点入口重新核对。"
                else:
                    self.business_redirect = target
                route.fulfill(status=200, content_type="text/html", body="<!doctype html>")
            finally:
                response.dispose()
        except (Error, ValueError):
            self.business_navigation_error = "未取得原业务地址的响应，请重新观察或返回入口。"
            with suppress(Error):
                route.abort()

    def _request_path(self, url):
        """只保留短的 ASCII 路径结构，将动态段、查询条件和敏感值替换为参数标记。"""
        parts = []
        for part in unquote(urlsplit(url).path).split("/"):
            shaped = not part or re.fullmatch(r"[a-zA-Z][a-zA-Z_.-]{0,31}", part) or re.fullmatch(r"v[0-9]{1,2}", part)
            if shaped and part and self._text(part, semantic=True) != part:
                shaped = False
            parts.append(part if shaped else "{value}")
        path = "/".join(parts) or "/"
        return path if len(path) <= 200 else "/{path}"

    def _request_started(self, request):
        """只收集当前动作内同页、同源的文档和异步请求，保留并发是否有歧义。"""
        if (self.action_requests is None or len(self.action_requests) > 8
                or request.resource_type not in _REQUEST_TYPES or request.method not in {"GET", "POST", "HEAD"}):
            return
        with suppress(Error):
            if request.frame.parent_frame is not None or request.frame.page is not self.tabs.get(self.tab):
                return
            origin = _origin(request.url)
            if not origin or origin != _origin(request.frame.url):
                return
            declared = (request.method, origin, urlsplit(request.url).path or "/")
            self.action_requests[request] = request.is_navigation_request() and declared == self.action_document

    def _issue_result(self, pending):
        """区分发码请求与输入框出现。多条候选或结果未明时交给页面反馈核实。"""
        report = self._login_report()
        if pending or report["state"] in {"not_observed", "multiple", "pending"}:
            return "unconfirmed"
        return "response" if 200 <= report.get("http_status", 0) < 400 else "failed"

    def _action_network(self):
        """单个与控件声明一致且收到响应的主文档才记为已关联，异步候选和并发请求留待核实。"""
        requests = self.action_requests or {}
        if not requests:
            return {"request_state": "not_observed"}
        if len(requests) != 1:
            return {"request_state": "pending"}
        request, matched = next(iter(requests.items()))
        response = request.response() if matched else None
        if response is None:
            return {"request_state": "pending"}
        network = {"request_state": "verified", "requests": [
            {"method": request.method, "path_template": self._request_path(request.url), "status": response.status}]}
        if self.testing and not self.authentication_action:
            from .action_evidence import request_proof
            with suppress(Error):
                network["proof"] = request_proof(request, self)
        return network

    def _mask_entered_code(self, source, value):
        """交互信号仅取消空白入口的自动重读。验证码只在本机内存中用于回显遮盖。"""
        if value is None and self.navigation_read:
            self.navigation_read.interacted()
            return
        if isinstance(value, str) and 4 <= len(value) <= 32 and _origin(source["frame"].url):
            self.transient_codes.add(value)
            self.secrets.update(_secret_forms((value,)))

    def _observe_code_input(self):
        """检测首次交互时不传字段值。仅明确的验证码控件使用原有掩码机制。"""
        binding = "__atlas_mask_" + uuid4().hex
        self.context.expose_binding(binding, self._mask_entered_code)
        self.context.add_init_script("""(() => {
            const mask = window[BINDING], info = FIELD_INFO;
            let touched = false;
            for(const type of ['pointerdown','keydown','input','submit']) {
                document.addEventListener(type, event => {
                    if (!touched && event.isTrusted) { touched = true; void mask(null); }
                }, true);
            }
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
        """各窗口独立记录任务编号和测试期间的页面读取，未核实的弹窗不能切换业务窗口。"""
        if self.testing:
            from .functional_record import RecordReads
            self.record_reads[page] = RecordReads(page)
            page.on("close", lambda: self.record_reads.pop(page, None))
        key = max(self.tabs, default=0) + 1
        self.tabs[key] = page
        if not self.business_origin or _origin(page.url) == self.business_origin:
            self.tab = key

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

    def _allowed_tab(self, key):
        """按当前真实来源检查标签，原来可信的页面也可能已经跳转。"""
        page = self.tabs.get(key)
        return bool(page and not page.is_closed() and (
            not self.business_origin or _origin(page.url) == self.business_origin))

    def _active(self):
        """原页关闭或越界时按最近实际读过的顺序找回业务页，绝不在其他站点继续动作。"""
        if self._allowed_tab(self.tab):
            return self.tabs[self.tab]
        if self.business_origin:
            candidates = [*reversed(self.business_history), *reversed(self.tabs)]
            for key in candidates:
                if self._allowed_tab(key):
                    self.tab = key
                    self.tab_recovery = "restored"
                    self.protect_entry = True
                    self.tabs[key].bring_to_front()
                    return self.tabs[key]
            raise BrowserTaskError("没有可用的原站业务标签，已停止操作。请核对原窗口，不能据此判断登录失效。")
        opened = [key for key, page in self.tabs.items() if not page.is_closed()]
        if not opened:
            raise BrowserTaskError("这个任务的所有浏览器标签页都已关闭。")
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

    def start(self, url: str, storage_state: dict | None = None, secrets=(), login_method=None, explore=False,
              testing=False) -> dict:
        """在隔离上下文打开入口。普通登录、探索和测试共用相同的主文档读取及有限恢复。"""
        started = monotonic()
        if self.context is not None or not _origin(url):
            raise BrowserTaskError("请使用 HTTP 或 HTTPS 站点地址启动一个新任务。")
        channel = os.environ.get("WEBTEST_ATLAS_BROWSER_CHANNEL", "chrome")
        if channel not in {"chrome", "msedge", "chromium"}:
            raise BrowserTaskError("请检查本机 Chromium 浏览器通道配置。")
        if login_method and storage_state is not None:
            raise BrowserTaskError("本次已指定登录方式，请从新的站点登录页面开始。")
        self.login_method = login_method
        self.testing = testing
        self._mask_identity(storage_state, secrets)
        self.entry_url = url
        driver = self.resources.enter_context(sync_playwright())
        browser = driver.chromium.launch(channel=channel, headless=os.getenv("WEBTEST_ATLAS_HEADED", "1") == "0",
                                         timeout=25000)
        self.resources.callback(browser.close)
        # 任务开始时可能还不知道是否需要登录，必须在首个页面脚本前确保请求可核对。
        self.context = browser.new_context(storage_state=storage_state, accept_downloads=False, service_workers="block")
        self.assets = StaticAssets(self.context)
        self.context.route("**/*", self._read_route)
        if testing:
            # WebSocket 消息不能经由 HTTP 的逐次字段核验，测试会话不向该通道透传数据。
            self.context.route_web_socket("**/*", lambda socket: socket.close(code=1008, reason="HTTP actions only"))
        # 方式可能在账号卡内才选定；在站点脚本运行前安装回显脱敏，覆盖原页和随后导航。
        self._observe_code_input()
        self.context.set_default_timeout(4000)
        self.context.on("page", self._new_tab)
        self.context.on("request", self._navigation)
        self.context.on("request", self._request_started)
        self.context.on("response", self._login_response)
        self.context.on("requestfailed", self._login_failure)
        page = self.context.new_page()
        from .document_read import NavigationRead
        self.navigation_read = NavigationRead(self.context)
        return self._open_entry(page, url, started)

    def _open_entry(self, page, url, started):
        """首次打开和本机卡选定身份后共用有限的入口读取，不重新发起登录、验证码或业务提交。"""
        from .document_read import failure_reason, read_document
        self.navigation_read.page = None
        try:
            response, _, retry_reason = read_document(page, url, monotonic() + 25, wait_until="commit")
        except Error as exc:
            raise BrowserTaskError(f"打开入口时{failure_reason(exc)}，未开始业务操作。") from None
        self._watch_entry(page, response, scripts_only=bool(retry_reason))
        budget = min(_WAIT_RENDER_SECONDS, max(0, _START_WORKER_SECONDS - (monotonic() - started)))
        observed = self.observe(wait_seconds=budget)
        if retry_reason:
            observed["entry_retry"] = retry_reason
        return observed

    def _watch_entry(self, page, response, *, scripts_only):
        """连接补读或显式重开后仍需跟踪首屏脚本，不能再次补读主文档连接或重放登录。"""
        if response and not response.request.redirected_from and response.url == page.url:
            failed = response.status in {500, 502, 503, 504}
            if response.status == 200 or failed:
                # 登录入口只允许针对明确的脚本停滞或断连恢复，不能凭 HTTP 状态推断认证失败。
                ordinary = (failed and not scripts_only and self.testing and not self.login_method
                            and not auth_entry(urlsplit(page.url).path))
                self.navigation_read.begin(page, "", entry=True, bootstrap=not ordinary, scripts_only=scripts_only)

    def _render_signal(self, page):
        """区分主内容、登录后可操作的导航和空壳。导航可用不证明登录成功或主区已经加载。"""
        primary = page.main_frame.evaluate(_RENDER_SIGNAL)
        signal = primary["signal"]
        status = primary["status"]
        http_error = 400 <= status <= 599
        if http_error and not primary["scripted"] and page.evaluate("document.readyState!=='loading'"):
            return "http_error", status
        if signal not in {"interactive", "content"}:
            for frame in page.frames:
                if frame == page.main_frame:
                    continue
                try:
                    if not _visible_frame(frame):
                        continue
                    if primary["scoped"]:
                        # 侧栏广告等独立框架不能使主区提前结束等待。
                        host = frame.frame_element()
                        try:
                            if not host.evaluate("el => !!el.closest('main,[role=main],dialog,[role=dialog]')"):
                                continue
                        finally:
                            host.dispose()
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
        if signal not in {"interactive", "content"} and self._human_verification(page):
            signal = "interactive"
        if (signal == "main_pending" and self.login_landing is page and _origin(page.url) == self.identity_origin
                and status not in (401, 403) and not self.pending_receiver and not self.issuing_code):
            report = self._login_report() if self.login_posts is not None else self.last_login_transport
            if (report and 200 <= report.get("http_status", 0) < 400
                    and page.evaluate(_LANDING_NAVIGATION)):
                signal = "navigation"
        return signal, status if http_error else None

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

    def _render_limit(self, page, signal=None):
        """主框架脚本在途或页面仍显示加载提示时多等一段。新脚本和界面变化都不重新计时。"""
        if signal == "loading_indicator" or (self.navigation_read and self.navigation_read.pending_scripts(page)):
            return 2 * _RENDER_TIMEOUT_SECONDS
        return _RENDER_TIMEOUT_SECONDS

    def _wait_for_render(self, budget: float, restart: bool):
        """在同一加载段按实耗时间被动观察，窗口、表单输入和站点动作均由原任务持有。"""
        deadline = monotonic() + budget
        hops = 0
        while True:
            page = self._active()
            if reason := self.business_navigation_error:
                self.business_navigation_error = None
                raise BrowserTaskError(reason)
            if target := self.business_redirect:
                self.business_redirect = None
                hops += 1
                if hops > 6:
                    raise BrowserTaskError("业务页面连续跳转超过六次，请从原入口重新检查。")
                # 路由器返回空文档后由当前页面导航，避免 HTML 相对链接解析到旧路径。
                page.goto(target, wait_until="commit", timeout=6500)
                continue
            if page.url == "chrome-error://chromewebdata/" and self.navigation_read:
                # 这是浏览器提交的网络错误文档，原标签仍在。不把错误页的地址、正文或内部按钮交给模型。
                self.loading_since = None
                reason = self.navigation_read.errors.get(page.main_frame, "主文档连接失败")
                return page, {"state": "ready", "signal": "network_error", "failure": reason}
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
            if signal in {"interactive", "content", "navigation", "http_error"}:
                self.loading_since = None
                result = {"state": "ready", "signal": signal, "waited_seconds": int(elapsed)}
                if status is not None:
                    result["http_status"] = status
                    if signal != "http_error":
                        result["http_scope"] = "main_document"
                return page, result
            if restart and elapsed >= _RENDER_TIMEOUT_SECONDS:
                self.loading_since, elapsed = now, 0
            restart = False
            remaining = self._render_limit(page, signal) - elapsed
            if remaining <= 0 or now >= deadline:
                if status is not None and remaining <= 0 and signal == "blank":
                    # 脚本一直没产生可读页面，按主文档的实际错误结束，避免重新提交表单。
                    self.loading_since = None
                    return page, {"state": "ready", "signal": "http_error", "http_status": status,
                                  "waited_seconds": int(elapsed)}
                return page, {"state": "timed_out" if remaining <= 0 else "loading",
                              **({"http_status": status, "http_scope": "main_document"} if status is not None else {}),
                              "signal": signal, "waited_seconds": int(elapsed)}
            try:
                # 同一文档内由浏览器检查可见内容变化，变化后立即复核。跨框架和标签的变化由外层核对。
                wake = page.wait_for_function(
                    "previous => (" + _RENDER_SIGNAL + ")().signal !== previous",
                    arg=signal, timeout=min(_RENDER_POLL_SECONDS, deadline - now, remaining) * 1000,
                )
                wake.dispose()
            except PlaywrightTimeout:
                continue
            except Error as exc:
                if not page.is_closed() and "Execution context was destroyed" not in str(exc) and "Frame was detached" not in str(exc):
                    raise

    def observe(self, offset: int = 0, *, wait_seconds=None, restart: bool = False, wait_verification: bool = False) -> dict:
        """观察原动作。只读菜单切换被中断时复核原地址，只允许一次恢复，不能重做上个动作。"""
        if self.navigation_read and self.navigation_read.page and (reason := self.navigation_read.recover(self)):
            observation = self._snapshot(0, _OBSERVE_RENDER_SECONDS, False)
            observation["entry_reopen" if self.navigation_read.entry else "menu_retry"] = reason
            return observation
        if restart and self.code_wait_started is not None:
            self.code_wait_started = monotonic()
        if self.unfinished_action:
            action = self.unfinished_action
            if restart:
                action["since"] = monotonic()
            remaining = self._render_limit(self._active(), action.get("loading_signal")) - (monotonic() - action["since"])
            if not wait_action(action, min(wait_seconds or 0, max(0, remaining))):
                observation = self._snapshot(offset, 0, False)
                elapsed = monotonic() - action["since"]
                observation["action_pending"] = True
                action["loading_signal"] = observation["render"]["signal"]
                limit = self._render_limit(self._active(), action["loading_signal"])
                observation["render"].update(state="timed_out" if elapsed >= limit else "loading",
                                             signal="action_pending", waited_seconds=int(elapsed))
                return observation
            self.unfinished_action = None
        observation = self._snapshot(offset, wait_seconds, restart)
        if (self.navigation_read and self.navigation_read.page and self.navigation_read.entry
                and (observation["render"]["signal"] in {"network_error", "http_error"}
                     or observation["render"]["state"] == "timed_out")
                and (reason := self.navigation_read.recover(self))):
            # 网络失败或脚本停滞可能发生在本次等待内。交还用户前做最后一次受保护的恢复检查。
            observation = self._snapshot(0, _OBSERVE_RENDER_SECONDS, False)
            observation["entry_reopen"] = reason
        if self.navigation_read and observation["render"]["state"] != "loading":
            self.navigation_read.page = None
        if wait_verification and observation.get("human_verification") and observation["render"]["state"] == "loading":
            deadline = min(monotonic() + _WAIT_VERIFICATION_SECONDS, self.verification_since + _RENDER_TIMEOUT_SECONDS)
            while monotonic() < deadline and self._human_verification(self._active()):
                self._active().wait_for_timeout(max(0, min(_RENDER_POLL_SECONDS, deadline - monotonic())) * 1000)
            observation = self._snapshot(offset, 0, False)
        if self.late_login_request is not None and self.last_login_transport["state"] != "pending":
            observation["login_transport"] = self.last_login_transport
            self.late_login_request = None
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
            # 现成的输入框只能证明可以输入。要求本次回执、明确页面反馈或新出现的可填字段。
            if self.issue_response == "failed":
                self.code_wait_started = None
                observation["otp_input"] = {"state": "send_error", "reason": "发码请求未成功，请核对站点反馈。"}
                return observation
            ready = self.issue_response == "response" or not self.code_field_available_before or _CODE_SENT.search(feedback)
            if refs and ready and not _CODE_SENDING.search(feedback):
                observation["otp_input"] = {"state": "ready", "refs": refs, "waited_seconds": int(elapsed)}
                return observation
            if monotonic() >= deadline or elapsed >= _RENDER_TIMEOUT_SECONDS:
                observation["otp_input"] = {"state": "waiting", "waited_seconds": int(elapsed)}
                return observation
            self._active().wait_for_timeout(250)
            observation = self._snapshot(offset, 0, False)

    def _snapshot(self, offset: int, wait_seconds, restart: bool) -> dict:
        """返回当前快照和一次性引用。等待期间只给出脚本数量，网络错误页不读取网页内容。"""
        page, render = self._wait_for_render(_OBSERVE_RENDER_SECONDS if wait_seconds is None else wait_seconds, restart)
        # 路由与弹窗事件可能在取快照时到达。始终以当前实际读取的标签标识快照。
        tab = self.tab
        if not self._allowed_tab(tab) or self.tabs[tab] is not page:
            raise BrowserTaskError("标签已变化，请在原任务重新观察。")
        self._clear_refs()
        self.generation += 1
        self.observed_page = page
        if self.navigation_read and render["state"] in {"loading", "timed_out"}:
            scripts = self.navigation_read.pending_scripts(page)
            if scripts:
                render["pending_scripts"] = len(scripts)
                render["scripts_with_response"] = len(scripts & self.navigation_read.script_responses)
        if render["signal"] == "network_error":
            return {"tab": tab, "title": "", "origin": "", "snapshot": "", "render": render,
                    "tabs": [{"id": key, "origin": self._text(_origin(p.url)), "title": ""}
                             for key, p in tuple(self.tabs.items()) if self._allowed_tab(key) and _origin(p.url)]}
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
                # 跨文档后的原生引用可能带 frame 前缀。只公开当次序号，原引用留在本机映射。
                public_ref = f"s{self.generation}:e{len(self.refs) + 1}"
                role = node[1] if node else ""
                name = (node[2] or "") if node else ""
                self.refs[public_ref] = (match[1], role, name)
                # Playwright 默认在引用后附上输入值，公开文本只保留控件本身。
                end = line[match.end():]
                if not verification and role == "figure" and name:
                    image = bind_captioned_image(page.locator(f"aria-ref={match[1]}"), name)
                    if image is not None:
                        self.captioned_images[public_ref] = image
                if role in {"button", "link"} and _ISSUE_CODE.search(labels(name)):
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
                for key, p in tuple(self.tabs.items()) if self._allowed_tab(key)]
        observation = {"title": self._text(page.title())[:220], "origin": self._text(_origin(page.url)),
                       "tab": tab, "tabs": tabs, "snapshot": "\n".join(lines), "next_offset": next_offset,
                       "render": render, "offset": offset}
        if not self._allowed_tab(tab):
            raise BrowserTaskError("标签已变化，请在原任务重新观察。")
        if self.business_origin:
            if tab in self.business_history:
                self.business_history.remove(tab)
            self.business_history.append(tab)
        if self.tab_recovery:
            observation["tab_recovery"], self.tab_recovery = self.tab_recovery, None
        url = urlsplit(page.url)
        observation["navigation_key"] = hashlib.sha256((url.netloc + url.path + url.fragment.split("?", 1)[0]).encode()).hexdigest()
        # 记录当前 DOM 的事实，不能通过文本框名称猜测是否还在登录。
        for frame in page.frames:
            if _visible_frame(frame) and frame.locator(
                    'input:is([type=password],[autocomplete~=current-password],[autocomplete~=one-time-code]):visible').count():
                observation["private_fields_visible"] = True
                # 重新渲染会替换原控件。复核同一登录区域的账号、当前密码及提交结构。
                if frame.evaluate("""() => Array.from(document.querySelectorAll(
                    'input[type=password],input[autocomplete~=current-password]')).some(field => {
                        if (!field.checkVisibility() || field.autocomplete === 'new-password') return false;
                        const area = field.form || field.closest('[role=form],dialog') || document.body;
                        const visible = el => el.getClientRects().length && el.checkVisibility();
                        const inputs = Array.from(area.querySelectorAll('input')).filter(visible);
                        return inputs.filter(el => el.type === 'password').length === 1 &&
                            inputs.some(el => ['tel','text','email'].includes(el.type) || el.autocomplete === 'username') &&
                            Array.from(area.querySelectorAll('button,[role=button],input[type=submit]')).some(visible);
                    })"""):
                    observation["credential_form_visible"] = True
                    break
        if self.login_binding:
            owner, _ = self.login_binding
            if owner in page.frames and _visible_frame(owner) and (binding := self._login_state(owner)):
                if binding.evaluate("s => s.field.isConnected && !!s.field.getClientRects().length && s.field.checkVisibility()"):
                    observation["login_form_active"] = True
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
                # 验证期间输入框不可用。站点解除验证后重新检查字段，仅恢复收码，不宣称短信已送达。
                self.code_field_available_before = False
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
        if self.testing:
            private = set()
            if (observation["render"]["state"] == "ready"
                    and not any(observation.get(key) for key in ("private_fields_visible", "login_form_active",
                                                                 "human_verification", "credential_form_visible"))):
                observation["query_view"] = observe_query(page, self._text, self.query_values, private=private)
                # 短回填值在每次观察时定向遮盖。全局替换单个字母、数字会损坏引用和工具参数。
                self.secrets.update(value for value in private if len(value.strip()) >= 3)
            redact_observation(observation, private)
        return observation

    def _control(self, ref: str):
        """只接受最近一次公开快照中的控件引用，拒绝页面选择器及任意表达式。"""
        entry = self.refs.get(ref)
        page = self._active()
        if entry is None or page is not self.observed_page:
            raise BrowserTaskError(_STALE)
        native, role, name = entry
        return page.locator(f"aria-ref={native}"), role, name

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

    def _release_login(self):
        """换登录步骤或已核实受保护页面后，释放上一组字段及自动提交监听。"""
        if self.login_binding:
            _, state = self.login_binding
            with suppress(Error):
                state.evaluate("s => s.detach()")
            with suppress(Error):
                state.dispose()
            self.login_binding = None

    def _bind_login(self, fields, kind, retry=False):
        """绑定这次实际要填的字段，兼容分步登录，不允许靠重复填写重置提交次数。"""
        frame = fields[-1].owner_frame()
        if any(not el.evaluate("el => el.isConnected") for el in fields):
            raise BrowserTaskError(_STALE)
        if not frame or any(el.owner_frame() is not frame for el in fields):
            raise ControlDenied("登录字段不在同一文档中，请核对本次登录表单。")
        if self.submission_pending == kind and not retry:
            raise ControlDenied("上一笔登录仍待核实，请观察当前页面。只有站点明确拒绝后才可在本机更正。")
        old = self._login_state(frame)
        if old and not retry and old.evaluate("(s, kind) => s.attempted && s.kind === kind", kind):
            raise ControlDenied("本次身份已尝试提交登录。若站点拒绝，请在原运行依据错误提示更正。")
        state = fields[-1].evaluate_handle(BIND_LOGIN, [fields, kind])
        if not state.evaluate("s => !!s"):
            state.dispose()
            raise ControlDenied("登录字段不在同一登录区域，或页面含有新密码、多个密码框。未填写身份。")
        if old and kind == "code":
            # 原发码按钮常与脚本登录按钮并排。按真实节点排除它，不根据两者的文案猜测。
            state.evaluate("(s, previous) => { s.issuer = previous.issuer }", old)
        self._guard_redirects(frame)
        self._release_login()
        self.login_binding = frame, state
        self.last_login_transport = None
        self.late_login_request = None
        self.post_frame = frame

    def _login_state(self, frame):
        """页面导航后旧文档的句柄失效，不能把原表单的权限转移到新页面。"""
        if not self.login_binding or self.login_binding[0] is not frame:
            return None
        state = self.login_binding[1]
        try:
            state.evaluate("s => s.kind")
        except Error:
            self._release_login()
            return None
        return state

    def _authorize_control(self, control, action, role, name, value, ref):
        """先核实字段、表单和操作意图，再按本次动作分配请求权限。"""
        element = control.element_handle(timeout=1500)
        if not element:
            raise BrowserTaskError(_STALE)
        try:
            frame = element.owner_frame()
            if not frame or not _visible_frame(frame):
                raise BrowserTaskError(_STALE)
            state = self._login_state(frame)
            info = element.evaluate(CONTROL_INFO, [state, action == "press" and value == "Enter"])
        finally:
            element.dispose()

        activate = action in {"click", "send_code", "resend_code", "submit_login"} or action == "press" and value in {"Enter", "Space"}
        explicit = action == "submit_login"
        origin = _origin(info["origin"])
        text = labels(name + "\n" + info["label"])
        # 新命名的发码按钮需要本机选定验证码方式、原账号及同区域的真实验证码输入框。
        if action == "send_code" and not (self.login_method == "verification_code" and info.get("codeStep")
                                           and (info["candidate"] or info.get("issuer"))):
            raise ControlDenied("尚不能核实该控件属于本次验证码登录，请检查所选方式、账号和验证码框。")
        issue = activate and (action == "send_code" or bool(_ISSUE_CODE.search(text))
                              or ref in self.resend_refs or info.get("issuer"))
        if action == "resend_code" and not issue:
            raise ControlDenied("请先观察本次已发验证码的站点和重发控件。")
        if activate and info["privateForm"] and info["native"] and not (issue or info["same"]):
            raise ControlDenied("该登录表单尚未绑定本次填写的身份，请先核对当前字段。")
        # 只有真实关联到本登录区域的协议选项才可借可见标签激活。其余控件维持原限制。
        via_label = action == "click" and info["same"] and info["checkbox"] and info["labelOnly"]
        if action == "set_slider" and (info["disabled"] or not info["visible"]):
            raise ControlDenied(SLIDER_UNAVAILABLE)
        text = check_write(info, name, via_label=via_label, test_entry=self.testing and action == "click" and not issue)
        pending_target = None
        if activate and info["native"] and info["action"] and _origin(info["action"]) != origin:
            # 只允许原生 POST，未登记的提交先完成下方表单归属和用途核实，再显示卡片。
            target = _origin(info["action"])
            purpose = "issue" if issue else "login"
            if not (info["same"] and info["postMethod"] and not info["unsafeTarget"] and not self._private_query(info["action"])):
                raise ControlDenied("无法确认原生表单的安全提交方式，未发送。")
            if not self._auth_target(origin, target, purpose):
                if not self._can_ask(origin, target, purpose):
                    raise ControlDenied("表单目标未获本次跨来源认证授权，请在本机核对部署、接收方和用途。")
                pending_target = target
        if info["href"]:
            if explicit or issue:
                raise ControlDenied("链接不能作为本次身份提交控件。")
            if _origin(info["href"]) != origin:
                if not auth_entry(text) or not _origin(info["href"]) or self.business_origin:
                    raise ControlDenied("探索未打开跨站页面，请从登记部署的导航继续。")
                self.authentication_action = True
            return
        if issue:
            if explicit or not self.identity_filled or not self.login_method:
                raise ControlDenied("请先确认登录方式与账号，并通过本机卡填写该身份。")
            if not info["valid"] or origin != self.identity_origin:
                raise ControlDenied("发码控件与本次填写的身份不在同一登录区域。")
            if self.code_requested and action != "resend_code":
                raise ControlDenied("本次已操作发码，请等待本人验证；明确要求重新发送时使用 resend_code。")
            if pending_target:
                return self._hold_receiver(frame, pending_target, "issue", intent=(action, ref, value))
            control.evaluate("(el, s) => { s.issuer = el }", state)
            self.code_field_available_before = bool(self.code_fields())
            self.issue_response = None
            self.issuing_code = True
            self.login_posts = {}
            self.code_requested = True
            self.code_wait_started = monotonic()
        elif explicit or (activate and info["same"] and (info["candidate"] or info["native"])):
            if self.login_method == "verification_code" and info.get("codeStep"):
                raise ControlDenied("本次验证码尚未填写。请先核对发码状态并用本机卡完成验证。")
            if unsafe_login_label(text):
                raise ControlDenied("该按钮包含其他账号操作，不能作为登录提交。")
            check_submit(info, explicit)
            if not origin or origin != self.identity_origin:
                raise ControlDenied("登录来源已改变，请按当前页面重新核对身份。")
            if pending_target:
                return self._hold_receiver(frame, pending_target, "login", intent=(action, ref, value))
            state.evaluate("s => { s.attempted = true }")
            # 文档跳转会释放元素句柄，提交事实仍须保留到页面核实或明确更正。
            self.submission_pending = state.evaluate("s => s.kind")
            self.login_landing = frame.page
            self.login_posts = {}
        elif activate and info["same"] and info["checkbox"]:
            if control.evaluate(AGREEMENT_STATE) != "pending":
                raise ControlDenied("未确认该选项仅用于必需的登录协议，请保留当前选择。")
            if via_label:
                label = control.evaluate_handle(AGREEMENT_LABEL).as_element()
                if not label:
                    raise BrowserTaskError(_STALE)
                return label
            return
        else:
            if read_access(info, text, action, role, value):
                self.post_scope = origin
            self.post_frame = frame
            return
        self.authentication_action = True
        self.post_scope, self.post_frame = origin, frame

    def action(self, action: str, ref: str | None = None, value: str | None = None, tab: int | None = None) -> dict:
        """跟踪一次页面动作引起的请求候选并在完成后返回脱敏关联状态。"""
        if self.pending_receiver:
            return {"receiver_request": self.pending_receiver["fields"]}
        if self.unfinished_action and action != "observe":
            return self.observe()
        if self.navigation_read and action != "observe":
            self.navigation_read.page = None
        track = action in {"click", "submit_login", "press", "select", "set_slider"}
        self.action_requests = {} if track else None
        self.blocked_redirect = False
        self.blocked_submission = False
        try:
            observed = self._perform_action(action, ref, value, tab)
            if self.pending_receiver:
                return {"receiver_request": self.pending_receiver["fields"]}
            if self.issuing_code:
                observed["code_transport"] = self._login_report()
            elif self.login_posts is not None:
                observed["login_transport"] = self._remember_login_report()
            elif self.last_login_transport and observed.get("login_form_active"):
                observed["last_login_transport"] = self.last_login_transport
            if self.login_posts and len(self.login_posts) == 1:
                request, status = next(iter(self.login_posts.items()))
                target = _origin(request.url)
                if status == "blocked_origin" and target and self._text(target) == target:
                    observed["blocked_receiver"] = target
            if (self.login_posts is None and track and observed.get("performed")
                    and (network := self._action_network())["request_state"] != "not_observed"):
                observed["action_network"] = network
            if observed.get("performed"):
                self.denied_controls.clear()
            return observed
        except ControlDenied as exc:
            # 快照编号会随 observe 改变，底层元素引用在同一页面内稳定。
            key = (self.tab, self.refs.get(ref, (action,))[0], str(exc))
            if key in self.denied_controls:
                raise ControlDenied(f"{exc} 同一操作已被拦截，请停止重试，保留原运行。", repeated=True) from None
            self.denied_controls.add(key)
            raise
        finally:
            self.activity = None
            self.issuing_code = False
            self.login_posts = None
            self.action_requests = None
            self.action_document = None
            self.post_scope = self.post_frame = None
            self.authentication_action = False

    def _declared_document(self, control, implicit_submit):
        """从原生属性和按钮覆盖读取导航目标，避免同名表单项干扰主文档核对。"""
        target = control.evaluate("""(el, implicit) => {""" + FORM_NATIVE + """
            const link = el.closest('a[href]');
            if (link) return ['GET', link.href];
            const submitter = el.closest('button[type=submit],button:not([type]),input[type=submit],input[type=image]');
            const field = implicit && el.matches('input:not([type=checkbox]):not([type=radio]):not([type=button])');
            const form = submitter?.form || (field && el.form);
            if (!form) return null;
            const button = submitter || form.querySelector('button[type=submit],button:not([type]),input[type=submit],input[type=image]');
            const {method,action} = formSubmission(form, button);
            return [method.toUpperCase(), action];
        }""", implicit_submit)
        if target:
            method, url = target
            origin = _origin(url)
            if origin:
                return method, origin, urlsplit(url).path or "/"
        return None

    def _perform_action(self, action, ref, value, tab):
        """执行选定动作。菜单在点击后可能立即卸载，先取原节点的可见文案，成功后才记入重进路径。"""
        if action == "observe":
            if value is not None and not str(value).isdigit():
                raise BrowserTaskError("请使用上一份观察给出的下一段位置。")
            return self.observe(int(value or 0))
        page = self._active()
        source_url = page.url
        role, name = "", ""
        caption = ""
        if self.tab_recovery or action == "reopen_entry" and self.protect_entry:
            # 失去原标签时只交还现场。旧页面上的指令不能在找回的标签上代为执行。
            self.tab_recovery = self.tab_recovery or "preserved"
            return self.observe()
        activity = None
        query_before = None
        if action == "wait_for_user":
            return self._observe_user_step(ref, value)
        # 验证可能在上个快照之后才出现；先重新核对，再决定能否点击、按键或填表。
        if self._human_verification(page):
            return self.observe()
        if action == "set_slider":
            control, role, name = self._control(ref)
            if role != "slider":
                raise BrowserTaskError("请使用本次观察中业务数值滑块的控件引用。")
            self._authorize_control(control, action, role, name, value, ref)
            if self.testing:
                query_before = observe_query(page, self._text, self.query_values, control)
            measured = set_slider(control, value)
            self.query_values.add(str(value))
        elif action == "hover":
            # 仅移动指针，悬停触发的脚本不能借用点击、查询或登录的提交权限。
            control, role, name = self._control(ref)
            self._authorize_control(control, action, role, name, value, ref)
            element = control.element_handle(timeout=1500)
            if not element:
                raise BrowserTaskError(_STALE)
            try:
                self.post_frame = element.owner_frame()
                with watch_action(control, self.post_frame, _OBSERVE_RENDER_SECONDS,
                                  navigation="menu" if self.testing else "") as activity:
                    element.hover(timeout=6500)
            finally:
                element.dispose()
        elif action in {"click", "submit_login", "fill", "press", "select", "send_code", "resend_code"}:
            control, role, name = self._control(ref)
            if (self.testing and action == "click" and role in {"menuitem", "tab"}
                    and not self.login_binding and not auth_entry(name)):
                self.navigation_read.settle_previous(page)
                if page != self._active() or source_url != page.url or self._human_verification(page):
                    return self.observe()
            label = self._authorize_control(control, action, role, name, value, ref)
            if self.pending_receiver:
                return {}
            # 允许在落地页悬停展开菜单。选择目标后恢复主区判定，旧菜单不能代表新模块可用。
            if self.login_posts is None:
                self.login_landing = None
            if (self.testing and self.login_posts is None
                    and (action in ("click", "select") or action == "press" and value in {"Enter", "Space"})):
                query_before = observe_query(page, self._text, self.query_values, control)
            if action == "click" and ref in self.captioned_images:
                control = current_captioned_image(control, name, self.captioned_images[ref])
            if self.testing and action == "click" and role == "menuitem" and self.login_posts is None:
                from .functional_state import menu_caption
                caption = menu_caption(control, name)
            if action in {"click", "submit_login"} or action == "press" and value in {"Enter", "Space"}:
                self.action_document = self._declared_document(control, action == "press" and value == "Enter")
            if action in {"click", "submit_login", "send_code", "resend_code"}:
                if role == "link" or ref in self.captioned_images:
                    href = control.evaluate("el => el.closest('a[href]')?.href || ''")
                    self.clicked_link = href if _origin(href) else None
                if label is not None:
                    try:
                        label.click(timeout=6500)
                        if not control.evaluate("el => el.checked"):
                            raise BrowserTaskError("未确认协议已勾选，请核对当前页面。")
                    finally:
                        label.dispose()
                else:
                    navigation = ""
                    if self.testing and action == "click" and self.login_posts is None and not self.post_scope:
                        if role in {"menuitem", "tab"} or role == "button" and control.evaluate(
                                """el=>!el.closest('form,[role=form]') && el.matches('[aria-haspopup=dialog]')"""):
                            navigation = "editor"
                            if (role in {"menuitem", "tab"} and self.post_frame == page.main_frame
                                    and self._text(name) == name and name and not self.submission_pending):
                                self.navigation_read.begin(page, name)
                        elif role == "button" and control.evaluate("""el=>!el.closest('form,[role=form]') &&
                                el.matches('[aria-haspopup=menu],[aria-haspopup=true],[aria-expanded]')"""):
                            navigation = "menu"
                    with watch_action(control, self.post_frame, _OBSERVE_RENDER_SECONDS,
                                      navigation=navigation) as activity:
                        self.activity = activity
                        # 点击完成不代表随后的整页导航已结束，给浏览器留出完整的文档预算。
                        menu = self.navigation_read and self.navigation_read.page == page
                        control.click(timeout=27500 if menu else 6500)
            elif action == "fill":
                info = control.evaluate(_FIELD_INFO)
                if info["challenge"]:
                    raise BrowserTaskError("短信或邮箱验证码请用 request_code 打开本机卡。站点要求的其他人工验证请在原窗口完成。")
                if value is None or info["privateInput"]:
                    raise BrowserTaskError(_PRIVATE)
                if value:
                    self.query_values.add(value)
                with watch_action(control, self.post_frame, _OBSERVE_RENDER_SECONDS) as activity:
                    control.fill(value)
            elif action == "select":
                if not isinstance(value, str):
                    raise BrowserTaskError("请提供页面上要选择的选项文字。")
                with watch_action(control, self.post_frame, _OBSERVE_RENDER_SECONDS) as activity:
                    control.select_option(label=value)
            else:
                if value not in {"Enter", "Tab", "Escape", "Space", "ArrowDown", "ArrowUp",
                                 "ArrowLeft", "ArrowRight", "Home", "End", "PageDown", "PageUp"}:
                    raise BrowserTaskError("请使用页面导航或确认按键。")
                with watch_action(control, self.post_frame, _OBSERVE_RENDER_SECONDS) as activity:
                    self.activity = activity
                    control.press(value)
        elif action == "select_tab":
            target = self.tabs.get(tab)
            if self._allowed_tab(tab):
                try:
                    target.bring_to_front()
                except Error:
                    if not target.is_closed():
                        raise
            # 即使第一遍检查通过，切到前台期间目标也可能跳转或关闭。
            if not self._allowed_tab(tab):
                self.tab_recovery = "rejected"
                self.protect_entry = True
                self._active().bring_to_front()
                return self.observe()
            self.tab = tab
        elif action == "back":
            page.go_back(wait_until="commit", timeout=15000)
        elif action == "reopen_entry":
            if self.submission_pending:
                raise ControlDenied("已提交登录，尚未核对受保护页面。请在原窗口观察，不要重开入口或重复提交。")
            if self.login_binding and self.denied_controls:
                raise ControlDenied("已保留填写现场，请在原运行查看当前表单，不要重开入口。", repeated=True)
            # 登录完成后可重开本次任务的原入口，找回未进入历史的详情。
            response = page.goto(self.entry_url, wait_until="commit", timeout=25000)
            if not self.business_origin and not self.login_binding:
                self._watch_entry(page, response, scripts_only=True)
        elif action == "scroll":
            if ref:
                control, role, name = self._control(ref)
                control.scroll_into_view_if_needed()
            else:
                page.mouse.wheel(0, -700 if value == "up" else 700)
        else:
            raise BrowserTaskError("当前浏览器操作不受支持。")
        # 悬停、填值等只改变界面。附带的脚本请求仍被拦截，但不能据此丢掉已展开的菜单或实测值。
        if self.blocked_submission and (action == "click" or action == "press" and value in {"Enter", "Space"}):
            raise ControlDenied("尚不能核实该控件发起的是只读查询，未发送请求。请观察原页面。")
        if self.pending_receiver:
            self.pending_receiver["performed"] = {"action": action, "role": role, "name": self._text(name, semantic=True)[:240]}
            return {}
        try:
            if self.issuing_code:
                self.issue_response = self._issue_result(activity["pending"])
            # 等候页面渲染时不再允许新的提交。
            self.post_scope = self.post_frame = None
            if activity and activity["pending"]:
                activity["since"] = monotonic()
                self.unfinished_action = activity
            observed = self.observe()
        except Error:
            raise BrowserTaskError("已操作所选控件，暂时无法读取变化后的页面，请先重新观察当前任务。") from None
        if observed.get("tab_recovery"):
            return observed
        if self.testing and action in {"hover", "click"}:
            from .functional_state import remember_entry
            remember_entry(self, source_url, page.url, action, role, name, caption)
        if action in {"click", "press", "select_tab", "back"}:
            self.protect_entry = False
        observed["performed"] = {"action": action, "role": role, "name": self._text(name, semantic=True)[:240]}
        if query_before is not None:
            observed["_query_before"] = query_before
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
                     username_ref=None, password_ref=None, login_method=None, retry=False, receiver_scope=None, receiver_cards=False) -> dict:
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
        if expected_origin != self.pending_origin:
            raise BrowserTaskError(_STALE)
        self._bind_login([self.pending[ref] for ref, _, _ in fields], fields[-1][1], retry)
        self.receiver_scope = receiver_scope
        self.receiver_cards = receiver_cards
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
        self._bind_login(elements, "code", retry=True)
        for index, element in enumerate(elements):
            owner = element.owner_frame()
            info = element.evaluate(_FIELD_INFO, self.code_requested)
            if (not owner or owner.page is not self._active() or _private_origin(owner.url) != expected_origin
                    or not info["codeField"] or not info["editable"] or not element.is_visible()):
                raise BrowserTaskError(_STALE)
            # 最后一格可能触发自动提交，不能把发码权限延长到此处。
            self.code_autosubmit = index == len(elements) - 1
            try:
                if self.receiver_cards and self.code_autosubmit:
                    self.login_posts = {}
                    with watch_action(element, owner, _OBSERVE_RENDER_SECONDS) as self.activity:
                        element.fill(code if len(elements) == 1 else code[index], timeout=3000)
                    if self.pending_receiver:
                        self.pending_receiver["performed"] = {"action": "submit_login", "name": "验证码自动提交"}
                else:
                    element.fill(code if len(elements) == 1 else code[index], timeout=3000)
            finally:
                self.code_autosubmit = False
                self.login_posts = self.activity = None
        self.completed_code_card = card_id

    def export_state(self):
        """导出可复用的会话，排除站点在表单或本地存储回显过的一次性验证码。"""
        self.submission_pending = None
        self.late_login_request = None
        self._release_login()
        self.business_origin = _origin(self._active().url)
        self.business_history = [self.tab]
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
        return self._open_entry(page, target, monotonic())

    def dispatch(self, operation: str, arguments: dict):
        """分派本机指令。业务表单执行只对持有原任务能力的测试后端开放。"""
        try:
            if operation == "start":
                return self.start(**arguments)
            if operation == "receiver_current":
                return self.receiver_current(**arguments)
            if operation == "resume_receiver":
                return self.resume_receiver(**arguments)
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
                self.post_scope = arguments.get("expected_origin")
                try:
                    return self.fill_private(**arguments)
                finally:
                    self.post_scope = self.post_frame = None
            if operation == "code_fields":
                return self.code_fields()
            if operation == "inspect_code":
                return self.inspect_code(**arguments)
            if operation == "fill_code":
                self.post_scope = arguments.get("expected_origin")
                try:
                    return self.fill_code(**arguments)
                finally:
                    self.post_scope = self.post_frame = None
            if operation == "state" and self.context:
                return self.export_state()
            if operation == "restore" and self.context:
                return self.restore(**arguments)
            if operation == "method" and self.context:
                return self._text(arguments["method"], semantic=True)
            if operation == "safe_plan" and self.context and self.testing:
                text = json.dumps(arguments["plan"], ensure_ascii=False)
                return self._text(text) == text
            if operation in ("functional_snapshot", "functional_case") and self.context and self.testing:
                if operation == "functional_case" and not arguments.get("lease"):
                    raise ControlDenied("没有已领取的测试用例，未尝试输入。")
                from .functional_browser import execute, snapshot
                return (snapshot if operation == "functional_snapshot" else execute)(self, **arguments)
            if operation == "field_photo" and self.context and self.testing:
                from .functional_actions import field_photo
                return field_photo(self, **arguments)
            if operation == "evidence_image" and self.context and self.testing:
                page = self._active()
                if page != self.observed_page or self.tab_recovery or self.unfinished_action:
                    return None
                return evidence_image(page, self._text, arguments["allowed"])
            if operation == "close":
                self._discard_receiver()
                return True
        except (Error, OSError, TypeError, ValueError, OverflowError):
            if operation in {"private", "inspect", "action", "code_fields", "inspect_code", "fill_code"}:
                raise BrowserTaskError(_STALE) from None
            raise BrowserTaskError("浏览器未能打开或读取此站点，请检查站点与本机 Chromium 后重试。") from None
        raise BrowserTaskError("此任务没有可继续操作的浏览器。")


def start_browser(url: str, *, storage_state: dict | None = None, secrets=(), login_method=None, explore=False,
                  testing=False, lifetime=None) -> tuple[dict, dict]:
    """通过已验证的本机连接传递本次浏览器启动参数，运行归属与期限不放进页面观察。"""
    handle = launch_worker()
    try:
        observed = call_worker(handle, "start", url=url, storage_state=storage_state, secrets=secrets,
                               login_method=login_method, explore=explore, testing=testing,
                               **({"lifetime": lifetime} if lifetime else {}))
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
                 expected_origin: str, login_method=None, retry=False, receiver_scope=None, receiver_cards=False) -> dict:
    """通过私有本机连接填入用户确认的字段，返回与普通操作相同的脱敏观察。"""
    return call_worker(handle, "private", username_ref=username_ref, password_ref=password_ref,
                       username=username, password=password, expected_origin=expected_origin, login_method=login_method, retry=retry,
                       receiver_scope=receiver_scope, receiver_cards=receiver_cards)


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


def _serve_worker(session):
    """把一次启动的私有运行归属留在工作进程。只在没有浏览器调用执行时检查是否需要退出。"""
    from .browser_tasks import worker_finished
    lifetime = None

    def dispatch(operation, arguments):
        """从首个启动指令提取宿主和预算，防止后续指令替换归属。"""
        nonlocal lifetime
        if operation == "start":
            if lifetime is not None:
                raise BrowserTaskError("当前浏览器已绑定运行，不能再次启动。")
            lifetime = arguments.pop("lifetime", None)
        result = session.dispatch(operation, arguments)
        if operation == "start" and lifetime and lifetime.get("require_binding"):
            # 开页期间 DSH 还没有运行号。仅从首个结果可交付时开始计算本机守卫的接管时间。
            lifetime["bind_by"] = monotonic() + 10
        return result

    def tick():
        """测试和探索到期或失去宿主时结案，普通浏览器沿用原空闲期限。"""
        return lifetime is not None and worker_finished(lifetime)

    serve(dispatch, tick=tick, pump=session.pump)


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    with ExitStack() as stack:
        _serve_worker(_Session(stack))
