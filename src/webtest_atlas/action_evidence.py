"""本机动作取证。请求正文和认证材料只在浏览器进程中过滤，输出最少的定位字段。"""

import base64
import json
import re
from contextlib import suppress
from datetime import UTC, datetime
from time import monotonic

from playwright.sync_api import Error

from .query_knowledge import public_text


_SECRET = re.compile(
    r"auth|bearer|jwt|credential|secret|access|token|cookie|csrf|xsrf|password|passwd|passcode|private|login|"
    r"openid|unionid|api[-_]?key|sign(?:ature)?|sessionkey|otp|sms|verification|pin[_-]?code|email|mobile|phone|"
    r"cardno|identity|idcard|验证码|凭证|口令|密码|密钥|身份证|银行卡|手机|邮箱", re.I)
_IDENTIFIER = re.compile(
    r"(?:^|[_\-.])(?i:uuid|guid|id|no|number|serial|reference|ref)$|"
    r"(?<=[a-z0-9])(?:Id|ID|Uuid|UUID|Guid|GUID|No|Number|Serial|Reference|Ref)$|"
    r"^(?i:session|conversation|thread|chat|dialog|message|request|trace|order|record|product|task|user|file|job)id$|"
    r"编号$|单号$|流水号$|标识$|追踪号$")
_BIZ = re.compile(r"^(?:success|status|ok|errno|errcode|errorcode|bizcode|code|model|modelname|modelversion|finishreason)$", re.I)
_SESSION = re.compile(r"session|会话", re.I)
_TOKEN_VALUE = re.compile(r"(?i)^(?:bearer|basic|eyJ|sk[-_]|gh[pousr]_|xox[baprs]-)")
_SAFE_VALUE = re.compile(r"[\w.\-:/]{1,96}")
RECEIPT_LIMIT = 384 * 1024


def safe_value(key, value, scrub, *, conversation=False, secrets=()):
    """只允许短业务编号和枚举。认证命名空间、已知私密值、地址和联系方式永不作为业务标识。"""
    if not isinstance(value, (str, int, bool)) or not isinstance(key, str) or len(key) > 72:
        return None
    value = str(value)
    if not value or _SECRET.search(key) or _TOKEN_VALUE.search(value) or not _SAFE_VALUE.fullmatch(value):
        return None
    if not re.fullmatch(r"[\w.\-]+", key) or any(term and term in value for term in secrets):
        return None
    if public_text(scrub(value)) != value or public_text(scrub(key)) != key or "://" in value:
        return None
    # Session 在非对话业务下可能只是认证句柄。对话场景仍排除 Cookie 和网页存储中的认证材料。
    if _SESSION.search(key) and (not conversation or not re.search(r"(?:id|uuid|no|编号|号)$", key, re.I)):
        return None
    if (len(value) in (15, 18) and value[:14].isdigit()
            or key.lower().endswith("code") and value.isdigit() and 4 <= len(value) <= 8):
        return None
    return value


def business_fields(data, scrub, *, conversation=False, secrets=()):
    """按字段语义和结构识别业务标识。多对象使用完整路径，数组仅采样，不把相邻行编号当作目标。"""
    result = {}
    def visit(node, path, depth):
        """跳过整段认证数据，限制深度、扇出和最终字段数。"""
        if depth > 5 or len(result) >= 18:
            return
        if isinstance(node, list):
            if len(node) == 1:
                visit(node[0], path, depth + 1)
            return
        if not isinstance(node, dict):
            return
        for key, value in list(node.items())[:64]:
            if len(result) >= 18:
                break
            full = path + key
            if _SECRET.search(full) or len(full) > 72:
                continue
            if isinstance(value, (dict, list)):
                visit(value, full + ".", depth + 1)
                continue
            folded = re.sub(r"[_.-]", "", key)
            if not (_IDENTIFIER.search(key) or _BIZ.fullmatch(folded) or key in {"id", "ID", "uuid", "traceparent"}):
                continue
            if (safe := safe_value(full, value, scrub, conversation=conversation, secrets=secrets)) is not None:
                result[full] = safe
    visit(data, "", 0)
    return result


