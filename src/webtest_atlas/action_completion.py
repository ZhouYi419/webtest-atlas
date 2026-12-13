"""在本次动作的原框架内观察异步工作。页面信号只决定等候，不决定授权和业务成功。"""

from contextlib import contextmanager, suppress

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout


# 观察窗口只在已核实的控件收到真实事件时打开。保留原回调、取消语义及返回值，
# 不读取请求内容，不跟踪长期轮询。操作结束时仅还原仍由本次安装的函数。
_WATCH = """element => {
    const original = {set: window.setTimeout, clear: window.clearTimeout,
        fetch: window.fetch, send: XMLHttpRequest.prototype.send};
    const timers = new Set();
    let active = false, outstanding = 0, version = 0, painted = -1;
    const changed = () => {
        const at = ++version;
        if (!timers.size && !outstanding) requestAnimationFrame(() => { painted = at });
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
        timers.add(id);
        changed();
        return id;
    }
    function cancel(id) {
        if (timers.delete(id)) changed();
        return original.clear.call(window, id);
    }
    const finish = () => { outstanding--; changed() };
    function request(...args) {
        const response = original.fetch.apply(this, args);
        if (active) {
            outstanding++;
            changed();
            response.then(finish, finish);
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
        // 已截停的认证请求要由本机用户决定，不能在这里继续等待它的响应。
        pause: () => { requestAnimationFrame(() => { active = false }) },
        ready: () => !active || (!timers.size && !outstanding && painted === version),
        settled: () => !timers.size && !outstanding && painted === version,
        release() {
            active = false;
            for (const type of events) window.removeEventListener(type, enable, true);
            if (window.setTimeout === schedule) window.setTimeout = original.set;
            if (window.clearTimeout === cancel) window.clearTimeout = original.clear;
            if (window.fetch === request) window.fetch = original.fetch;
            if (XMLHttpRequest.prototype.send === send) XMLHttpRequest.prototype.send = original.send;
        }
    };
}"""


@contextmanager
def watch_action(control, frame, budget):
    """绑定一次实际操作，等待已排队的回调、请求和下一次渲染。预算仅用于中止无界活动。"""
    state = {"pending": False}
    if frame is None:
        yield state
        return
    watcher = control.evaluate_handle(_WATCH)
    state["watcher"] = watcher
    try:
        yield state
        state["frame"] = frame
        state["pending"] = not wait_action(state, budget, initial=True)
    finally:
        with suppress(Error):
            watcher.evaluate("watch => watch.release()")
        if not state["pending"]:
            with suppress(Error):
                watcher.dispose()


def wait_action(state, budget, *, initial=False):
    """续查只看本次发起的工作和最后一帧。监听器已还原，后来的后台请求不会延长等待。"""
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
            watcher.dispose()
    return True
