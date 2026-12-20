"""菜单切换独立业务路径后，直接重读资料页，独立核对真实保存、恢复和拒绝边界。"""

import socket
import time
from contextlib import ExitStack

import pytest

from examples.functional_site import ORIGINAL, SCRIPT, STYLE, Handler, functional_site
from test_functional_actions import page_case
from test_functional_flow import approve, propose
from test_landing import website
from test_query_testing import running_test
from webtest_atlas import functional_state
from webtest_atlas.agent_browser import BrowserTaskError, _Session
from webtest_atlas.functional_browser import execute, snapshot
from webtest_atlas.functional_plan import design_cases
from webtest_atlas.query_report import _action


@pytest.mark.browser
@pytest.mark.parametrize(("path", "failure", "retry"), [
    ("", "connectionreset", True), ("/board", "timedout", True),
    ("/board?token=private-value", "connectionreset", False), ("/save", "timedout", False),
    ("/board", "connectionrefused", False), ("/board", "blockedbyclient", False),
])
def test_only_unanswered_safe_entry_retries_once(monkeypatch, path, failure, retry):
    """模拟浏览器报告的真实连接错误。查询参数、写操作地址、明确拒绝时均不得重新访问。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    with website({path or "/": (200, {}, "<main>可用记录</main>")}) as (url, visits), ExitStack() as stack:
        worker = _Session(stack)
        normal = worker._read_route
        attempts = []

        def interrupt(route):
            """第一次在 Chromium 网络层终止连接，后续若允许重读才交给真实服务。"""
            if route.request.is_navigation_request():
                attempts.append(route.request.method)
                if len(attempts) == 1:
                    return route.abort(failure)
            return normal(route)

        monkeypatch.setattr(worker, "_read_route", interrupt)
        if retry:
            result = worker.start(url + path, testing=True)
            assert "可用记录" in result["snapshot"] and "ERR_" in result["entry_retry"]
            assert attempts == ["GET", "GET"] and visits.count(("GET", path or "/")) == 1
            msg = f"已打开入口，首次{result['entry_retry']}，只读重试一次。"
            assert "只读重试一次" in _action(msg)
        else:
            with pytest.raises(BrowserTaskError, match="ERR_") as caught:
                worker.start(url + path, testing=True)
            assert "private-value" not in str(caught.value) and url not in str(caught.value)
            assert attempts == ["GET"] and not visits


@pytest.mark.browser
@pytest.mark.parametrize("redirect", [False, True])
def test_entry_does_not_retry_again_or_after_redirect(monkeypatch, redirect):
    """连续断开要报告两次失败，已收到跳转响应也不可重播入口。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    # 浏览器内部跟随 HTTP 跳转时不会再次进入相同的 Playwright 路由。让第二个本机端口真实拒绝连接。
    with socket.socket() as closed, ExitStack() as stack:
        closed.bind(("127.0.0.1", 0))
        target = f"http://127.0.0.1:{closed.getsockname()[1]}/board"
        url, visits = stack.enter_context(website({"/entry": (302, {"Location": target}, "")}))
        worker = _Session(stack)
        normal = worker._read_route
        attempts = []

        def disconnect(route):
            """只对主文档模拟断开，保留首个真实跳转的响应。"""
            if not route.request.is_navigation_request():
                return normal(route)
            attempts.append(route.request.url)
            if redirect and len(attempts) == 1:
                return normal(route)
            return route.abort("connectionreset" if len(attempts) == 1 else "timedout")

        monkeypatch.setattr(worker, "_read_route", disconnect)
        error = "ERR_CONNECTION_REFUSED" if redirect else "ERR_TIMED_OUT"
        with pytest.raises(BrowserTaskError, match=error) as caught:
            worker.start(url + "/entry", testing=True)
        reason = str(caught.value)
        assert url not in reason
        if redirect:
            assert visits == [("GET", "/entry")] and "只读重试" not in reason
        else:
            assert attempts == [url + "/entry"] * 2 and not visits
            assert "只读重试" in reason and "ERR_CONNECTION_RESET" in reason