def _decode(body, mime):
    """读取有上限的结构化响应或完整流，忽略网页正文和纯文本回显。"""
    if len(body) > RECEIPT_LIMIT:
        return []
    if "event-stream" in mime or "ndjson" in mime:
        parts = []
        for line in body.splitlines()[:2048]:
            content = line.removeprefix(b"data:").strip()
            if content.startswith(b"{"):
                with suppress(ValueError, RecursionError):
                    parts.append(json.loads(content))
        return parts
    if "json" in mime:
        with suppress(ValueError, RecursionError):
            return [json.loads(body)]
    return []


def local_secrets(page):
    """排除 Cookie 和存储中的令牌，包括嵌套在登录状态 JSON 内的值。安全上下文不完整时停用正文标识。"""
    try:
        values = [entry["value"] for entry in page.context.cookies()]
        values.extend(page.evaluate("""() => [localStorage,sessionStorage].flatMap(storage=>
            Object.keys(storage).map(k=>storage.getItem(k)))"""))
        result = set()
        pending = list(values)
        while pending:
            item = pending.pop()
            if len(result) + len(pending) > 4096:
                return None
            if isinstance(item, dict):
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, str) and len(item) >= 4 and item not in result:
                result.add(item)
                if item.lstrip().startswith(("{", "[")):
                    if len(item) > RECEIPT_LIMIT:
                        return None
                    with suppress(ValueError, RecursionError):
                        pending.append(json.loads(item))
        return result
    except Error:
        return None


def request_proof(request, worker, *, conversation=False, completed=True, first_ms=None, total_ms=None,
                  thread_parameters=None):
    """仅处理通过授权检查且已关联的动作。首段和完成使用相同浏览器时间基准，不跨时钟拼接。"""
    proof = {"method": request.method, "path": worker._request_path(request.url)}
    response = request.response() if completed else None
    known = local_secrets(request.frame.page) if response or thread_parameters else None
    context = {"conversation": conversation and known is not None, "secrets": known or set()}
    if conversation and known is not None and thread_parameters:
        # 发送时的会话号可辅助定位，即使接口没有回传。它不能证明服务端沿用了同一会话。
        if params := business_fields(thread_parameters, worker._text, **context):
            proof["sent_identifiers"] = params
    if completed and request.failure:
        # 已收到响应头也可能在传输中途断开，不能将请求失败时的 200 当成完整回执。
        proof["state"] = f"收到 HTTP {response.status} 响应头后传输中断" if response else "网络失败"
        return proof
    if response is None:
        proof["state"] = "结果待核实"
        return proof
    proof["status"] = response.status
    timing = request.timing
    if total_ms is not None and total_ms >= 0:
        proof["duration_ms"] = round(total_ms)
    elif timing.get("responseEnd", -1) >= 0:
        proof["duration_ms"] = max(0, round(timing["responseEnd"]))
    if conversation and first_ms is not None and total_ms is not None and 0 <= first_ms <= total_ms:
        proof["first_chunk_ms"] = max(0, round(first_ms))
    # 仅看追踪头及对话业务明确命名的响应头。不把通用会话头当作业务会话。
    headers = {k: v for k, v in response.headers.items()
               if re.search(r"trace|request-id|correlation|transaction-id|tracking", k, re.I)
               or context["conversation"] and re.fullmatch(r"(?:x-)?(?:conversation|thread|chat|message)-id", k, re.I)}
    public = business_fields(headers, worker._text, **context)
    mime = response.headers.get("content-type", "").lower()
    if known is not None and any(t in mime for t in ("json", "event-stream")):
        try:
            if 0 <= request.sizes()["responseBodySize"] <= RECEIPT_LIMIT:
                body = response.body()
                chunks = _decode(body, mime)
                inconsistent = set()
                for data in chunks:
                    for k, v in business_fields(data, worker._text, **context).items():
                        if k in public and public[k] != v and _IDENTIFIER.search(k):
                            inconsistent.add(k)
                            del public[k]
                            proof["body_note"] = "响应中同名业务标识不唯一，未任选其一。"
                        if k not in inconsistent and len(public) < 22:
                            public[k] = v
                    if isinstance(data, dict) and (data.get("success") is False or data.get("ok") is False):
                        proof["rejected"] = True
                if "event-stream" in mime:
                    proof["stream"] = "已收到结束标记" if b"[DONE]" in body else "传输结束，未确认业务结束标记"
        except Error:
            proof["body_note"] = "未能取得已完成的结构化响应"
    if public:
        proof["identifiers"] = public
    return proof


