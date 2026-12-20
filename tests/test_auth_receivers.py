"""独立认证服务的本地回归，所有请求都在回环端口之间完成。"""

from contextlib import ExitStack, closing
import secrets
import sqlite3

import pytest

from test_agent_browser import ref
from test_browser_controls import FIELDS
from test_landing import website
from webtest_atlas.agent_browser import _Session
from webtest_atlas.agent_transport import ControlDenied
from webtest_atlas.auth_receivers import configure, permits


def registration(tmp_path, source, receiver, purpose="login"):
    """仿照真实登录运行保存最小范围，只依赖部署与表单来源。"""
    db = tmp_path / "test.sqlite3"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE browser_tasks(run_id TEXT,deployment_id TEXT,login_origin TEXT)")
        conn.execute("INSERT INTO browser_tasks VALUES ('r','dep',?)", (source,))
        conn.commit()
    configure(db, "r", receiver, purpose)
    return db, (str(db.with_suffix(".auth.json")), "dep")


def test_exact_scope_and_revocation(tmp_path):
    """独立域名可以登记，邻近域名、不同端口、部署、用途和失效配置均不生效。"""
    source, target = "https://web.example.org", "https://identity.example.net:8443"
    db, scope = registration(tmp_path, source, target)
    assert permits(scope, source, target, "login")
    assert not permits((scope[0], "other"), source, target, "login")
    assert not permits(scope, source + ":8080", target, "login")
    assert not permits(scope, source, target[:-5], "login")
    assert not permits(scope, source, target, "issue")
    for invalid in ("https://*.example.net", "http://identity.example.net", "http://localhost",
                    "https://user@example.net", target + "/path", target + "?x", target + "#fragment"):
        with pytest.raises(ValueError):
            configure(db, "r", invalid, "login")
    configure(db, "r", target, "issue")
    configure(db, "r", target, "login", revoke=True)
    assert not permits(scope, source, target, "login") and permits(scope, source, target, "issue")
    db.with_suffix(".auth.json").write_text("{", encoding="utf-8")
    assert not permits(scope, source, target, "issue")


@pytest.mark.browser
@pytest.mark.parametrize("case", ["fetch", "native", "enter", "revoked", "redirect", "wrong_purpose", "write"])
def test_cross_origin_login(tmp_path, monkeypatch, case):
    """检查真实提交、登录后页面和接收次数，拒绝转发或借用另一种用途的权限。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    pages, api = {}, {}
    with website(pages) as (site, _), website(api) as (target, visits), website({}) as (third, forwarded), ExitStack() as stack:
        db, scope = registration(tmp_path, site, target, "issue" if case == "wrong_purpose" else "login")
        path = "/save" if case == "write" else "/session"
        if case in {"native", "enter"}:
            button = f'<button formaction="{target}/session" formmethod="post">进入</button>'
        else:
            button = f"""<button type=button onclick="fetch('{target}{path}',{{method:'POST',credentials:'include',
                body:new FormData(this.form)}}).then(r=>r.ok && location.assign('/private')).catch(()=>{{}})">进入</button>"""
        pages["/"] = (200, {}, f"<form>{FIELDS}{button}</form>")
        pages["/private"] = (200, {}, "<main>个人中心</main>")
        headers = {"Access-Control-Allow-Origin": site, "Access-Control-Allow-Credentials": "true",
                   "Set-Cookie": "fixture=verified; Path=/; HttpOnly"}
        api["/session"] = (200, headers, "ok")
        if case in {"native", "enter"}:
            api["/session"] = (303, {"Location": site + "/private", **headers}, "")
        if case == "redirect":
            api["/session"] = (307, {"Location": third + "/relay", **headers}, "")
        worker = _Session(stack)
        first = worker.start(site, login_method="password", explore=case != "revoked")
        fields = {"username_ref": ref(first, "用户名"), "password_ref": ref(first, "口令")}
        owner = worker.inspect(**fields)
        filled = worker.fill_private("synthetic", secrets.token_hex(12), owner, receiver_scope=scope, **fields)
        if case == "revoked":
            configure(db, "r", target, "login", revoke=True)
        if case == "enter":
            result = worker.action("press", ref(filled, "口令"), "Enter")
        else:
            result = worker.action("submit_login", ref(filled, "进入"))
        report = result["login_transport"]
        if case in {"revoked", "wrong_purpose", "write"}:
            assert report["state"] == ("blocked_write" if case == "write" else "blocked_origin")
            assert not visits
        elif case == "redirect":
            assert report["state"] == "blocked_redirect"
            assert visits == [("POST", "/session")]
        else:
            assert report["state"] == "response" and report["http_status"] in {200, 303}
            assert visits == [("POST", "/session")]
            assert "个人中心" in worker.observe()["snapshot"]
            assert any(c["name"] == "fixture" for c in worker.context.cookies())
        assert not forwarded