@pytest.mark.browser
def test_disconnect_on_readback_does_not_repeat_save(monkeypatch):
    """保存到达以后第一次重进连接中断。仅补 GET，服务端只能收到一次修改和一次恢复。"""
    with page_case(monkeypatch, "product", fields=["单价"], checks=["edit"]) as (worker, site, spec):
        before = snapshot(worker, spec)
        case, = design_cases(before, spec)["scenarios"]
        interrupted = []

        def interrupt(route):
            """仅拦第一笔独立回读，在真实浏览器模拟已确认的无响应中断。"""
            interrupted.append((route.request.method, len(site.calls)))
            route.abort("connectionreset")

        worker._active().route("**/product", interrupt, times=1)
        result = execute(worker, spec, before, case, "11aabbcc")
        assert (result["verdict"], result["recovery"]) == ("passed", "restored"), result["actual"]
        assert interrupted == [("GET", 1)] and len(site.calls) == 2
        assert any("ERR_CONNECTION_RESET" in step for step in result["path"])
        assert site.state == ORIGINAL


def routed_profile(site, monkeypatch, fault, status):
    """工作台始终返回 500。模拟菜单仅首次可用，或路由只能经菜单进入，资料页按 status 和 fault 响应。"""
    original_get = Handler.do_GET
    reads = []

    def get(handler):
        """记录工作台和资料页的真实访问路径、此前提交次数和服务端当前值。"""
        if handler.path == "/panel-data" and fault == "interrupted":
            return handler.response(503, "暂不可用", "text/plain")
        if handler.path not in {"/workspace", "/profile"}:
            return original_get(handler)
        reads.append((handler.path, len(site.calls), site.state["alias"]))
        if handler.path == "/workspace":
            return handler.response(500, f"""<!doctype html><meta charset=utf-8><title>工作台</title>{STYLE}
                <main><p>当前工作空间</p>
                  <img alt="avatar" width=40 height=40 src="data:image/png;base64,{site.state['badge']}">
                  <div role=menuitem hidden><span role=img aria-label=user></span> 个人中心</div>
                  <template>{site.form('profile')}</template>
                </main>
                <script>
                document.cookie='account=first;path=/';
                const menu = document.querySelector('[role=menuitem]');
                document.querySelector('img').onmouseenter = () => menu.hidden = false;
                menu.onclick = () => {{
                  menu.hidden = true;
                  if ({int(len(reads) > 1 and fault != "menu")}) return;
                  history.pushState(null, '', '/profile');
                  if ({int(fault == "interrupted")}) {{
                    document.querySelector("main").innerHTML = "<div class=loading>加载中</div>";
                    setTimeout(()=>{{}},45000);
                    fetch('/panel-data');
                    return;
                  }}
                  const panel = document.querySelector('template').content.cloneNode(true);
                  document.querySelector('main').replaceChildren(panel);
                  {SCRIPT.replace('$FAULT', '""')}
                }};
                </script>""", "text/html")
        if fault == "transient" and len(reads) in {2, 4}:
            return handler.response(500, "<main>暂时无法加载内容</main>", "text/html")
        if fault == "menu":
            return handler.response(status, "<main>此路径没有独立文档</main>", "text/html")
        if fault == "new_account":
            return handler.response(status, "<script>document.cookie='account=second;path=/'</script>", "text/html")
        if fault == "expired":
            return handler.response(status, "<main>请重新登录</main>", "text/html")
        body = site.html("profile")
        if fault == "object":
            body = body.replace('data-user-id="MEM-42"', 'data-user-id="MEM-43"')
        if fault == "identity":
            body += "<script>document.cookie='account=second;path=/'</script>"
        if fault == "late" and len(reads) in {2, 3}:
            # 写前超过旧的十秒等待，保存后再模拟更慢的回填。控件出现时不能把空白当作实值。
            delay = 11000 if len(reads) == 2 else 17000
            body += f"""<script>
              const input = document.querySelector('[name=alias]');
              const pendingValue = input.value;
              input.value = '';
              setTimeout(() => input.value = pendingValue, {delay});
            </script>"""
        return handler.response(status, body, "text/html")

    monkeypatch.setattr(Handler, "do_GET", get)
    return reads


