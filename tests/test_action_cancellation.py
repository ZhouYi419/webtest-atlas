"""用合成站点核对跨轮取消计时器与仍在途的真实请求。"""

from contextlib import ExitStack
from threading import Event

import pytest

from test_agent_browser import ref
from test_landing import website
from webtest_atlas import agent_browser as browser


pytestmark = pytest.mark.browser


@pytest.fixture(autouse=True)
def short_observation(monkeypatch):
    """缩短首轮观察预算，让站点在动作返回后才取消计时器。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_OBSERVE_RENDER_SECONDS", .2)
    monkeypatch.setattr(browser, "_WAIT_RENDER_SECONDS", 1.5)


def test_hover_timer_cancelled_after_first_observation():
    """悬停后只跟踪本次的两个定时器。最后一个取消即可继续，不等待后来的后台计时器。"""
    markup = """<main><button onpointerover="openMenu()">头像</button><p id="menu"></p></main>
        <script>
        const apis = [setTimeout, clearTimeout, fetch, XMLHttpRequest.prototype.send]
        let first, second, calls = 0
        function openMenu() {
            calls++
            document.getElementById('menu').textContent = '资料菜单已展开'
            first = setTimeout(() => {}, 120000)
            second = setTimeout(() => {}, 120000)
        }
        </script>"""
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as resources:
        session = browser._Session(resources)
        initial = session.start(site, testing=True)
        pending = session.action("hover", ref=ref(initial, "头像"))
        assert pending["action_pending"] and pending["render"]["signal"] == "action_pending"
        page = session._active()
        page.evaluate("window.unrelated = setTimeout(() => {}, 120000); clearTimeout(first)")
        assert session.action("observe").get("action_pending")
        page.evaluate("clearTimeout(second)")
        ready = session.dispatch("wait_for_render", {})
        assert not ready.get("action_pending") and ready["render"]["state"] == "ready"
        assert "资料菜单已展开" in ready["snapshot"] and page.evaluate("calls") == 1
        assert page.evaluate("[setTimeout, clearTimeout, fetch, XMLHttpRequest.prototype.send].every((v,i)=>v===apis[i])")
        page.evaluate("clearTimeout(unrelated)")
        assert visits.count(("GET", "/")) == 1


@pytest.mark.parametrize("trigger", ["hover", "click"])
def test_new_menu_and_loaded_editor_do_not_wait_for_cleanup_timers(trigger):
    """悬停或点击打开菜单时，等可操作的菜单和编辑器，不能等到它们自动关闭或替站点取消清理。"""
    markup = """<main>
        <button id="opener" aria-haspopup="menu" aria-expanded="false">项目</button>
        <div role="menu" hidden><button role="menuitem">编辑排期</button></div>
        <template><form><label>项目名<input value="春季活动"></label><button>保存</button></form></template>
        </main><script>
        const hooks=[setTimeout,clearTimeout,fetch,XMLHttpRequest.prototype.send], timers=[];
        const menu=document.querySelector('[role=menu]');
        const cleanup=()=>timers.push(setTimeout(()=>menu.hidden=true, 45000));
        const openerButton=document.querySelector('#opener');
        openerButton.$event=()=>{menu.hidden=false;cleanup()};
        menu.firstElementChild.onclick=()=>{
            menu.hidden=true;
            history.pushState({}, '', '/calendar');
            document.querySelector('main').append(document.querySelector('template').content.cloneNode(true));
            cleanup();
        };
        </script>""".replace("$event", "onpointerover" if trigger == "hover" else "onclick")
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as resources:
        session = browser._Session(resources)
        initial = session.start(site, testing=True)
        opened = session.action(trigger, ref=ref(initial, "项目"))
        assert not opened.get("action_pending") and "编辑排期" in opened["snapshot"]
        loaded = session.action("click", ref=ref(opened, "编辑排期"))
        assert not loaded.get("action_pending") and "项目名" in loaded["snapshot"]
        page = session._active()
        assert page.url == site + "/calendar" and page.evaluate("timers.length") == 2
        assert page.evaluate("[setTimeout,clearTimeout,fetch,XMLHttpRequest.prototype.send].every((v,i)=>v===hooks[i])")
        assert all(method == "GET" for method, _ in visits)


@pytest.mark.parametrize("trigger", ["aria-haspopup=dialog", "role=tab", "role=menuitem"])
def test_open_same_page_editor_while_long_cleanup_is_scheduled(trigger):
    """同址弹窗或选项卡已出现真实回填控件时，无需等待关窗计时器。"""
    panel = 'role="tabpanel"' if trigger == "role=tab" else 'role="dialog"'
    markup = f"""<main><button {trigger} onclick="openPanel()">编辑仓位</button>
        <section {panel} hidden><form><label>储区<select><option selected value="A">常温</option></select></label>
        <button>保存</button></form></section></main>
        <script>
            const clear=clearTimeout,panel=document.querySelector('section');
            let opened=0;
            function openPanel(){{opened++;panel.hidden=false;setTimeout(()=>panel.hidden=true, 45000)}}
        </script>"""
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as resources:
        session = browser._Session(resources)
        initial = session.start(site, testing=True)
        loaded = session.action("click", ref=ref(initial, "编辑仓位"))
        assert not loaded.get("action_pending") and "储区" in loaded["snapshot"]
        assert session._active().evaluate("clear===clearTimeout && opened===1 && !panel.hidden")
        assert all(method == "GET" for method, _ in visits)


def test_editor_waits_for_new_fields_and_short_work():
    """同页已有表单无法证明弹窗已经打开。打开后仍有短定时器时也不能提前交还控制权。"""
    markup = """<main><button aria-haspopup="dialog" onclick="openPanel()">编辑位置</button>
        <form><label>原有内容<input value="old"></label></form>
        <dialog><form><label>位置<input value="new"></label></form></dialog></main>
        <script>
        const panel=document.querySelector("dialog");
        let shortWork;
        function openPanel(){
            shortWork=setTimeout(()=>{},12000);
            setTimeout(()=>panel.close(),45000);
        }</script>"""
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as resources:
        session = browser._Session(resources)
        initial = session.start(site, testing=True)
        pending = session.action("click", ref=ref(initial, "编辑位置"))
        assert pending["action_pending"]
        page = session._active()
        page.evaluate("panel.showModal()")
        assert session.action("observe")["action_pending"]
        page.evaluate("clearTimeout(shortWork)")
        ready = session.dispatch("wait_for_render", {})
        assert not ready.get("action_pending") and "位置" in ready["snapshot"]
        assert all(method == "GET" for method, _ in visits)


def test_menu_with_unfinished_request_keeps_waiting():
    """即便已出现新菜单和长计时器，真实在途请求仍然阻止下一次点击，完成后无需空等。"""
    started, finish = Event(), Event()

    def delayed():
        """由测试显式释放首个菜单请求，确保观察时响应还未到达。"""
        started.set()
        finish.wait(10)
        return 200, {}, "ok"

    html = """<button onpointerover="showMenu()">操作</button>
        <div role="menu" hidden><button role="menuitem" onclick="clicks++">记录</button></div>
        <script>
        const clear=clearTimeout;
        let clicks=0;
        function showMenu(){
            document.querySelector('[role=menu]').hidden=false;
            setTimeout(()=>{},45000);
            fetch('/check');
        }</script>"""
    with website({"/": (200, {}, html), "/check": delayed}) as (site, visits), ExitStack() as resources:
        session = browser._Session(resources)
        initial = session.start(site, testing=True)
        try:
            pending = session.action("hover", ref=ref(initial, "操作"))
            assert pending["action_pending"] and started.is_set()
            assert session.action("click", ref=ref(pending, "记录"))["action_pending"]
        finally:
            finish.set()
        ready = session.dispatch("wait_for_render", {})
        assert not ready.get("action_pending") and "记录" in ready["snapshot"]
        assert session._active().evaluate("clicks===0 && clearTimeout===clear")
        assert visits.count(("GET", "/check")) == 1


def test_editor_navigation_cannot_submit_or_change_account():
    """编辑弹窗可以打开，修改密码、保存或伪装成编辑的真实提交在普通操作中仍被拒绝。"""
    markup = """<main>
        <button aria-haspopup=dialog onclick="panel.showModal()">修改排期</button>
        <div role=menu>
            <button role=menuitem onclick="danger()">修改密码</button>
            <button role=menuitem onclick="danger()">编辑并保存</button>
            <button role=menuitem onclick="danger()">编辑权限</button>
            <button role=menuitem onclick="fetch('/api',{method:'POST'})">编辑记录</button>
        </div>
        <dialog id=panel><form><label>标题<input value="公开示例"></label>
            <button type=submit role=menuitem onclick="danger()">编辑标题</button></form></dialog>
        </main><script>let clicks=0;function danger(){clicks++}</script>"""
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as resources:
        session = browser._Session(resources)
        view = session.start(site, testing=True)
        for label in ["修改密码", "编辑并保存", "编辑权限", "编辑记录"]:
            with pytest.raises(browser.ControlDenied):
                session.action("click", ref=ref(view, label))
            view = session.action("observe")
        panel = session.action("click", ref=ref(view, "修改排期"))
        assert "标题" in panel["snapshot"]
        with pytest.raises(browser.ControlDenied):
            session.action("click", ref=ref(panel, "编辑标题"))
        assert session._active().evaluate("clicks") == 0
        assert all(method == "GET" for method, _ in visits)


@pytest.mark.parametrize("request_js", [
    "fetch('/fresh', {method:'POST'}).then(r => r.text()).then(show)",
    "const req = new XMLHttpRequest(); req.open('POST','/fresh'); req.onload = () => show(req.responseText); req.send()",
], ids=["fetch", "xhr"])
def test_cancelling_timer_still_waits_for_original_response(request_js):
    """取消定时器后仍有查询未回，重复点击不得再次提交，服务端放行后才可使用新内容。"""
    started, release = Event(), Event()

    def reply():
        """由断言完成时机决定返回，排除网速对在途分支的影响。"""
        started.set()
        assert release.wait(20)
        return 200, {}, "本次结果"

    markup = """<main><button onclick="query()">查询</button><p id="out">上次结果</p></main>
        <script>
        const apis = [setTimeout, clearTimeout, fetch, XMLHttpRequest.prototype.send]
        let timer, calls = 0
        function show(text) { document.getElementById('out').textContent = text }
        function query() {
            calls++
            timer = setTimeout(() => {}, 120000)
            """ + request_js + """
        }
        </script>"""
    with website({"/": (200, {}, markup), "/fresh": reply}) as (site, visits), ExitStack() as resources:
        session = browser._Session(resources)
        initial = session.start(site, testing=True)
        page = session._active()
        try:
            pending = session.action("click", ref=ref(initial, "查询"))
            assert pending["action_pending"] and started.is_set()
            page.evaluate("clearTimeout(timer)")
            assert page.evaluate("clearTimeout === apis[1]")
            still_waiting = session.action("click", ref=ref(pending, "查询"))
            assert still_waiting["action_pending"] and "本次结果" not in still_waiting["snapshot"]
        finally:
            release.set()
        ready = session.dispatch("wait_for_render", {})
        assert "本次结果" in ready["snapshot"] and not ready.get("action_pending")
        assert page.evaluate("calls") == visits.count(("POST", "/fresh")) == 1
        assert page.evaluate("[setTimeout, clearTimeout, fetch, XMLHttpRequest.prototype.send].every((v,i)=>v===apis[i])")