@pytest.mark.browser
def test_hover_and_consent_do_not_submit(tmp_path, monkeypatch):
    """协议链接、头像悬停和普通查询均不能借登录权限发 POST。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    pages = {}
    with website(pages) as (site, visited), website({}) as (api, outside), ExitStack() as stack:
        _, scope = registration(tmp_path, site, api)
        script = f"fetch('{api}/session',{{method:'POST'}}).catch(()=>{{}})"
        pages["/"] = (200, {}, f"""<form>{FIELDS}<label><span style="display:inline-block;width:20px">
            <input type=checkbox aria-label="同意" style="opacity:0"></span>同意<a href="/terms">用户协议</a>和<a href="/privacy">隐私政策</a>
            </label><button>登录</button></form>
            <button onpointerover="{script};setTimeout(()=>panel.hidden=false,40)">头像</button>
            <div hidden id=panel role=menuitem>个人中心</div><button onclick="{script}">查看</button>""")
        worker = _Session(stack)
        first = worker.start(site, login_method="password", explore=True)
        fields = {"username_ref": ref(first, "用户名"), "password_ref": ref(first, "口令")}
        owner = worker.inspect(**fields)
        filled = worker.fill_private("synthetic", secrets.token_hex(12), owner, receiver_scope=scope, **fields)
        checked = worker.action("click", ref(filled, "同意"))
        assert "[checked]" in checked["snapshot"] and "个人中心" not in checked["snapshot"]
        menu = worker.action("hover", ref(checked, "头像"))
        assert "个人中心" in menu["snapshot"]
        worker.action("click", ref(menu, "查看"))
        assert not outside and not any(path in ("/terms", "/privacy") for _, path in visited)


@pytest.mark.browser
@pytest.mark.parametrize("purpose", ["issue", "login"])
def test_distinct_issuer(tmp_path, monkeypatch, purpose):
    """同一个认证服务器已登记登录也不能代发验证码，发码权限同样不能用于登录。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    pages, api = {}, {}
    with website(pages) as (site, _), website(api) as (receiver, visits), ExitStack() as stack:
        _, scope = registration(tmp_path, site, receiver, purpose)
        pages["/"] = (200, {}, f"""<section><input autocomplete=username aria-label=Cuenta>
            <input autocomplete=one-time-code aria-label=Clave>
            <button onclick="fetch('{receiver}/issue',{{method:'POST'}}).catch(()=>{{}})">Enviar</button>
            <button onclick="fetch('{receiver}/session',{{method:'POST'}}).catch(()=>{{}})">Validar</button></section>""")
        api["/issue"] = (200, {"Access-Control-Allow-Origin": site}, "ok")
        worker = _Session(stack)
        first = worker.start(site, login_method="verification_code", explore=True)
        user = ref(first, "Cuenta")
        origin = worker.inspect(username_ref=user)
        filled = worker.fill_private("fixture-only", None, origin, receiver_scope=scope, username_ref=user)
        sent = worker.action("send_code", ref(filled, "Enviar"))
        if purpose == "login":
            assert sent["code_transport"]["state"] == "blocked_origin" and not visits
            return
        assert sent["code_transport"]["http_status"] == 200
        worker.inspect_code([ref(sent, "Clave")], "fixture", origin)
        worker.fill_code("fixture", "023419", origin)
        result = worker.action("click", ref(worker.observe(), "Validar"))
        assert result["login_transport"]["state"] == "blocked_origin"
        assert visits == [("POST", "/issue")]


