"""测试入口、菜单切换和独立重进的只读导航。仅在可核实的原路径补读，不重放交互或写操作。"""

import re
from time import monotonic
from urllib.parse import unquote, urlsplit

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout

from .agent_transport import BrowserTaskError, ControlDenied
from .auth_receivers import origin
from .browser_controls import auth_entry, write_target
from .functional_dom import identity, restricted


_SCRIPT_STALL_SECONDS = 40
_SCRIPT_BODY_SECONDS = 55
_TRANSIENT = {
    "ERR_CONNECTION_TIMED_OUT": "连接超时",
    "ERR_TIMED_OUT": "网络超时",
    "ERR_CONNECTION_RESET": "连接被重置",
    "ERR_CONNECTION_CLOSED": "连接提前关闭",
    "ERR_EMPTY_RESPONSE": "未收到响应",
    "ERR_NETWORK_CHANGED": "网络连接已切换",
}
_ERRORS = {**_TRANSIENT, "ERR_CONNECTION_REFUSED": "目标拒绝连接", "ERR_NAME_NOT_RESOLVED": "站点域名无法解析",
           "ERR_BLOCKED_BY_CLIENT": "浏览器阻止了本次导航", "ERR_ABORTED": "浏览器中止了本次导航"}


class _ReadRetryFailed(Error):
    """连接补读仍失败。仅保留两次已脱敏的固定原因，供测试入口和重进报告使用。"""


def direct_path(url):
    """仅无参数、无锚点、不含凭据或高影响操作的普通页面可直接重读。"""
    target = urlsplit(url)
    return bool(target.scheme in {"http", "https"} and target.hostname and not (
        target.query or target.fragment or target.username or target.password
        or write_target(url) or restricted(unquote(target.path))))


def failure_reason(exc):
    """只翻译已知的 Chromium 错误码，不输出可能含账号、路径参数和浏览器环境的原始异常。"""
    if isinstance(exc, _ReadRetryFailed):
        return str(exc)
    if isinstance(exc, PlaywrightTimeout):
        return "等待主文档加载超时"
    match = re.search(r"net::(ERR_[A-Z0-9_]+)", str(exc))
    if match and match[1] in _ERRORS:
        return f"{_ERRORS[match[1]]}（{match[1]}）"
    return "主文档无法读取"


def read_document(page, url, deadline, *, wait_until, retry=True):
    """仅在首个直接 GET 已断开且无响应时补读一次。超时仍在途必须先核实中止，不能并发重发。"""
    requests = []
    answered = set()

    def response_seen(response):
        """响应头一旦到达，即使脚本仍在加载也不再适用连接重试。"""
        if response.request in requests:
            answered.add(response.request)

    def track(req):
        """任何其他导航、表单或业务写请求都会使本次连接失去自动补读资格。"""
        if req.is_navigation_request() or req.method not in {"GET", "HEAD", "OPTIONS"}:
            requests.append(req)

    def navigate():
        """沿用原浏览器上下文和网络守卫，禁止把过期预算变成不限时等待。"""
        return page.goto(url, wait_until=wait_until, timeout=max(1, int((deadline - monotonic()) * 1000)))

    page.on("request", track)
    page.on("response", response_seen)
    try:
        return navigate(), deadline, ""
    except Error as exc:
        if not retry or len(requests) != 1 or not direct_path(url) or page.is_closed():
            raise
        req, = requests
        code = (req.failure or "").removeprefix("net::")
        expected = url if urlsplit(url).path else url + "/"
        if (req.method != "GET" or req.url != expected or req.redirected_from or not req.is_navigation_request()
                or req.frame != page.main_frame or req in answered):
            raise
        if isinstance(exc, PlaywrightTimeout) and page.url == "about:blank" and code in {"", "ERR_ABORTED"}:
            # 新建或独立重进的空标签尚未提交任何文档。导航超时并不等于底层连接已经停止。
            try:
                page.goto("about:blank", wait_until="commit", timeout=2000)
            except Error:
                raise exc from None
            if (page.url != "about:blank" or req.failure != "net::ERR_ABORTED" or req in answered):
                raise
        elif code in _TRANSIENT:
            # requestfailed 早于 Chromium 错误页提交，不能与随后的错误页竞争导航。
            try:
                page.wait_for_url("chrome-error://chromewebdata/", wait_until="commit", timeout=2000)
            except Error:
                raise exc from None
            if page.url != "chrome-error://chromewebdata/":
                raise
        else:
            raise
        if len(requests) != 1 or req.response() is not None:
            raise
        reason = failure_reason(exc)
    finally:
        page.remove_listener("request", track)
        page.remove_listener("response", response_seen)
    # 第二次仍失败就报告失败，不再尝试其他地址或恢复任何输入。
    deadline = monotonic() + 25
    try:
        return navigate(), deadline, reason
    except Error as exc:
        raise _ReadRetryFailed(f"首次{reason}，只读重试一次后{failure_reason(exc)}") from None