@pytest.mark.browser
def test_menu_get_recovery_continues_to_approval_edit_and_restore(tmp_path, monkeypatch):
    """模拟菜单已切页但面板数据失败。从正常入口恢复后仍须授权、独立核对保存并还原。"""
    with functional_site("document") as site:
        reads = routed_profile(site, monkeypatch, "interrupted", 500)
        with running_test(tmp_path, monkeypatch, site, path="/workspace") as (store, run, step):
            step("hover", "avatar")
            stalled = step("click", "user 个人中心")
            assert stalled["observation"]["render"]["state"] == "loading"
            arrived = step("observe")
            assert arrived["observation"]["render"]["state"] == "ready"
            assert [r[0] for r in reads] == ["/workspace", "/profile"]
            propose(store, run, step, "个人中心", fields=["昵称"], checks=["edit"])
            assert not site.calls
            approve(store, run)
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
            records = store.get(run)["steps"]
        assert [_action(row["detail"]) for row in records if "只读重进一次" in row["detail"]] == [
            "只读重进一次（HTTP 503）"]
        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
        assert [(method, path) for method, path, _ in site.calls] == [("POST", "/save")] * 2
        assert [r[0] for r in reads].count("/workspace") == 1
        assert ("/profile", 1, site.calls[0][2]["alias"]) in reads
        assert reads[-1] == ("/profile", 2, ORIGINAL["alias"]) and site.state == ORIGINAL


@pytest.mark.browser
@pytest.mark.parametrize(("fault", "status"), [
    ("normal", 200), ("normal", 500), ("object", 200), ("identity", 200), ("expired", 401),
    ("new_account", 404), ("object", 405), ("expired", 403), ("late", 500),
])
def test_reenter_record_path_before_replaying_menu(tmp_path, monkeypatch, fault, status):
    """优先重读独立路径并核对真实响应状态，换对象、换身份、失去权限均不重走工作台或写入。"""
    with functional_site("document") as site:
        reads = routed_profile(site, monkeypatch, fault, status)
        with running_test(tmp_path, monkeypatch, site, path="/workspace") as (store, run, step):
            step("hover", "avatar")
            step("click", "user 个人中心")
            propose(store, run, step, "个人中心", fields=["昵称"], checks=["edit"])
            approve(store, run)
            assert not site.calls and reads == [("/workspace", 0, ORIGINAL["alias"])]
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]

        assert reads[1:] and all(path == "/profile" for path, _, _ in reads[1:]), (case["actual"], reads)
        assert reads[1] == ("/profile", 0, ORIGINAL["alias"])
        assert site.state == ORIGINAL
        if fault not in {"normal", "late"}:
            assert not site.calls and (case["verdict"], case["recovery"]) == ("blocked", "untouched"), case
            reason = {"object": "对象", "identity": "身份", "expired": "登录", "new_account": "身份"}[fault]
            assert reason in case["actual"], case["actual"]
            return
        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
        assert case["document_status"] == status
        assert [(method, path) for method, path, _ in site.calls] == [("POST", "/save")] * 2
        changed, restored = (data["alias"] for _, _, data in site.calls)
        assert changed != ORIGINAL["alias"] == restored
        assert ("/profile", 1, changed) in reads and reads[-1] == ("/profile", 2, restored)


@pytest.mark.browser
@pytest.mark.parametrize("status", [404, 405])
def test_frontend_only_path_reuses_original_menu(tmp_path, monkeypatch, status):
    """只有前端路由可访问时，写前尝试一次独立地址，之后经原菜单保存、独立读取并恢复。"""
    with functional_site("document") as site:
        reads = routed_profile(site, monkeypatch, "menu", status)
        with running_test(tmp_path, monkeypatch, site, path="/workspace") as (store, run, step):
            step("hover", "avatar")
            step("click", "user 个人中心")
            propose(store, run, step, "个人中心", fields=["昵称"], checks=["edit"])
            approve(store, run)
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]

        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
        assert any(f"HTTP {status}，改用原菜单" in action for action in case["path"])
        assert [(path, count) for path, count, _ in reads] == [
            ("/workspace", 0), ("/profile", 0), ("/workspace", 0),
            ("/workspace", 1), ("/workspace", 1), ("/workspace", 2)]
        assert len(site.calls) == 2 and site.state == ORIGINAL
        assert reads[3][2] != ORIGINAL["alias"] == reads[-1][2]