@pytest.mark.browser
@pytest.mark.parametrize("status", [200, 503, None])
def test_late_login_response_is_observed_once(monkeypatch, status):
    """原登录超出单步观察窗口后再返回成功、失败或断连。只记录原请求一次，禁止借此继续发起 POST。"""
    from threading import Event
    from webtest_atlas import agent_browser

    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(agent_browser, "_OBSERVE_RENDER_SECONDS", .35)
    release = Event()

    def delayed():
        """在首次提交步骤结束后放行响应，不自动重定向或补发。"""
        release.wait(8)
        return (status, {}, "") if status else None

    markup = f"""<head><script></script></head><form onsubmit="return false">{FIELDS}
        <button type=button onclick="fetch('/session',{{method:'POST'}}).then(r=>{{
          if (r.ok) document.body.innerHTML='<aside><button>菜单</button></aside><main></main>'
        }}).catch(()=>null)">登录</button></form>"""
    with website({"/": (200, {}, markup), "/session": delayed}) as (source, visits), ExitStack() as stack:
        worker = _Session(stack)
        first = worker.start(source, login_method="password", explore=True, testing=True)
        fields = {"username_ref": ref(first, "用户名"), "password_ref": ref(first, "口令")}
        owner = worker.inspect(**fields)
        filled = worker.fill_private("synthetic", secrets.token_hex(12), owner, **fields)
        try:
            submitted = worker.action("submit_login", ref(filled, "登录"))
            assert submitted["login_transport"] == {"state": "pending"} and worker.login_posts is None
        finally:
            release.set()
        observed = worker.observe(wait_seconds=2)
        expected = {"state": "response", "http_status": status} if status else {"state": "failed"}
        assert observed["login_transport"] == expected
        assert (observed["render"]["signal"] == "navigation") == (status == 200)
        assert "login_transport" not in worker.observe()
        worker._active().evaluate("fetch('/extra',{method:'POST'}).catch(()=>null)")
        assert [path for method, path in visits if method == "POST"] == ["/session"]


@pytest.mark.browser
def test_login_navigation_does_not_prove_main_ready(tmp_path, monkeypatch):
    """登录后主区为空时侧栏仍能悬停。遮挡、登录框与目标页残留的相同侧栏都不能让主区提前就绪。"""
    from webtest_atlas import agent_browser
    from webtest_atlas.browser_tasks import render_feedback

    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(agent_browser, "_OBSERVE_RENDER_SECONDS", .6)
    pages, api = {}, {}
    with website(pages) as (source, requests), website(api) as (target, visits), ExitStack() as stack:
        _, scope = registration(tmp_path, source, target)
        pages["/"] = (200, {}, f'<form method=post action="{target}/session">{FIELDS}<button>进入</button></form>')
        shell = """<aside><img style="cursor:pointer;width:32px;height:32px" alt="我的菜单"
            onpointerover="document.querySelector('a').hidden=false"><a hidden href="/devices">设备管理</a></aside>
            <main></main><script>document.title='工作台'</script>"""
        pages["/app"] = (500, {}, shell)
        pages["/devices"] = (200, {}, shell)
        api["/session"] = (303, {"Location": source + "/app"}, "")
        worker = _Session(stack)
        first = worker.start(source, login_method="password", explore=True, testing=True)
        fields = {"username_ref": ref(first, "用户名"), "password_ref": ref(first, "口令")}
        owner = worker.inspect(**fields)
        filled = worker.fill_private("synthetic", secrets.token_hex(12), owner, receiver_scope=scope, **fields)
        dashboard = worker.action("submit_login", ref(filled, "进入"))
        assert dashboard["render"]["signal"] == "navigation", dashboard["render"]
        assert dashboard["render"]["http_status"] == 500 and "主区尚未出现" in render_feedback(dashboard)
        assert worker.submission_pending and not worker.business_origin
        page = worker._active()
        for overlay in ('<div style="position:fixed;inset:0;z-index:10"></div>', '<input type=password>'):
            page.evaluate("s=>document.body.insertAdjacentHTML('beforeend',s)", overlay)
            assert worker._render_signal(page)[0] == "main_pending"
            page.evaluate("document.body.lastElementChild.remove()")
        worker.export_state()
        menu = worker.action("hover", ref(worker.observe(), "我的菜单"))
        assert menu["render"]["signal"] == "navigation"
        target_page = worker.action("click", ref(menu, "设备管理"))
        assert target_page["render"]["signal"] == "main_pending"
        page.evaluate("document.querySelector('main').innerHTML='<input aria-label=设备>'")
        assert worker.observe()["render"]["signal"] == "interactive"
        assert visits == [("POST", "/session")] and requests.count(("GET", "/devices")) == 1