class ActionLog:
    """只订阅本次动作所在的窗口，区分网络失败、页面异常与同期控制台输出。"""

    def __init__(self, worker):
        """保留浏览器私有引用，原始报文和错误文本不跨进程。"""
        self.worker = worker
        self.page = worker._active()
        self.requests = []
        self.thread_parameters = {}
        self.finished = set()
        self.failures = set()
        self.events = []
        self.started = monotonic()
        self.at = datetime.now(UTC).isoformat(timespec="milliseconds")
        self._callbacks = [("requestfinished", lambda req: self.finished.add(req)),
                           ("requestfailed", lambda req: self.failures.add(req)),
                           ("console", self._console), ("pageerror", self._error)]
        self._network = {}
        self._debug = None

    def _console(self, message):
        """仅保留错误分类和标准错误码，排除任意日志中的用户值。"""
        if message.type == "error" and len(self.events) < 5:
            code = re.search(r"\b(?:[45]\d\d|ERR_[A-Z_]{2,40}|TypeError|RangeError|ReferenceError|SyntaxError)\b", message.text)
            self.events.append("控制台错误" + (" · " + code[0] if code else "（原文已隐藏）"))

    def _error(self, error):
        """未捕获的浏览器异常只记录标准类型，不复制堆栈和参数。"""
        if len(self.events) < 5:
            name = getattr(error, "name", "")
            self.events.append("页面脚本异常" + (" · " + name if name in
                               {"TypeError", "ReferenceError", "RangeError", "SyntaxError"} else ""))

    def _begin(self, event):
        """按浏览器的请求编号登记真实时间起点，仅用于唯一 URL 与方法的首段匹配。"""
        info = event.get("request", {})
        if len(self._network) < 32:
            self._network[event["requestId"]] = [info.get("method"), info.get("url"), event["timestamp"],
                                                  None, None, monotonic(), None, None]

    def _data(self, event):
        """第一批非空数据到达才算首段，避免把响应头到达当成首段。"""
        entry = self._network.get(event["requestId"])
        if entry and entry[3] is None and event.get("dataLength"):
            entry[3] = (event["timestamp"] - entry[2]) * 1000
            entry[6] = (monotonic() - entry[5]) * 1000

    def _complete(self, event):
        """从同一 CDP 请求的完成事件计算真实接收总时长，排除页面渲染和轮询耗时。"""
        entry = self._network.get(event["requestId"])
        if entry:
            entry[4] = (event["timestamp"] - entry[2]) * 1000
            entry[7] = (monotonic() - entry[5]) * 1000

    def __enter__(self):
        """同一动作仅挂接一次，CDP 不可用时仍能从普通 Playwright 事件取证。"""
        for name, callback in self._callbacks:
            self.page.on(name, callback)
        try:
            self._debug = self.page.context.new_cdp_session(self.page)
            self._debug.on("Network.requestWillBeSent", self._begin)
            self._debug.on("Network.dataReceived", self._data)
            self._debug.on("Network.loadingFinished", self._complete)
            self._debug.send("Network.enable")
        except Error:
            if self._debug:
                with suppress(Error):
                    self._debug.detach()
            self._debug = None
        return self

    def __exit__(self, *args):
        """结束后卸载全部监听，避免把后台轮询和下一次提交混入原用例。"""
        for name, callback in self._callbacks:
            self.page.remove_listener(name, callback)
        if self._debug:
            with suppress(Error):
                self._debug.detach()

    def evidence(self, conversation=False):
        """同一 URL 多次请求不猜首段归属，恢复请求由调用方分开记录。"""
        data = {"at": self.at}
        if self.events:
            data["observed_errors"] = list(dict.fromkeys(self.events))
        records = []
        for req in self.requests:
            times = [r for r in self._network.values() if r[:2] == [req.method, req.url]]
            first, total = times[0][3:5] if len(times) == 1 else (None, None)
            # 小响应可能已收完才派发 dataReceived，不能拿两个时钟的读数相减或把首段截成总计。
            observed = conversation and first is not None and total is not None and first > total
            if observed:
                first, total = times[0][6:8]
            proof = request_proof(req, self.worker, conversation=conversation,
                                  completed=req in self.finished or req in self.failures,
                                  first_ms=first, total_ms=total, thread_parameters=self.thread_parameters)
            if observed and "first_chunk_ms" in proof:
                proof["timing_source"] = "浏览器事件观察"
            if conversation and "first_chunk_ms" not in proof:
                proof["timing_note"] = "未观察到可唯一关联的首段和完成事件"
            records.append(proof)
        if records:
            data["requests"] = records
        return data


