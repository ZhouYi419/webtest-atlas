"""用真实 Chrome 错误页、延迟脚本和旧的 loading 快照回归首次打开测试入口。"""

import os
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler
from threading import Event
from time import monotonic

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

from test_landing import website
from test_query_testing import running_test
from webtest_atlas import agent_browser as browser
from webtest_atlas import document_read
from webtest_atlas.browser_tasks import render_feedback
from webtest_atlas.document_read import read_document


pytestmark = pytest.mark.browser
LOGIN = "<main><label>账号<input></label><label>密码<input type=password></label></main>"


@pytest.fixture(autouse=True)
def budgets(monkeypatch):
    """仅缩短本机渲染观察间隔，不模拟请求、网络断开或浏览器错误页。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_WAIT_RENDER_SECONDS", .45)
    monkeypatch.setattr(browser, "_OBSERVE_RENDER_SECONDS", .2)


@pytest.mark.parametrize("attempt", ["network", "script", "clicked", "submit", "denied", "redirect"])
def test_empty_login_document_only_reloads_a_proven_failed_read(attempt):
    """入口脚本或页面自己的同址 GET 断开后只读补一次，人工操作、提交、拒绝访问和跳转不能借此重读。"""
    entered = []
    path = "/user/login"

    def entry():
        """首次只提供空应用；补读才返回控件。"""
        entered.append(True)
        return 200, {}, LOGIN if len(entered) > 1 else "<main></main><script>window.appStarted=true</script>"

    with website({path: entry}) as (site, visits), ExitStack() as stack:
        session = browser._Session(stack)
        initial = session.start(site + path, testing=True, login_method="password")
        assert initial["render"]["state"] == "loading"
        page = session._active()
        broken = []

        def interrupt(route):
            """保留真实浏览器失败信号；仅故障请求断开。"""
            broken.append(route.request.method)
            if attempt == "denied":
                return route.fulfill(status=403)
            route.abort("timedout")

        if attempt in ("network", "redirect"):
            page.route("**/user/*", interrupt, times=1)
            page.evaluate("location.reload()" if attempt == "network" else "location.assign('/user/other')")
            # 失败导航的等待对象会先报错，浏览器的错误页在此后才提交。
            for _ in range(50):
                if page.url == "chrome-error://chromewebdata/":
                    break
                page.wait_for_timeout(40)
            assert page.url == "chrome-error://chromewebdata/"
        else:
            if attempt == "clicked":
                page.mouse.click(35, 35)
            if attempt == "submit":
                page.evaluate("fetch('/save',{method:'POST'}).catch(()=>{})")
            page.route("**/required.js", interrupt)
            page.evaluate("new Promise(done=>{const s=document.createElement('script');s.onerror=()=>done(1);"
                          "s.src='/required.js';document.head.append(s)})")
        result = session.dispatch("wait_for_render", {})
        if attempt in ("network", "script"):
            assert "密码" in result["snapshot"] and result["tab"] == 1
            assert "ERR_TIMED_OUT" in result["entry_reopen"]
            assert len(entered) == 2
        else:
            assert not result.get("entry_reopen") and len(entered) == 1
            if attempt == "redirect":
                assert result["render"]["signal"] == "network_error" and not result["snapshot"]
        assert broken == ["GET"] and all(method == "GET" for method, _ in visits)


@pytest.mark.parametrize("select_first", [True, False])
def test_network_error_after_loading_allows_real_reopen(tmp_path, monkeypatch, select_first):
    """旧观察仍在加载时原标签进入真实网络错误页。直接重开和先切回再重开均须到达原登录表单。"""
    routes = {"/entry": (200, {}, "<main></main>")}
    with website(routes) as (site, visits), ExitStack() as stack:
        session = browser._Session(stack)

        def dispatch(handle, operation, **arguments):
            """同进程调度以便在两次任务调用之间准确中断浏览器导航。"""
            arguments.pop("lifetime", None)
            return session.dispatch(operation, arguments)

        monkeypatch.setattr(browser, "launch_worker", lambda: {"pid": os.getpid()})
        monkeypatch.setattr(browser, "call_worker", dispatch)
        with running_test(tmp_path, monkeypatch, site, path="/entry") as (store, run, step):
            page = session._active()
            page.route("**/failed", lambda route: route.abort("connectionrefused"))
            page.evaluate("location.assign('/failed')")
            for _ in range(50):
                if page.url == "chrome-error://chromewebdata/":
                    break
                page.wait_for_timeout(40)
            assert page.url == "chrome-error://chromewebdata/"
            if select_first:
                current = step("select_tab", tab=1)["observation"]
                assert current["render"]["signal"] == "network_error" and not current["snapshot"]
            routes["/entry"] = (200, {}, LOGIN)
            current = step("reopen_entry")["observation"]
            assert current["tab"] == 1 and "密码" in current["snapshot"]
            assert page.url == site + "/entry" and visits.count(("GET", "/entry")) == 2
            assert all(method == "GET" for method, path in visits)


def test_main_script_deadline_is_bounded():
    """脚本仍在加载时跨过首段期限不要求人工继续。到额外期限仍然无响应则原地停下。"""
    release = Event()

    def delayed():
        """由测试控制脚本结束时间，不重复发送任何读取。"""
        release.wait(10)
        return 200, {"Content-Type": "text/javascript"}, "document.querySelector('main').innerHTML='<p>已加载</p>'"

    html = "<aside>导航</aside><main></main><script src=/app.js></script>"
    with website({"/work": (500, {}, html), "/app.js": delayed}) as (site, visits), ExitStack() as stack:
        session = browser._Session(stack)
        try:
            session.start(site + "/work", testing=True)
            session.navigation_read.interacted()
            session.loading_since = monotonic() - browser._RENDER_TIMEOUT_SECONDS - 1
            assert session.observe()["render"]["state"] == "loading"
            session.loading_since = monotonic() - 2 * browser._RENDER_TIMEOUT_SECONDS - 1
            assert session.observe()["render"]["state"] == "timed_out"
        finally:
            release.set()
        assert "已加载" in session.dispatch("wait_for_render", {"restart": True})["snapshot"]
        assert visits.count(("GET", "/work")) == visits.count(("GET", "/app.js")) == 1


def test_visible_loading_phase_gets_one_bounded_extension():
    """脚本已完成且主区仍在转圈时继续等一次，能自行渲染或超时，不刷新页面。"""
    html = "<main id='body' aria-busy='true'>加载中</main>"
    with website({"/dashboard": (200, {}, html)}) as (site, visits), ExitStack() as stack:
        session = browser._Session(stack)
        session.start(site + "/dashboard", testing=True)
        session.loading_since = monotonic() - browser._RENDER_TIMEOUT_SECONDS - 1
        render = session.observe()["render"]
        assert render["signal"] == "loading_indicator" and render["state"] == "loading"
        session.loading_since = monotonic() - 2 * browser._RENDER_TIMEOUT_SECONDS - 1
        assert session.observe()["render"]["state"] == "timed_out"
        session._active().evaluate("document.querySelector('main').outerHTML='<main><input></main>'")
        assert session.observe()["render"]["state"] == "ready"
        assert visits.count(("GET", "/dashboard")) == 1


def test_late_script_has_a_reason_and_is_not_reloaded():
    """主文档 200 但脚本还在路上时，保留原窗口并提供可区分的原因，等待读取自然完成。"""
    release = Event()

    def slow():
        """主测试收到观察后放行加载，检测脚本执行成功。"""
        release.wait(10)
        return 200, {"Content-Type": "text/javascript"}, "document.body.innerHTML='<input aria-label=账号>'"

    page = "<main></main><script src='/late.js'></script>"
    with website({"/login": (200, {}, page), "/late.js": slow}) as (site, visits), ExitStack() as stack:
        session = browser._Session(stack)
        try:
            obs = session.start(site + "/login", testing=True)
            assert obs["render"]["pending_scripts"] == 1
            assert obs["render"]["scripts_with_response"] == 0
            assert "尚未报告响应头 1 个" in render_feedback(obs)
            assert obs["render"]["state"] == "loading"
        finally:
            release.set()
        assert "账号" in session.dispatch("wait_for_render", {})["snapshot"]
        assert not session.navigation_read.script_responses
        assert visits.count(("GET", "/login")) == 1


@pytest.mark.parametrize("path", ["/user/login", "/user/login?ticket=private", "/save"])
def test_timeout_before_headers_cancels_before_single_safe_retry(path):
    """让首个 GET 完全不返回响应头。只对原空标签的安全路径执行一次补读，其他地址不得重试。"""
    release = Event()
    calls = []

    def stalled():
        """第一次请求保持连接，第二次只能在第一次已经由浏览器终止后到来。"""
        calls.append(True)
        if len(calls) == 1:
            release.wait(6)
            return None
        return 200, {}, LOGIN

    with website({path: stalled}) as (site, visits), sync_playwright() as driver:
        chrome = driver.chromium.launch(channel="chrome")
        page = chrome.new_page()
        events = []
        page.on("request", lambda r: events.append(("start", r.method)))
        page.on("requestfailed", lambda r: events.append(("failure", r.method)))
        try:
            if path == "/user/login":
                reply, _, reason = read_document(page, site + path, monotonic() + .55, wait_until="commit")
                assert reply.status == 200 and "超时" in reason
                assert events[:3] == [("start", "GET"), ("failure", "GET"), ("start", "GET")]
                assert len(calls) == 2
            else:
                with pytest.raises(PlaywrightTimeout):
                    read_document(page, site + path, monotonic() + .55, wait_until="commit")
                assert len(calls) == 1
        finally:
            release.set()
            chrome.close()


@pytest.mark.parametrize("testing", [True, False])
def test_unanswered_initial_login_reuses_only_the_safe_entry(testing):
    """普通登录和功能测试均只补读同一入口。禁止首个导航失败时退回泛化的浏览器故障。"""
    with website({"/user/login": (200, {}, LOGIN)}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        normal = worker._read_route
        attempts = []

        def interrupt(route):
            """只中断首次主文档连接，保留后续浏览器校验逻辑。"""
            if route.request.is_navigation_request():
                attempts.append(route.request.method)
                if len(attempts) == 1:
                    return route.abort("timedout")
            return normal(route)

        worker._read_route = interrupt
        result = worker.start(site + "/user/login", testing=testing)
        assert "ERR_TIMED_OUT" in result["entry_retry"] and "密码" in result["snapshot"]
        assert attempts == ["GET", "GET"] and visits.count(("GET", "/user/login")) == 1


@pytest.mark.parametrize("initial", ["retry", "reopen", "draft", "repeated"])
def test_login_script_after_connection_retry_or_explicit_reopen(monkeypatch, initial):
    """首次连接失败和重开入口都能观察脚本。页面有草稿时不重载，连续脚本故障也只能重进一次。"""
    calls = []
    release = Event()
    monkeypatch.setattr(document_read, "_SCRIPT_STALL_SECONDS", .2)

    def pending():
        """服务端确实收到脚本请求，但暂不返回数据。"""
        release.wait(10)
        return None

    def document():
        """在显式重开前给出普通页面，之后模拟空白应用与最终可操作的登录表单。"""
        calls.append(1)
        count = len(calls)
        if initial == "reopen" and count == 1:
            return 200, {}, "<main>入口暂不可用</main>"
        if count == (3 if initial == "reopen" else 2) and initial != "repeated":
            return 200, {}, LOGIN
        return 200, {}, f"<main></main><script src=/slow-{count}.js></script>"

    routes = {"/login": document, "/slow-1.js": pending, "/slow-2.js": pending}
    with website(routes) as (site, visits), ExitStack() as stack:
        session = browser._Session(stack)
        normal = session._read_route
        first = True

        def interrupt(route):
            """仅在首次打开入口时注入一次已知的连接错误。"""
            nonlocal first
            if initial != "reopen" and first and route.request.is_navigation_request():
                first = False
                return route.abort("timedout")
            return normal(route)

        session._read_route = interrupt
        try:
            original = session.start(site + "/login", testing=True, login_method="password")
            if initial == "reopen":
                original = session.action("reopen_entry")
            else:
                assert "ERR_TIMED_OUT" in original["entry_retry"]
            assert original["render"]["pending_scripts"] == 1
            if initial == "draft":
                session._active().evaluate("document.body.insertAdjacentHTML('afterbegin','<textarea>draft</textarea>')")
            session._active().wait_for_timeout(250)
            result = session.action("observe")
            if initial != "draft":
                assert "脚本" in result["entry_reopen"]
                if initial != "repeated":
                    assert "密码" in result["snapshot"]
            assert not session.action("observe").get("entry_reopen")
            assert len(calls) == {"reopen": 3, "draft": 1}.get(initial, 2)
            assert all(method == "GET" for method, _ in visits)
        finally:
            release.set()


@pytest.mark.parametrize("path,status,guard", [
    ("/user/login", 200, guard) for guard in ("safe", "draft", "data", "clicked", "changed")
] + [("/workspace", 500, "safe"), ("/user/login", 500, "safe"), ("/workspace", 500, "data")])
def test_stalled_bootstrap_recovers_only_the_untouched_document(monkeypatch, path, status, guard):
    """只剩长时间没响应的脚本时重读一次。草稿、额外数据读取、手动交互和身份变化均保留现场。"""
    release = Event()
    monkeypatch.setattr(document_read, "_SCRIPT_STALL_SECONDS", .25)

    def pending():
        """首次脚本在观察期间没有任何响应，释放后不写已关闭的连接。"""
        release.wait(8)
        return None

    hits = []

    def login():
        """第二次访问返回可用登录表单，用服务端访问记录排除反复刷新。"""
        hits.append(1)
        return status, {}, LOGIN if len(hits) == 2 else "<main></main><script src=/bootstrap.js></script>"

    with website({path: login, "/bootstrap.js": pending, "/data": pending}) as (site, visits), ExitStack() as stack:
        try:
            session = browser._Session(stack)
            first = session.start(site + path, testing=True, login_method="password" if path == "/user/login" else None)
            assert first["render"]["pending_scripts"] == 1
            page = session._active()
            if guard == "draft":
                page.evaluate("document.body.insertAdjacentHTML('afterbegin','<input type=hidden><textarea hidden>draft</textarea>')")
            elif guard == "data":
                page.evaluate("void fetch('/data').catch(()=>{})")
            elif guard == "clicked":
                page.mouse.click(15, 15)
            elif guard == "changed":
                page.evaluate("localStorage.setItem('auth-info','changed')")
            page.wait_for_timeout(100)
            result = session.action("observe")
            if guard == "safe":
                assert "密码" in result["snapshot"] and "脚本" in result["entry_reopen"]
                assert not session.action("observe").get("entry_reopen")
            assert len(hits) == (2 if guard == "safe" else 1)
            assert all(method == "GET" for method, _ in visits)
        finally:
            release.set()


def test_accepted_script_must_finish_before_its_body_deadline(monkeypatch):
    """服务端已发 200 和部分脚本后停滞。首段不打断，超时后仅允许补一次空文档。"""
    release = Event()
    sent = Event()
    end_headers = BaseHTTPRequestHandler.end_headers
    # Chromium 可能在脚本完整之前暂不派发 response。按浏览器实际暴露的阶段逐一限时。
    monkeypatch.setattr(document_read, "_SCRIPT_STALL_SECONDS", 1)
    monkeypatch.setattr(document_read, "_SCRIPT_BODY_SECONDS", 1)

    def delayed_body(handler):
        """只延迟首屏脚本的响应结尾，避免把没收到响应头的超时当成断流用例。"""
        end_headers(handler)
        if handler.path == "/slow.js":
            handler.wfile.write(b"/*" + b" " * 2048)
            handler.wfile.flush()
            sent.set()
            release.wait(6)

    monkeypatch.setattr(BaseHTTPRequestHandler, "end_headers", delayed_body)
    routes = {"/": (500, {}, "<main></main><script src=/slow.js></script>"),
              "/slow.js": (200, {"Content-Type": "application/javascript"}, "")}
    with website(routes) as (site, visits), ExitStack() as stack:
        try:
            session = browser._Session(stack)
            first = session.start(site + "/", testing=True)
            assert sent.is_set() and first["render"]["pending_scripts"] == 1
            count = len(session.navigation_read.script_responses)
            assert first["render"]["scripts_with_response"] == count
            assert f"已报告响应头但传输未结束 {count} 个" in render_feedback(first)
            assert not session.observe().get("entry_reopen")
            routes["/"] = (200, {}, LOGIN)
            deadlines = session.navigation_read.script_deadlines
            assert len(deadlines) == 1
            session._active().wait_for_timeout(max(1, (max(deadlines.values()) - monotonic()) * 1000 + 60))
            result = session.observe()
            assert "密码" in result["snapshot"] and "脚本" in result["entry_reopen"]
            assert visits.count(("GET", "/")) == 2 and visits.count(("GET", "/slow.js")) == 1
        finally:
            release.set()


def test_immutable_assets_only_survive_inside_current_context():
    """脚本和样式可以在一次任务内复用，文档、业务数据、可变脚本及后续新任务必须重新取回。"""
    public = {"Cache-Control": "public, max-age=3600, immutable", "Content-Type": "application/javascript"}
    excluded = {"personal": {"Cache-Control": "private, max-age=3600, immutable"},
                "varies": {"Vary": "Cookie"}, "cookie": {"Set-Cookie": "flag=1"},
                "expired": {"Age": "3601"}, "mutable": {"Cache-Control": "public, max-age=60"},
                "nostore": {"Cache-Control": "public, immutable, max-age=99, no-store"}}
    routes = {f"/{key}-deadcafe.js": (200, {**public, **extra}, "window.excluded=true")
              for key, extra in excluded.items()}
    routes.update({"/public-deadcafe.js": (200, public, "window.loaded=true"),
                   "/style-1234abcd.css": (200, {**public, "Content-Type": "text/css"}, "body{color:blue}"),
                   "/mutable.js": (200, public, "window.other=true"),
                   "/key-deadcafe.js?key=x": (200, public, "window.parameter=true")})
    page = ("<main>原文档</main><link rel=stylesheet href=/style-1234abcd.css>" +
            "".join(f"<script src='{url}'></script>" for url in routes if ".js" in url) +
            "<script>fetch('/read-deadcafe.js').then(r=>r.text()).then(()=>document.body.dataset.done=1)</script>")
    routes["/read-deadcafe.js"] = 200, public, "data"
    routes["/"] = 200, {"Content-Type": "text/html"}, page
    with website(routes) as (site, visits):
        for count in (2, 1):
            with ExitStack() as stack:
                worker = browser._Session(stack)
                worker.start(site + "/", testing=True)
                current = worker._active()
                for i in range(count):
                    if i:
                        current.goto("about:blank")
                        current.goto(site + "/")
                    current.wait_for_function("document.body.dataset.done==='1'").dispose()
                    assert current.evaluate("window.loaded && getComputedStyle(document.body).color==='rgb(0, 0, 255)'")
        for path in routes:
            expected = 2 if path in {"/public-deadcafe.js", "/style-1234abcd.css"} else 3
            assert visits.count(("GET", path)) == expected, path