@pytest.mark.browser
def test_login_landing_can_render_after_http_error(tmp_path, monkeypatch):
    """认证成功进入带脚本的 500 空壳，等到菜单出现，核对前不能重开并重复登录。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    pages, api = {}, {}
    with website(pages) as (source, requests), website(api) as (target, visits), ExitStack() as stack:
        _, scope = registration(tmp_path, source, target)
        pages["/"] = (200, {}, f'<form method=post action="{target}/session">{FIELDS}<button>进入</button></form>')
        pages["/app"] = (500, {}, """<title>应用</title><main id=app></main><script>
           setTimeout(()=>app.innerHTML='<button onpointerover="menu.hidden=false">头像</button>' +
             '<a href="/home" id=menu hidden>个人中心</a>',300)</script>""")
        pages["/home"] = (200, {}, "<main>个人中心 · 我的订单</main>")
        api["/session"] = (303, {"Location": source + "/app"}, "")
        worker = _Session(stack)
        first = worker.start(source, login_method="password", explore=True)
        fields = {"username_ref": ref(first, "用户名"), "password_ref": ref(first, "口令")}
        owner = worker.inspect(**fields)
        filled = worker.fill_private("synthetic", secrets.token_hex(12), owner, receiver_scope=scope, **fields)
        dashboard = worker.action("submit_login", ref(filled, "进入"))
        assert dashboard["render"]["http_status"] == 500 and dashboard["render"]["signal"] == "interactive"
        with pytest.raises(ControlDenied, match="已提交登录"):
            worker.action("reopen_entry")
        menu = worker.action("hover", ref(dashboard, "头像"))
        profile = worker.action("click", ref(menu, "个人中心"))
        assert "我的订单" in profile["snapshot"]
        assert visits == [("POST", "/session")] and requests.count(("GET", "/")) == 1
        worker.export_state()
        assert worker.action("reopen_entry")["private_fields_visible"]


@pytest.mark.browser
@pytest.mark.parametrize("cross_site", [True, False])
def test_embedded_login_cannot_forward_post(tmp_path, monkeypatch, cross_site):
    """表单在独立站点的嵌入框内，按真实框架来源判定，登录后不能向第三方重放。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    portal, form, api = {}, {}, {}
    with website(portal) as (host, _), website(form) as (source, _), website(api) as (receiver, visits), \
            website({}) as (third, outside), ExitStack() as stack:
        _, scope = registration(tmp_path, source, receiver)
        portal["/"] = (200, {}, f'<iframe title="登录" src="{source}/"></iframe>')
        form["/"] = (200, {}, f"""<form>{FIELDS}<button type=button onclick="
            fetch('{receiver}/session',{{method:'POST'}}).catch(()=>{{}})">进入</button></form>""")
        api["/session"] = (308, {"Location": third + "/relay", "Access-Control-Allow-Origin": source}, "")
        worker = _Session(stack)
        portal_origin = host.replace("127.0.0.1", "localhost") if cross_site else host
        first = worker.start(portal_origin, login_method="password", explore=True)
        fields = {"username_ref": ref(first, "用户名"), "password_ref": ref(first, "口令")}
        owner = worker.inspect(**fields)
        assert owner == source
        filled = worker.fill_private("synthetic", secrets.token_hex(12), owner, receiver_scope=scope, **fields)
        result = worker.action("submit_login", ref(filled, "进入"))
        assert visits == [("POST", "/session")] and not outside
        assert result["login_transport"]["state"] == "blocked_redirect"
