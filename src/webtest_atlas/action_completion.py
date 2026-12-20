"""在本次动作的原框架内观察异步工作。页面信号只决定等候，不决定授权和业务成功。"""

from contextlib import contextmanager, suppress

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout


# 观察窗口只在已核实的控件收到真实事件时打开。保留原回调、取消语义及返回值，
# 不读取请求内容，不跟踪长期轮询。操作结束时仅还原仍由本次安装的函数。
_WATCH = """(element, [navigation, receiptLimit]) => {
    const original = {set: window.setTimeout, clear: window.clearTimeout,
        fetch: window.fetch, send: XMLHttpRequest.prototype.send};
    const timers = new Map();
    // 只有这次导航新打开的菜单或编辑区才可作为到达信号。既有内容、登录和业务提交仍等完整回执。
    const start = location.href;
    const panels = 'dialog[open],[role=dialog],[role=tabpanel]';
    const selector = navigation==='menu' ? '[role=menuitem],[role=menu] a[href],[role=menu] button' :
        ':is(form,[role=form],'+panels+') :is(input,select,textarea)';
    const visible = node => node.getClientRects().length && node.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})
        && !node.closest('[inert],[aria-hidden=true],[aria-busy=true],[aria-disabled=true],:disabled');
    const present = navigation && new Set([...document.querySelectorAll(selector)].filter(visible));
    const openPanels = navigation==='editor' && new Set([...document.querySelectorAll(panels)].filter(visible));
    const arrived = () => {
        if (!navigation || navigation==='editor' &&
                document.querySelector('input[type=password],input[autocomplete=one-time-code]')) return false;
        return [...document.querySelectorAll(selector)].some(node => {
            if (present.has(node) || !visible(node)) return false;
            if (navigation==='menu') return true;
            // 同地址的对话框和页签必须由本次新展开。已在页面上的表单不能为本次点击作证。
            const panel = node.closest(panels);
            if (location.href===start && (!panel || openPanels.has(panel))) return false;
            if (node.readOnly || ['submit','button','image','reset','hidden'].includes(node.type)) return false;
            return ['checkbox','radio'].includes(node.type) ? node.checked : !!node.value;
        });
    };
    // 不取消、不执行页面的后台清理。短计时器和仍在途的请求始终要等。
    const idle = () => !outstanding && (!timers.size || navigation && [...timers.values()].every(Boolean));
    // 自动聚焦不代表有人编辑。菜单之外的点击、按键或输入都要保留现场，包括输入后又清空。
    let edited = false;
    const edits = ['input','change','keydown','pointerdown'];
    const protect = event => {
        if (!['pointerdown','keydown'].includes(event.type) || !event.composedPath().includes(element)) edited = true;
    };
    if (navigation==='editor') {
        for (const type of edits) window.addEventListener(type,protect,true);
    }
    let active = false, outstanding = 0, version = 0, painted = -1;
    const settled = () => painted===version && idle() && (!timers.size || arrived());
    const restoreCancel = () => {
        if (window.clearTimeout === cancel) window.clearTimeout = original.clear;
    };
    const changed = () => {
        // 首轮结束后，最后一个旧定时器无论执行还是取消，都立即还原站点的取消函数。
        if (!active && !timers.size) restoreCancel();
        const at = ++version;
        if (idle()) requestAnimationFrame(() => { painted = at });
    };
    const enable = event => {
        if (event.isTrusted && event.composedPath().includes(element)) {
            active = true;
            changed();
        }
    };
    // 只观察有限的一次性工作。持续倒计时和站点既有的轮询不承担完成信号。
    function schedule(callback, delay, ...args) {
        if (!active || typeof callback !== 'function') return original.set.call(window, callback, delay, ...args);
        const id = original.set.call(window, function(...values) {
            timers.delete(id);
            try { return callback.apply(this, values) } finally { changed() }
        }, delay, ...args);
        timers.set(id, typeof delay==='number' && delay>=30000 && delay<=2147483647);
        changed();
        return id;
    }
    function cancel(id) {
        if (timers.delete(id)) changed();
        return original.clear.call(window, id);
    }
    const finish = () => { outstanding--; changed() };
    // 有些页面只 await fetch，不读取响应体。浏览器可能一直不报接收完成，重进时才中断。
    // 仅读受控写入或菜单读取错误的小型副本，不接触原流、不保存字节。完成仍以浏览器网络事件为准。
    const streamError = error => {
        // 副本可能已被锁定、取消或遇到断流。网络结果由原请求的 requestfailed / requestfinished 裁定。
        if (!(error instanceof TypeError || error instanceof DOMException)) throw error;
    };
    async function drainReceipt(response, limit) {
        const mime=(response.headers.get('content-type')||'').split(';')[0].toLowerCase().trim();
        if (!response.body || response.bodyUsed || response.body.locked ||
            !(mime==='application/json' || mime.endsWith('+json') || mime==='text/plain') ||
            Number(response.headers.get('content-length'))>limit) return;
        const reader=response.clone().body.getReader();
        const cancel=()=>reader.cancel().catch(streamError);
        const timer=original.set.call(window, cancel, 4000);
        try {
            let bytes=0;
            while (bytes<=limit) {
                const {done, value}=await reader.read();
                if (done) return;
                bytes+=value.byteLength;
            }
            cancel();
        } finally {
            original.clear.call(window,timer);
            reader.releaseLock();
        }
    }
    function request(...args) {
        const response = original.fetch.apply(this, args);
        if (active) {
            outstanding++;
            changed();
            const method=args[1]?.method || args[0]?.method || 'GET';
            const receipt=receiptLimit && /^(POST|PUT|PATCH)$/i.test(method);
            if (receipt || navigation==='editor' && /^GET$/i.test(method)) {
                // 旁路读取失败时不影响站点原有的 Promise，也不自行生成请求完成事件。
                response.then(received=>{
                    if (receipt || received.status>=500) {
                        drainReceipt(received, receipt ? receiptLimit : 16384).catch(streamError);
                    }
                    finish();
                }, finish);
            } else response.then(finish, finish);
        }
        return response;
    }
    function send(...args) {
        if (!active) return original.send.apply(this, args);
        outstanding++;
        changed();
        this.addEventListener('loadend', finish, {once:true});
        try { return original.send.apply(this, args) }
        catch (error) {
            this.removeEventListener('loadend', finish);
            finish();
            throw error;
        }
    }
    const events = ['pointerover','click','input','keydown','submit'];
    for (const type of events) window.addEventListener(type, enable, true);
    window.setTimeout = schedule;
    window.clearTimeout = cancel;
    window.fetch = request;
    XMLHttpRequest.prototype.send = send;
    return {
        // 文件选择及下拉选择由浏览器驱动派发事件。仅供已核实的功能控件主动开启观察。
        begin: () => { active = true; changed() },
        // 已截停的认证请求要由本机用户决定，不能在这里继续等待它的响应。
        pause: () => { requestAnimationFrame(() => { active = false }) },
        ready: () => !active || settled(),
        canReopen: () => navigation==='editor' && !edited && idle() && painted===version,
        settled,
        release(pending) {
            active = false;
            if (!pending && navigation==='editor') {
                for (const type of edits) window.removeEventListener(type,protect,true);
            }
            for (const type of events) window.removeEventListener(type, enable, true);
            if (window.setTimeout === schedule) window.setTimeout = original.set;
            // 续查期间只保留对已登记定时器的取消观察，避免把已取消的回调永久算作待办。
            if (!pending || !timers.size) restoreCancel();
            if (window.fetch === request) window.fetch = original.fetch;
            if (XMLHttpRequest.prototype.send === send) XMLHttpRequest.prototype.send = original.send;
        }
    };
}"""