@pytest.mark.browser
@pytest.mark.parametrize("status", [200, 500])
def test_slow_script_keeps_the_same_read(monkeypatch, status):
    """首段等待耗尽时文档仍在取脚本。保留原连接，等同一份资料出现，不能重新发起请求。"""
    with page_case(monkeypatch, "profile") as (worker, site, spec):
        before = snapshot(worker, spec)
        original_get = Handler.do_GET
        visits = []

        def slow_get(handler):
            """推迟负责挂载原表单的脚本，观察第二段时间内是否还保留第一次回读。"""
            if handler.path == "/slow.js":
                visits.append(handler.path)
                time.sleep(1.4)
                return handler.response(200, "window.ready=true", "application/javascript")
            if handler.path == "/profile":
                visits.append(handler.path)
                return handler.response(status, "<script src=/slow.js></script>" + site.html("profile"), "text/html")
            return original_get(handler)

        monkeypatch.setattr(Handler, "do_GET", slow_get)
        monkeypatch.setattr(functional_state, "_PANEL_SECONDS", 1)
        fresh = snapshot(worker, spec, previous=before, reload=True)
        functional_state.assert_original(before, fresh)
        assert fresh["document_status"] == status and visits == ["/profile", "/slow.js"]
        assert not site.calls


@pytest.mark.browser
def test_transient_empty_page_only_reloads_get(tmp_path, monkeypatch):
    """写前和保存后的首份文档均无表单，只重复安全 GET，服务端只收到一次修改和一次恢复。"""
    with functional_site("document") as site:
        reads = routed_profile(site, monkeypatch, "transient", 200)
        with running_test(tmp_path, monkeypatch, site, path="/workspace") as (store, run, step):
            step("hover", "avatar")
            step("click", "user 个人中心")
            propose(store, run, step, "个人中心", fields=["昵称"], checks=["edit"])
            approve(store, run)
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]

        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
        assert [count for _, count, _ in reads] == [0, 0, 0, 1, 1, 1, 2]
        assert all(path == "/profile" for path, _, _ in reads[1:])
        assert [(method, path) for method, path, _ in site.calls] == [("POST", "/save")] * 2
        assert site.state == ORIGINAL
        retried = [action for action in case["path"] if "重读原地址" in action]
        assert retried == [phase + "直达主文档 HTTP 500，未出现表单，重读原地址，主文档 HTTP 200"
                           for phase in ("写入前", "操作后")]


@pytest.mark.browser
@pytest.mark.parametrize("code", [302, 307])
def test_reentry_never_follows_another_origin(tmp_path, monkeypatch, code):
    """新文档返回重定向时，先在原窗口拒绝跟随，其他站点连一次 GET 都不应收到。"""
    with website({"/unrelated": (200, {}, "其他站点")}) as (other, requests):
        hits = []

        def editor():
            """首读是合法表单，重进同一地址才改为外站跳转。"""
            hits.append(True)
            if len(hits) > 1:
                return code, {"Location": other + "/unrelated"}, ""
            return 200, {}, '<form><label>标签<input name="tag" value="test"></label><button>保存</button></form>'

        with website({"/editor": editor}) as (url, visits):
            with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
                propose(store, run, step, "标签", checks=["edit"])
                approve(store, run)
                step("check_test")
                case, = step("finish_tests")["test"]["cases"]
        assert not requests and len(hits) == 2 and not any(method == "POST" for method, _ in visits)
        assert case["verdict"] == "blocked" and "跳转" in case["actual"], case["actual"]