# 只放开重新核实的原生节点、无额外文字的标签和明确反馈。隐藏相邻资料、图片和伪元素。
_REGION = r"""(el, [label, sample]) => {
    if (!el.isConnected || !el.matches('input,textarea,button,select,[role=button],[role=switch],[role=radio],[role=checkbox],[contenteditable=true]'))
        return null;
    const path = node => {
        const parts=[];
        while(node.parentElement){
            parts.unshift(':nth-child('+([...node.parentElement.children].indexOf(node)+1)+')');
            node=node.parentElement;
        }
        return node===document.documentElement ? 'html > '+parts.join(' > ') : '';
    };
    const tags=[], readable=[], markers=[], shapes=[];
    const candidates=[...(el.labels||[])];
    const title=el.closest('fieldset')?.querySelector('legend');
    if(title)candidates.push(title);
    for(const node of candidates){
        if(node.textContent.trim()===label && !node.querySelector('img,svg,button,select,textarea')
            && !node.getAttribute('style'))tags.push(node);
    }
    const form=el.form||el.closest('form,[role=form]')||document.body;
    // 自绘单选组件的原生框可能完全透明。只截取同一组核实过的标题和真实空白指示器，
    // 不显示选项文案、用户图片、相邻字段或额外生成的选中状态。
    const proxy=el.matches('input[type=radio],input[type=checkbox]') &&
        (!el.getClientRects().length || !el.checkVisibility({checkOpacity:true}));
    if(proxy && el.labels?.length===1 && el.labels[0].control===el){
        const compact=text=>text.replace(/[\s*＊:：]/gu,'');
        // 包装层数随组件库和屏宽变化。遇到其他控件、表单边界或不唯一的标题就停止。
        for(let root=el.labels[0].parentElement; root && root!==form; root=root.parentElement){
            if(root.matches('form,[role=form],dialog,main,body'))break;
            const nodes=[...root.querySelectorAll('input,textarea,select,button,[contenteditable=true]')];
            if(!nodes.includes(el) || nodes.length>20 || nodes.some(n=>n.type!==el.type||n.name!==el.name))break;
            const headings=[...root.querySelectorAll('label,legend,span,div,strong')].filter(n=>
                !n.childElementCount && !n.getAttribute('style') && !n.closest('label:has(input)') &&
                compact(n.textContent)===compact(label));
            if(!headings.length)continue;
            if(headings.length!==1)break;
            const options=nodes.map(n=>{
                if(n.labels?.length!==1 || n.labels[0].control!==n || !root.contains(n.labels[0]))return [];
                return [...n.labels[0].querySelectorAll('i:empty,span:empty,div:empty')].filter(indicator=>{
                    const b=indicator.getBoundingClientRect();
                    return b.width>=6 && b.height>=6 && b.width<=48 && b.height<=48 &&
                        !indicator.hasAttribute('style') && indicator.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
                });
            });
            if(options.some(list=>list.length!==1))break;
            tags.push(...headings);
            markers.push(...options.flat());
            // 仅恢复页面本来就绘制的空伪元素。文字、图像、attr() 生成内容一律不显示。
            for(const marker of markers)for(const pseudo of ['::before','::after']){
                const style=getComputedStyle(marker,pseudo);
                if(style.content==='""' && style.backgroundImage==='none' && style.maskImage==='none' &&
                    style.visibility==='visible')shapes.push(path(marker)+pseudo);
            }
            break;
        }
    }
    for (const node of form.querySelectorAll('[role=alert],[role=status],output')){
        if(node.childElementCount || node.getAttribute('style'))continue;
        const message=node.textContent.trim();
        if(/^(保存|提交|上传|操作|修改|校验|请求|发送)(已)?(成功|失败|出错|超时)[！。!]?$/u.test(message)
            || /^(success|failed|error|saved|invalid)( [45]\d\d)?$/iu.test(message)){
            tags.push(node); readable.push(message);
        }
    }
    const plain=el.matches('button')&&el.textContent.trim()===label&&!el.childElementCount;
    const synthetic=sample&&el.value===sample&&el.matches('input[type=text],input[type=number],input[type=date],input:not([type]),textarea');
    if(!proxy&&!el.matches('input[type=file]')&&!el.getClientRects().length)return null;
    const seen=[el,...tags].filter(n=>n.getClientRects().length && n.checkVisibility({checkOpacity:true}));
    if(!seen.length)return null;
    const boxes=[...seen,...markers].map(node=>node.getBoundingClientRect());
    const x=Math.max(0,Math.floor(Math.min(...boxes.map(b=>b.left)))-14);
    const y=Math.max(0,Math.floor(Math.min(...boxes.map(b=>b.top)))-14);
    const width=Math.min(innerWidth,Math.ceil(Math.max(...boxes.map(b=>b.right)))+14)-x;
    const height=Math.min(innerHeight,Math.ceil(Math.max(...boxes.map(b=>b.bottom)))+14)-y;
    if(width<12||width>1500||height<12||height>960)return null;
    return {show:seen.map(path), markers:markers.map(path), shapes, hide:plain||synthetic?'':path(el), readable,
        clip:{x:x+scrollX,y:y+scrollY,width,height}};
}"""