@contextmanager
def watch_action(control, frame, budget, *, navigation="", receipt_limit=0):
    """导航可用到达信号，读取错误副本限 16 KiB。表单写入另设回执上限，认证、查询和对话不读副本。"""
    state = {"pending": False}
    if frame is None:
        yield state
        return
    watcher = control.evaluate_handle(_WATCH, [navigation, receipt_limit])
    state["watcher"] = watcher
    try:
        yield state
        state["frame"] = frame
        state["pending"] = not wait_action(state, budget, initial=True)
    finally:
        with suppress(Error):
            watcher.evaluate("(watch, pending) => watch.release(pending)", state["pending"])
        if not state["pending"]:
            with suppress(Error):
                watcher.dispose()


def wait_action(state, budget, *, initial=False):
    """续查本次定时器、请求与绘制。确认导航已到达后也要还原对长计时器取消动作的观察。"""
    frame, watcher = state["frame"], state["watcher"]
    try:
        if not frame.is_detached():
            condition = "watch => watch.ready()" if initial else "watch => watch.settled()"
            if budget > 0:
                frame.wait_for_function(condition, arg=watcher, timeout=budget * 1000).dispose()
            elif not watcher.evaluate(condition):
                return False
    except PlaywrightTimeout:
        return False
    except Error as exc:
        # 整页跳转后旧脚本已销毁，交给新文档的可见性判断。
        if not frame.is_detached() and not any(message in str(exc) for message in (
            "Execution context was destroyed", "different context", "JSHandles can be evaluated only",
            "Cannot find context", "Frame was detached",
        )):
            raise
    if not initial:
        with suppress(Error):
            watcher.evaluate("watch => watch.release(false)")
        with suppress(Error):
            watcher.dispose()
    return True
