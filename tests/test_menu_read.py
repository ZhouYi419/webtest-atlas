"""只读菜单切换后，用真实浏览器验证单次恢复、数据保护及拒绝边界。"""

from contextlib import ExitStack
from threading import Event
from time import sleep

import pytest

from test_agent_browser import ref
from test_landing import website
from webtest_atlas import agent_browser as browser
from webtest_atlas.agent_transport import BrowserTaskError


pytestmark = pytest.mark.browser
EDITOR = "<main><form><label>货架位置<input value='B-12'></label></form></main>"


@pytest.fixture(autouse=True)
def small_budget(monkeypatch):
    """只压缩本地浏览器分段观察时间，网络错误和页面切换仍由真实事件触发。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_OBSERVE_RENDER_SECONDS", .3)
    monkeypatch.setattr(browser, "_WAIT_RENDER_SECONDS", .6)


def menu_site(script, **extra):
    """菜单只允许点一次，以页面会话计数同时证明重进并未回放菜单。"""
    page = """<main><button role=menuitem onclick="openArea()">货架管理</button></main>
        <script>
        const main=document.querySelector('main');
        function openArea(){
            sessionStorage.clicks=Number(sessionStorage.clicks||0)+1;
            %s
        }</script>""" % script
    return website({"/": (500, {}, page), "/racks": (200, {}, EDITOR), **extra})


def enter(session, url, *, secure=True):
    """沿可见菜单进入，登录后和初次测试使用同一只读规则。"""
    opening = session.start(url, testing=True)
    if secure:
        session.export_state()
    return session.action("click", ref=ref(opening, "货架管理"))


def assert_original(worker, observation):
    """从真实表单核对值，同时核实发往模型的快照没有泄露原值。"""
    assert observation["render"]["state"] == "ready" and "货架位置" in observation["snapshot"]
    assert worker._active().get_by_label("货架位置").input_value() == "B-12"
    assert "B-12" not in observation["snapshot"]


def shell(path="/racks", extra=""):
    """用前端路由、长清理计时器和失败的数据读取模拟未挂载的主面板。"""
    return f"""
        history.pushState(null,'','{path}');
        main.innerHTML='<h1>货架</h1><div class=loading>加载中</div>';
        setTimeout(()=>{{}},45000);
        fetch('/catalog').catch(()=>{{}});
        {extra}"""


@pytest.mark.parametrize("empty", [False, True])
def test_partial_menu_with_a_failed_get_is_read_once(empty):
    """加载页或尚无值的全新编辑区遇到读取故障，在同一地址仅补读一次，并且不再点击菜单。"""
    markup = """main.innerHTML='<form><label>货架位置<input></label></form>';
        main.querySelector('input').focus();""" if empty else ""
    with menu_site(shell(extra=markup), **{"/catalog": (503, {}, "unavailable")}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        pending = enter(worker, site)
        assert pending.get("action_pending")
        result = worker.dispatch("wait_for_render", {})
        assert_original(worker, result)
        assert result["menu_retry"] == "HTTP 503"
        assert not worker.unfinished_action and not worker.observe().get("menu_retry")
        assert worker._active().evaluate("sessionStorage.clicks") == "1"
        assert visits.count(("GET", "/racks")) == visits.count(("GET", "/catalog")) == 1
        assert all(method == "GET" for method, _ in visits)


@pytest.mark.parametrize("secure", [False, True])
def test_browser_fallback_document_disconnect(secure):
    """前端自行退回整页打开后连接超时，原标签的同源 GET 可重读。没有前端操作重放。"""
    with menu_site("location.assign('/racks')") as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        default = worker._read_route
        urls = []

        def interrupt(route):
            """断开第一个导航请求。第二次请求必须仍为同一个只读路径。"""
            req = route.request
            if req.url == site + "/racks" and req.is_navigation_request():
                urls.append(req.method)
                if len(urls) == 1:
                    return route.abort("timedout")
            return default(route)

        worker._read_route = interrupt
        result = enter(worker, site, secure=secure)
        if result["render"]["state"] == "loading":
            result = worker.dispatch("wait_for_render", {})
        assert_original(worker, result)
        assert result["menu_retry"] == "ERR_TIMED_OUT"
        assert urls == ["GET", "GET"] and visits.count(("GET", "/racks")) == 1
        assert worker._active().evaluate("sessionStorage.clicks") == "1"


@pytest.mark.parametrize(("path", "extra", "status"), [
    ("/", "", 503), ("/racks?source=private", "", 503), ("/racks#edit", "", 503),
    ("/logout", "", 503), ("/racks", "", 403), ("/racks", "", 401),
    ("/racks", "document.cookie='user=another;path=/'", 503),
    ("/racks", "main.innerHTML='<form><input type=password></form>'", 503),
    ("/racks", "main.innerHTML='<form><input value=existing></form>'", 503),
    ("/racks", "setTimeout(()=>{},8000)", 503),
])
def test_failed_get_does_not_override_stop_conditions(path, extra, status):
    """地址不可直读、身份变化、已出现数据或短工作仍在进行时，始终保留原页面。"""
    with menu_site(shell(path, extra), **{"/catalog": (status, {}, "")}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        enter(worker, site)
        result = worker.dispatch("wait_for_render", {})
        assert not result.get("menu_retry") and worker._active().url == site + path
        assert worker._active().evaluate("sessionStorage.clicks") == "1"
        assert [k for k in visits if k[1] != "/favicon.ico"] == [("GET", "/"), ("GET", "/catalog")]


def test_unrelated_error_cannot_interrupt_another_read():
    """旁路故障发生时主记录仍在读取。等待成功后应交还原表单，绝不能误重载或丢弃用户输入。"""
    running, release = Event(), Event()

    def delayed():
        """待观察过加载页再释放表单响应。"""
        running.set()
        release.wait(8)
        return 200, {}, EDITOR

    script = shell(extra="fetch('/detail').then(r=>r.text()).then(html=>main.outerHTML=html)")
    with menu_site(script, **{"/catalog": (500, {}, ""), "/detail": delayed}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        try:
            enter(worker, site)
            assert running.is_set() and worker.action("observe").get("action_pending")
        finally:
            release.set()
        ready = worker.dispatch("wait_for_render", {})
        assert_original(worker, ready)
        assert not ready.get("menu_retry")
        assert ("GET", "/racks") not in visits


@pytest.mark.parametrize("intent", ["cleared", "clicked"])
def test_user_cleared_form_never_reloads(intent):
    """用户手动点击或先录入再清空，看似也为空，但都必须保留用户正在处理的表单。"""
    script = shell(extra="""main.innerHTML='<form><label>货架位置<input></label></form>';""")
    with menu_site(script, **{"/catalog": (502, {}, "")}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        assert enter(worker, site).get("action_pending")
        field = worker._active().get_by_label("货架位置")
        if intent == "cleared":
            field.fill("C-09")
            field.fill("")
        else:
            field.click()
        field.blur()
        assert not worker.dispatch("wait_for_render", {}).get("menu_retry")
        assert not field.input_value() and ("GET", "/racks") not in visits


@pytest.mark.parametrize("destination", ["/racks", "/racks?key=hidden", "/logout"])
def test_disconnect_obeys_address_and_attempt_limit(destination):
    """再次断线时不可第三次访问。带参数或高影响操作地址第一次中断就停止。"""
    with menu_site(f"location.assign('{destination}')") as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        default = worker._read_route
        attempts = []

        def disconnect(route):
            """拦住每次菜单目标文档请求，记录动作次数，不把地址放进异常说明。"""
            if route.request.url == site + destination:
                attempts.append(route.request.method)
                return route.abort("timedout")
            return default(route)

        worker._read_route = disconnect
        with pytest.raises(BrowserTaskError) as stopped:
            enter(worker, site)
        assert "hidden" not in str(stopped.value)
        if destination == "/racks":
            assert "只读重进一次" in str(stopped.value)
            assert attempts == ["GET", "GET"]
        else:
            assert attempts == ["GET"]
        assert ("GET", destination) not in visits


@pytest.mark.parametrize(("path", "status", "markup", "expected"), [
    ("/workspace", 500, "", True),
    ("/workspace", 500, "<div class=loading>加载中</div>", True),
    ("/workspace", 500, "<p>已有受保护内容</p>", False),
    ("/workspace", 500, "<input type=password>", False),
    ("/workspace", 500, "<input value=existing>", False),
    ("/login", 500, "", False),
    ("/workspace?secret=hidden", 500, "", False),
    ("/workspace", 403, "", False),
])
def test_entry_recovers_only_an_empty_failed_app(path, status, markup, expected):
    """异常脚本入口一直空白时允许补读。已有控件、隐私参数、登录和权限拒绝均不允许。"""
    opened = []

    def workspace():
        """模拟脚本加载失败，第二次同路径 GET 才返回可用页面。"""
        opened.append(True)
        if len(opened) == 1:
            return status, {}, f"<main>{markup}</main><script src=/app.js></script>"
        return 200, {}, EDITOR

    with website({path: workspace, "/app.js": (503, {}, "")}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        worker.start(site + path, testing=True)
        result = worker.observe(wait_seconds=.2)
        if expected:
            assert_original(worker, result)
            assert result["entry_reopen"] == "HTTP 503"
        else:
            assert not result.get("entry_reopen")
        assert visits.count(("GET", path)) == 1 + expected
        assert all(method == "GET" for method, _ in visits)


def test_slow_browser_fallback_after_login():
    """登录后的菜单退回整页打开时，真实的慢文档仍可正常加载，不能误报丢失标签或重放菜单。"""
    def slow_response():
        """模拟浏览器能够成功获取但耗时超过旧路由器 6.5 秒预算的主文档。"""
        sleep(7.5)
        return 200, {}, EDITOR

    script = "location.assign('/slow-panel')"
    with menu_site(script, **{"/slow-panel": slow_response}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        arrived = enter(worker, site)
        for _ in range(16):
            if arrived["render"]["state"] == "ready":
                break
            arrived = worker.dispatch("wait_for_render", {})
        assert_original(worker, arrived)
        assert visits.count(("GET", "/slow-panel")) == 1
        assert worker._active().evaluate("sessionStorage.clicks") == "1"


def test_previous_workbench_read_finishes_before_menu_identity():
    """工作台晚到的用量回填应在菜单读取前结束。不能靠忽略登录记录的数字字段解决。"""
    def usage():
        """首页菜单可见后，工作台仍在给当前登录记录补充统计数字。"""
        sleep(.65)
        return 200, {"Content-Type": "application/json"}, '{"minutes":9}'

    setup = """<script>
        localStorage.login=JSON.stringify({id:19});
        fetch('/usage').then(r=>r.json()).then(data=>{
          localStorage.login=JSON.stringify({id:19,...data});
        });
    </script>"""
    page = """<main><button role=menuitem onclick="openArea()">货架管理</button></main>
        <script>const main=document.querySelector("main");
            function openArea(){sessionStorage.atClick=localStorage.login;
        """ + shell() + "}</script>" + setup
    routes = {"/": (500, {}, page), "/racks": (200, {}, EDITOR), "/catalog": (503, {}, ""), "/usage": usage}
    with website(routes) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        assert enter(worker, site).get("action_pending")
        arrived = worker.dispatch("wait_for_render", {})
        assert_original(worker, arrived)
        assert worker._active().evaluate("JSON.parse(sessionStorage.atClick)") == {"id": 19, "minutes": 9}
        assert visits.count(("GET", "/racks")) == visits.count(("GET", "/usage")) == 1


def test_prior_request_failure_does_not_belong_to_new_panel():
    """进入菜单后工作台旧脚本返回 503，不能把这次失败归给新面板或抢先刷新新页面。"""
    requested, release = Event(), Event()

    def asset():
        """脚本从工作台加载，在菜单点击后才到达浏览器。"""
        requested.set()
        release.wait(10)
        return 503, {"Content-Type": "application/javascript"}, ""

    html = """<main><button role=menuitem onclick="change()">货架管理</button></main>
        <script>function change(){
          history.pushState(null,'','/racks');
          document.querySelector('main').innerHTML='<div class=loading>加载中</div>';
          setTimeout(()=>{},45000);
        }</script>"""
    routes = {"/": (200, {}, html), "/legacy.js": asset, "/racks": (200, {}, EDITOR)}
    with website(routes) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        first = worker.start(site, testing=True)
        page = worker._active()
        page.evaluate("()=>{const el=document.createElement('script');el.src='/legacy.js';document.head.append(el)}")
        try:
            page.wait_for_function("()=>document.scripts.length===2").dispose()
            with page.expect_response("**/legacy.js"):
                worker.action("click", ref=ref(first, "货架管理"))
                assert requested.is_set()
                release.set()
        finally:
            release.set()
        assert not worker.dispatch("wait_for_render", {}).get("menu_retry")
        assert ("GET", "/racks") not in visits


@pytest.mark.parametrize("code", [200, 500])
def test_long_empty_shell_needs_both_status_and_elapsed_time(code):
    """没有明确资源失败时，仅长时间空置的异常脚本页可补读。普通慢页面按既有预算等待。"""
    script = shell().replace("fetch('/catalog').catch(()=>{});", "")
    html = """<main><button role=menuitem onclick="change()">货架管理</button></main>
        <script>const main=document.querySelector("main");function change(){""" + script + "}</script>"
    with website({"/": (code, {}, html), "/racks": (200, {}, EDITOR)}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        assert enter(worker, site)["render"]["state"] == "loading"
        assert not worker.observe().get("menu_retry")
        worker.navigation_read.started -= 26
        result = worker.observe()
        if code == 500:
            assert_original(worker, result)
            assert result["menu_retry"] == "主区持续未加载"
        else:
            assert result["render"]["state"] == "loading"
        assert visits.count(("GET", "/racks")) == int(code == 500)