def _capture_masked(page, node, state, style):
    """两种截图都要核实遮罩。整页仍在等网络字体时，只截 Chromium 的同一控件区域。"""
    clip = state["clip"]
    sheet = page.add_style_tag(content=style)
    try:
        # 用当前节点执行校验，同时兼容 Locator 和 ElementHandle。页面能用更强的样式单独绘制文字。
        verify = """(target, [sheet, css, visible, hidden, clip]) => {
            if (!sheet.isConnected || !sheet.sheet?.cssRules.length || sheet.textContent!==css ||
                !target.isConnected || getComputedStyle(document.body).visibility!=='hidden') return false;
            const matches = visible.map(selector => document.querySelector(selector));
            if (matches.some(n=>!n || getComputedStyle(n).visibility!=='visible')) return false;
            const allowed = new Set(matches);
            const x = clip.x - scrollX, y = clip.y - scrollY;
            for (const n of document.querySelectorAll('*')) {
                for (const pseudo of ['::before','::after','::marker']) {
                    const s = getComputedStyle(n, pseudo);
                    if (s.visibility==='visible' && !['none','normal','""'].includes(s.content)) return false;
                }
                if (allowed.has(n) || getComputedStyle(n).visibility !== 'visible') continue;
                const b = n.getBoundingClientRect();
                if (b.width && b.height && b.right>x && b.bottom>y &&
                    b.left<x+clip.width && b.top<y+clip.height) return false;
            }
            if (hidden) {
                const s = getComputedStyle(target);
                if (document.querySelector(hidden)!==target || s.webkitTextFillColor!=='rgba(0, 0, 0, 0)' ||
                    s.webkitTextStrokeWidth!=='0px' || s.textShadow!=='none') return false;
                const selection = document.getSelection();
                if ((document.activeElement===target && target.selectionStart!==target.selectionEnd) ||
                    (selection && !selection.isCollapsed && selection.containsNode(target,true))) return false;
            }
            return true;
        }"""
        args = [sheet, style, state["show"] + state["markers"], state["hide"], clip]
        if not node.evaluate(verify, args):
            return None
        if page.evaluate("document.fonts.status === 'loading'"):
            session = page.context.new_cdp_session(page)
            try:
                data = session.send("Page.captureScreenshot", {
                    "format": "png", "clip": {**clip, "scale": 1}, "captureBeyondViewport": True,
                })
                png = base64.b64decode(data["data"])
            finally:
                session.detach()
        else:
            png = page.screenshot(clip=clip, scale="css", timeout=2000)
        return png if node.evaluate(verify, args) else None
    finally:
        # 先在不播放过渡的状态下还原资料可见性，提交一次样式计算，再交还站点原动效。
        sheet.evaluate("""sheet => {
            try {
                sheet.textContent='*,*::before,*::after{transition:none!important}';
                void document.documentElement.offsetHeight;
            } finally { sheet.remove(); }
        }""")
        sheet.dispose()