def reopen_document(worker, page, start, deadline, *, retry=True, entry=False, record=False):
    """原路径重新 GET。首次入口及直达记录在调用方分段等待，菜单和路径回退须先看完整结构。"""
    worker._guard_redirects(page.main_frame)
    page.goto("about:blank", wait_until="commit", timeout=3000)
    if direct_path(start):
        worker.reentry_url = start
    try:
        response, deadline, retry_reason = read_document(
            page, start, deadline, wait_until="commit" if entry or record else "domcontentloaded", retry=retry)
    finally:
        worker.reentry_url = None
    if not response:
        raise ControlDenied("重进时没有取得主文档响应。")
    if response.status in {401, 403}:
        raise ControlDenied(f"重进时登录过期或无访问权限。（重进主文档 HTTP {response.status}）")
    if record and response.status in {404, 405}:
        page.wait_for_load_state("domcontentloaded", timeout=max(1, int((deadline - monotonic()) * 1000)))
    if worker.business_redirect or worker.business_navigation_error or page.url != start:
        raise ControlDenied("重进时原地址发生跳转或来源已变化。")
    return response.status, deadline, retry_reason


class NavigationRead:
    """观察异常测试入口或一次只读菜单切换。只重读浏览器实际尝试或到达的文档，不重放点击。"""

    def __init__(self, context):
        """记录仍在途的脚本及数据读取，包含点击前工作台尚未结束的请求。"""
        self.page = None
        self.pending = {}
        self.entry_used = False
        self.entry_recovered = False
        self.errors = {}
        self.script_deadlines = {}
        self.script_responses = set()
        context.on("request", self._start)
        context.on("requestfinished", self._finish)
        context.on("requestfailed", self._failed)
        context.on("response", self._response)

    def _finish(self, request):
        """退出请求跟踪，不保留网址或响应体。"""
        self.script_deadlines.pop(request, None)
        self.script_responses.discard(request)
        return self.pending.pop(request, None)

    def _stalled_scripts(self, page):
        """仅初始空文档可重进。同源脚本未收头和正文未完成分开限时，异源资源或在途接口必须等候。"""
        current = {req for req, frame in self.pending.items() if frame == page.main_frame}
        if not current or not self.entry or self.entry_used:
            return set()
        now = monotonic()
        if any(req not in self.script_deadlines or self.script_deadlines[req] > now
               or req.redirected_from or origin(req.url) != origin(self.source) for req in current):
            return set()
        return current

    def pending_scripts(self, page):
        """只统计主框架实际发出的未完成脚本。计时和报告共用这一次筛选，排除子框架与轮询。"""
        return {req for req, frame in self.pending.items()
                if req.resource_type == "script" and frame == page.main_frame}

    def awaiting_panel(self, page, saved):
        """只有主框架仍在取渲染资源或原记录，才给当前文档剩余的等待预算。轮询和图片不续时。"""
        record_url = saved.get("record", {}).get("url")
        return any(frame == page.main_frame and (req.resource_type in {"script", "stylesheet"}
                   or req.url == record_url) for req, frame in self.pending.items())

    def settle_previous(self, page):
        """只等点击前已开始的数据读取，让当前页面完成缓存回填。后续轮询不续期，最多三秒。"""
        existing = {req for req, frame in self.pending.items()
                    if frame == page.main_frame and req.resource_type in {"fetch", "xhr"}}
        deadline = monotonic() + 3
        while not existing.isdisjoint(self.pending) and monotonic() < deadline:
            page.wait_for_timeout(min(50, max(1, (deadline - monotonic()) * 1000)))

    def owns_document(self, request):
        """登录后的只读主框架 GET 和触发它的菜单点击须共用文档等待预算。"""
        return bool(self.page and request is self.document)

    def interacted(self):
        """首次用户输入即取消入口恢复资格，清空表单也不重新取得资格。菜单动作另有独立的观察。"""
        self.entry_used = True
        if self.page and self.entry:
            self.page = None

    def begin(self, page, name, *, entry=False, bootstrap=False, scripts_only=False):
        """入口连接已重试时仅处理首屏脚本。整个上下文最多自动重进一次空入口，菜单单独判断。"""
        self.page = None
        if (auth_entry(name) or restricted(name) or not direct_path(page.url)
                or entry and (self.entry_used or self.entry_recovered)
                or not bootstrap and auth_entry(unquote(urlsplit(page.url).path))):
            return
        # 读取身份会让浏览器派发已就绪的资源事件。先开始观察，避免漏记快速失败或覆盖中途的拒绝。
        self.page, self.source = page, page.url
        self.entry = entry
        self.bootstrap = bootstrap
        self.scripts_only = scripts_only
        # 工作台迟到的失败不能作为新面板失败的依据。入口脚本可在主文档提交前就已开始读取。
        self.previous = set() if entry else set(self.pending)
        self.document = None
        self.failure = ""
        self.started = monotonic()
        try:
            self.before = identity(page)
        except ControlDenied:
            # 缺少可比对的身份只禁用自动恢复，原有只读点击仍可正常进行。
            self.page = None

    def _start(self, req):
        """新文档须是同标签同源的单个普通 GET。写请求、跳转和额外导航使本次恢复失效。"""
        try:
            frame = req.frame
        except Error:
            # 弹窗第一次请求可能早于框架挂载，不能证明是原标签。
            self.page = None
            return
        if req.is_navigation_request():
            self.errors.pop(frame, None)
        if req.method == "GET" and req.resource_type in {"script", "stylesheet", "xhr", "fetch"}:
            self.pending[req] = frame
            if req.resource_type == "script":
                self.script_deadlines[req] = monotonic() + _SCRIPT_STALL_SECONDS
        if req.method not in {"GET", "HEAD", "OPTIONS"} or write_target(req.url):
            self.entry_used = True
        if not self.page:
            return
        if req.method not in {"GET", "HEAD", "OPTIONS"} or write_target(req.url):
            self.page = None
        elif req.is_navigation_request():
            # 空应用可能自行整页重载。只有首次请求过的完整地址才是可补读的入口。
            target = (self.bootstrap and not self.scripts_only and req.url == self.source
                      if self.entry else self._direct(req.url))
            if (not target or self.document or req.method != "GET" or req.redirected_from or frame != self.page.main_frame):
                self.page = None
            else:
                self.document = req
                self.failure = ""

    def _direct(self, url):
        """地址必须是不同路径，排除登录、参数、锚点和任何跨来源导航。"""
        path = urlsplit(url).path
        return (origin(url) == origin(self.source) and direct_path(url)
                and not auth_entry(unquote(path)) and path != urlsplit(self.source).path)

    def _failed(self, req):
        """只接受明确的临时连接错误。主文档错误不能由其他请求的失败替代。"""
        frame = self._finish(req)
        code = (req.failure or "").removeprefix("net::")
        if req.is_navigation_request() and code in _ERRORS:
            try:
                self.errors[req.frame] = f"{_ERRORS[code]}（{code}）"
            except Error:
                # 尚未挂载的弹窗没有可以关联的主框架。
                return
        if not self.page:
            return
        tracked = frame == self.page.main_frame and req not in self.previous
        if code in _TRANSIENT and (req is self.document or not self.document and tracked
                                   and (not self.bootstrap or req.resource_type == "script")):
            self.failure = code

    def _response(self, response):
        """已收到主文档或身份拒绝时不再导航。资源异常只作为检查页面是否仍然为空的线索。"""
        if response.request in self.script_deadlines:
            self.script_responses.add(response.request)
            if response.status == 200:
                self.script_deadlines[response.request] = monotonic() + _SCRIPT_BODY_SECONDS
            else:
                self.script_deadlines.pop(response.request, None)
        if not self.page:
            return
        if response.request is self.document or response.status in {401, 403}:
            self.page = None
        elif (not self.bootstrap and not self.document and self.pending.get(response.request) == self.page.main_frame
              and response.request not in self.previous and response.status in {500, 502, 503, 504}):
            self.failure = f"HTTP {response.status}"

    def _arrived(self, worker):
        """入口须仍在原地址。菜单必须有之前实际点击、原标签和到达新地址的只读记录。"""
        if self.entry:
            return self.page.url == self.source
        trail = worker.functional_trail
        if not trail or not self._direct(self.page.url):
            return False
        step = trail[-1]
        return (step.tab == worker.tab and step.source == self.source and step.target == self.page.url
                and step.action == "click" and step.role in {"tab", "menuitem"})

    def _empty_panel(self, worker, stalled):
        """页面已有内容、填写、本人验证或短工作时保留现场。脚本停滞也必须复核原页面仍为空。"""
        page = self.page
        if not self._arrived(worker):
            return ""
        # 首次点击已由正常观察等待。没有明确失败时，只有持续空白的异常文档能再读一次。
        signal, status = worker._render_signal(page)
        shell = signal in {"blank", "loading_indicator", "main_pending"}
        if not stalled and not self.failure and (self.bootstrap or not shell or status not in {500, 502, 503, 504}
                                 or monotonic() - self.started < 25):
            return ""
        action = worker.unfinished_action
        if action and not action["watcher"].evaluate("watch => watch.canReopen()"):
            return ""
        if not shell and (not action or signal != "interactive"):
            return ""
        if worker._human_verification(page) or not page.evaluate("""([shell, entry, observed]) => {
            if (document.querySelector('input[type=password],input[autocomplete=one-time-code],iframe,' +
                '[contenteditable=true],dialog[open],[role=dialog],[role=alert]')) return false;
            const fields=[...document.querySelectorAll('input,textarea,select')].filter(el=>
                !['hidden','button','submit','reset','image'].includes(el.type));
            if (entry) return shell && !fields.length && !document.querySelector('form,[role=form]');
            // 跟踪到本次菜单操作且未发生后续交互时，应用自己聚焦到空框不代表用户输入。
            return (shell || fields.length>0) && fields.every(el=>(observed || el!==document.activeElement) &&
                (['checkbox','radio'].includes(el.type) ? !el.checked : !el.value));
        }""", [shell, self.entry, bool(action)]):
            return ""
        return "入口脚本长时间未完成" if stalled else self.failure or "主区持续未加载"

    def recover(self, worker):
        """清除一次性资格后再 GET，重读前后检查身份。返回固定原因供本轮步骤和历史报告使用。"""
        page = self.page
        if (not page or page != worker.tabs.get(worker.tab) or page != worker.observed_page or page.is_closed()
                or worker.business_redirect or worker.business_navigation_error or worker.pending_receiver
                or worker.functional_action or worker.submission_pending or worker.authentication_action
                or worker.business_origin and worker.business_origin != origin(self.source)):
            return ""
        stalled = set()
        if self.document:
            if not self.failure or page.url != "chrome-error://chromewebdata/":
                return ""
            url, reason = self.document.url, self.failure
        else:
            stalled = self._stalled_scripts(page)
            if page.main_frame in self.pending.values() and not stalled:
                return ""
            if not (reason := self._empty_panel(worker, stalled)):
                return ""
            url = page.url
        # 浏览器错误页无法访问原站存储，此时先核对原站 Cookie，返回原地址后再核实完整身份。
        scope = {"target": self.source, "record": {"url": url}}
        current = identity(page, scope, navigating=bool(self.document))
        if (any(self.before[k] != value for k, value in current.items())
                or (self._stalled_scripts(page) != stalled if stalled else page.main_frame in self.pending.values())
                or self.page != page or page != worker.tabs.get(worker.tab)
                or page.url != ("chrome-error://chromewebdata/" if self.document else url)):
            return ""
        self.page = None
        if self.entry:
            self.entry_recovered = True
        outer = worker.business_origin
        worker.business_origin = origin(url)
        worker.unfinished_action = worker.loading_since = None
        try:
            reopen_document(worker, page, url, monotonic() + 25, retry=False, entry=self.entry)
            if identity(page, scope) != self.before:
                raise ControlDenied("只读重进后登录身份已变化，未继续操作。")
        except Error as exc:
            detail = worker.business_navigation_error or failure_reason(exc)
            stage = "打开入口" if self.entry else "菜单切换"
            raise BrowserTaskError(f"{stage}遇到{reason}，只读重进一次后{detail}。未重复操作。") from None
        finally:
            worker.business_origin = outer
        return reason