def field_image(page, node, label, synthetic="", *, diagnostics=None):
    """只截真实控件，失败时仅给出固定阶段，避免在日志里留下浏览器错误携带的资料和网址。"""
    stage = "控件定位或滚动未完成"
    try:
        if node.is_visible() and not node.evaluate("""el => {
            const b=el.getBoundingClientRect();
            return b.left>=0 && b.top>=0 && b.right<=innerWidth && b.bottom<=innerHeight;
        }"""):
            node.scroll_into_view_if_needed(timeout=1000)
        stage = "没有可安全隔离的控件区域"
        sample = synthetic if isinstance(synthetic, str) and len(synthetic) <= 80 else ""
        state = node.evaluate(_REGION, [label, sample])
        if not state:
            return None
        target = r"html(?: > :nth-child\(\d+\))+"
        if (not all(re.fullmatch(target, sel) for sel in state["show"] + state["markers"])
                or not all(re.fullmatch(target + r"::(?:before|after)", sel) for sel in state["shapes"])):
            return None
        # 组件的 transition:all 可能使文字或相邻节点在遮罩生效后仍短暂可见。
        style = """*,*::before,*::after {transition:none!important}
           * {visibility:hidden!important;background-image:none!important;box-shadow:none!important;
           text-shadow:none!important;filter:none!important;mask:none!important;list-style:none!important}
           *::before,*::after,*::marker {content:none!important}
           html,body{background:#fff!important}
           input::placeholder,textarea::placeholder{color:transparent!important}
           input::file-selector-button {visibility:hidden!important}
           """ + ",".join(state["show"]) + """{visibility:visible!important;color:#172132!important;
           -webkit-text-fill-color:#172132!important;background:#fff!important;font-family:system-ui!important}"""
        if state["markers"]:
            # 保留指示器自己的边框、背景色和圆点位置。无原生绘制证据时不合成勾选效果。
            style += ",".join(state["markers"]) + "{visibility:visible!important;background-image:none!important}"
        if state["shapes"]:
            style += ",".join(state["shapes"]) + """{content:""!important;visibility:visible!important;
                background-image:none!important;mask:none!important;filter:none!important;box-shadow:none!important}"""
        if state["hide"]:
            style += state["hide"] + """{color:transparent!important;-webkit-text-fill-color:transparent!important;
                -webkit-text-security:disc!important;-webkit-text-stroke-width:0!important;caret-color:transparent!important}"""
        stage = "浏览器未能完成遮罩截图"
        png = _capture_masked(page, node, state, style)
        stage = "遮罩未通过可见性检查" if not png else "截图过大或控件区域发生变化"
        if png and len(png) <= 600_000 and state == node.evaluate(_REGION, [label, sample]):
            stage = ""
            return base64.b64encode(png).decode("ascii")
    except Error:
        # 目标销毁或快照变化时禁止退化为整页截图。
        return None
    finally:
        if diagnostics is not None and stage:
            diagnostics.append(stage)
    return None
