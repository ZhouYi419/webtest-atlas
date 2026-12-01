"""通过真实 Chromium 和合成站的服务端会话核对登录、人工确认和请求范围。"""

import json
from dataclasses import replace
from threading import Thread
from time import sleep
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from playwright.sync_api import Page

from examples.demo_server import DEMO_ACCOUNT, DEMO_PASSWORD, DemoHandler, DemoServer
from webtest_atlas import login_browser
from webtest_atlas.browser import PageFailure
from webtest_atlas.login_browser import execute_login
from webtest_atlas.site_config import SiteConfig, demo_config


pytestmark = pytest.mark.browser


@pytest.fixture
def site(monkeypatch):
    """启动独立的合成站并记录登录次数，以内存中的会话快照隔离本机真实配置。"""
    posts = []
    received = DemoHandler.do_POST

    def count_post(handler):
        """仅记录提交路径，账号密码不进入路径计数。"""
        posts.append(handler.path)
        received(handler)

    monkeypatch.setattr(DemoHandler, "do_POST", count_post)
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    with DemoServer(("127.0.0.1", 0), "normal", 3600, DEMO_ACCOUNT, DEMO_PASSWORD) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        monkeypatch.setenv("WEBTEST_ATLAS_DEMO_PORT", str(server.server_port))
        state = {}
        profile = SimpleNamespace(config=demo_config(DEMO_ACCOUNT), username=DEMO_ACCOUNT,
                                  password=DEMO_PASSWORD, load_state=lambda: state.get("snapshot"),
                                  save_state=lambda value: state.update(snapshot=value))
        try:
            yield profile, server, posts
        finally:
            server.shutdown()
            thread.join()


def no_challenge():
    """没有开启挑战的用例不能进入人工等待状态。"""
    pytest.fail("意外触发人工验证")


def test_login_page_discovers_and_reuses_actual_destination(site, monkeypatch):
    """重新打开登录页后允许同源脚本慢于单次操作，核对实际落点并复用有效凭据。"""
    profile, _, posts = site
    destination = profile.config.protected_url
    profile.action_url = profile.config.login_url
    profile.config = replace(profile.config, protected_url=None, read_paths=())
    gets = []
    original_get = DemoHandler.do_GET
    monkeypatch.setattr(login_browser, "_ACTION_MS", 1500)

    def assets_and_form(handler):
        """登录页从同源脚本生成表单，确保认证时也能加载匿名发现时需要的资源。"""
        gets.append(handler.path)
        if handler.path == "/login":
            content_type = "text/html"
            body = b'<script src="/static/login.js?v=1"></script>'
        elif handler.path == "/static/login.js?v=1":
            sleep(1.8)
            content_type = "application/javascript"
            body = (b'setTimeout(() => document.body.insertAdjacentHTML("beforeend", \'<form method="post" action="/login">'
                    b'<input id="username" name="username"><input type="password" id="password" name="password">'
                    b'<button type="submit">Login</button></form>\'), 1800);')
        else:
            return original_get(handler)
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    monkeypatch.setattr(DemoHandler, "do_GET", assets_and_form)
    evidence = {}
    assert "首次登录" in execute_login(profile, no_challenge, evidence=evidence)
    assert evidence["checkpoint_url"] == destination and evidence["marker"] == "申请列表"
    assert posts == ["/login"] and "/static/login.js?v=1" in gets
    profile.config = replace(profile.config, protected_url=evidence["checkpoint_url"])
    assert "复用" in execute_login(profile, no_challenge, evidence={})
    assert posts == ["/login"]


def test_dynamic_checkpoint_rejects_publicly_identical_account(site, monkeypatch):
    """站点即使在提交后跳转成功，匿名也能看到该身份时仍然不能保存会话。"""
    profile, _, posts = site
    profile.action_url = profile.config.login_url
    profile.config = replace(profile.config, protected_url=None, read_paths=())
    original_get = DemoHandler.do_GET

    def public_account(handler):
        """登录后跳转的页面同时对匿名访问者展示同一合成账号。"""
        if handler.path == "/app":
            handler.page("公开资料", f'<span id="account">{DEMO_ACCOUNT}</span>')
        else:
            original_get(handler)

    monkeypatch.setattr(DemoHandler, "do_GET", public_account)
    with pytest.raises(PageFailure) as error:
        execute_login(profile, no_challenge, evidence={})
    assert error.value.code == "public_checkpoint" and posts == ["/login"] and profile.load_state() is None


@pytest.mark.parametrize("feedback,expected", [
    ("账号或密码错误。", "invalid_credentials"), ("验证码错误。", "checkpoint_missing"),
    ("密码已过期", "checkpoint_missing"),
])
def test_login_html_feedback_requires_explicit_password_rejection(site, monkeypatch, feedback, expected):
    """HTTP 200 的表单拒绝密码时可重试；验证码失败和密码到期保留为未确认结果。"""
    profile, _, _ = site
    profile.action_url = profile.config.login_url
    profile.config = replace(profile.config, protected_url=None, read_paths=(), invalid_selector="")
    submitted = []

    def reject_with_form(handler):
        """模拟后台保留登录页并在可见提示中告知此次提交结果。"""
        submitted.append(handler.path)
        handler.rfile.read(int(handler.headers["Content-Length"]))
        handler.page("登录", f'<p role="alert">{feedback}</p><form action="/login" method="post">'
                     '<input name="username"><input type="password" name="password"><button>登录</button></form>')

    monkeypatch.setattr(DemoHandler, "do_POST", reject_with_form)
    monkeypatch.setattr(login_browser, "_ACTION_MS", 1800)
    with pytest.raises(PageFailure) as error:
        execute_login(profile, no_challenge, evidence={})
    assert error.value.code == expected and submitted == ["/login"] and profile.load_state() is None


def test_changed_form_is_checked_again_before_filling(site, monkeypatch):
    """凭据卡打开期间若登录页变成注册页，浏览器回读表单后直接停止提交。"""
    profile, _, posts = site
    profile.action_url = profile.config.login_url
    profile.config = replace(profile.config, protected_url=None, read_paths=())

    def register(handler, invalid=False):
        """保留原接收地址，但将密码和按钮改成创建账号。"""
        handler.page("注册", '<form method="post" action="/login">'
                     '<input name="username"><input type="password" autocomplete="new-password">'
                     '<button type="submit">注册</button></form>')

    monkeypatch.setattr(DemoHandler, "login_form", register)
    with pytest.raises(PageFailure) as error:
        execute_login(profile, no_challenge, evidence={})
    assert error.value.code == "unsupported_login" and not posts and profile.load_state() is None


@pytest.mark.parametrize("agreement", (False, True))
def test_reopened_login_switches_password_mode_and_checks_agreement(site, monkeypatch, agreement):
    """新上下文从验证码切到密码登录，有普通登录协议时先勾选再提交原生表单。"""
    profile, _, posts = site
    profile.action_url = profile.config.login_url
    profile.config = replace(profile.config, protected_url=None, read_paths=())

    def login_modes(handler, invalid=False):
        """密码页签延迟出现，点击后才显示可提交的合成登录表单。"""
        terms = '<label><input type="checkbox" required>我同意隐私政策</label>' if agreement else ""
        html = """<meta charset="utf-8"><title>用户登录</title>
            <div role="tablist" hidden><button role="tab" type="button">验证码登录</button>
            <button role="tab" type="button" id="mode" aria-label="密码登录"><span>密码登录</span></button></div>
            <form action="/login" method="post" hidden>
              <input id="username" name="username"><input id="password" type="password" name="password">
        """ + terms + """<button type="submit">登录</button></form>
            <script>setTimeout(() => {document.querySelector('[role=tablist]').hidden = false}, 500);
            document.querySelector('#mode').onclick = () => {document.querySelector('form').hidden = false};</script>"""
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.end_headers()
        handler.wfile.write(html.encode("utf-8"))

    monkeypatch.setattr(DemoHandler, "login_form", login_modes)
    assert "首次登录" in execute_login(profile, no_challenge, evidence={})
    assert posts == ["/login"]


@pytest.mark.parametrize("scenario,code", [
    ("navigate", None), ("spa", None), ("intercepted_form", None),
    ("intercepted_early", "out_of_scope"), ("no_request", "checkpoint_missing"), ("no_identity", "checkpoint_missing"),
    ("public_identity", "public_checkpoint"), ("early", "out_of_scope"),
    ("foreign", "out_of_scope"), ("password_url", "out_of_scope"),
    ("resend", "unsupported_login"), ("duplicate", "out_of_scope"),
])
def test_login_button_script_request(site, monkeypatch, scenario, code):
    """真实 Chromium 操作脚本登录页，核对一次提交、协议、发送前拦截及刷新后的真实账号。"""
    profile, _, _ = site
    origin = profile.config.login_url.removesuffix("/login")
    native_form = scenario.startswith("intercepted")
    profile.action_url = origin + "/declared-login" if native_form else None
    profile.config = replace(profile.config, protected_url=None, post_paths=("/declared-login",) if native_form else None,
                             read_paths=())
    original_get = DemoHandler.do_GET
    received = []
    app_sessions = []
    external_reads = []
    monkeypatch.setattr(login_browser, "_ACTION_MS", 2000)

    def scripted_page(handler):
        """提供按钮控制的登录表单，记录匿名与登录后复查实际落点的会话状态。"""
        if handler.path == "/third-party-image":
            external_reads.append(handler.path)
            handler.respond(200)
            return
        if handler.path == "/app":
            active = handler.server.session_state(handler.cookie_token()) == "active"
            app_sessions.append(active)
            if scenario == "public_identity" or (active and scenario != "no_identity"):
                handler.page("账户", f'<span id="account">{profile.username}</span>')
            elif active:
                handler.page("账户", "<p>欢迎</p>")
            else:
                handler.respond(302, location="/login")
            return
        if handler.path == "/bootstrap?lang=zh":
            handler.respond(200, b"ready")
            return
        if handler.path != "/login":
            return original_get(handler)
        html = """<main><h1>用户登录</h1><form>
          <input name="username" id="user" autocomplete="username"><input type="password" id="pass">
          <label><input type="checkbox" id="terms">我同意用户协议和隐私政策</label>
          <label><input type="checkbox" id="news">订阅营销信息</label>
          <button type="button" id="enter">登录</button></form></main>
          <script>
          const scenario = SCENARIO;
          const image = new Image();
          image.src = location.origin.replace('127.0.0.1','localhost') + '/third-party-image';
          if (scenario === 'navigate') {
              enter.hidden = true;
              terms.onchange = () => setTimeout(() => { enter.hidden = !terms.checked; }, 250);
          }
          const submit = async () => {
              if (scenario === 'no_request') return;
              let url = '/api/session';
              if (scenario === 'foreign') url = location.origin.replace('127.0.0.1','localhost') + url;
              if (scenario === 'password_url') url += '?value=' + encodeURIComponent(pass.value);
              const body = JSON.stringify({account:user.value, password:pass.value, terms:terms.checked, news:news.checked});
              if (scenario === 'navigate') {
                  const xhr = new XMLHttpRequest();
                  xhr.open('POST', url);
                  const result = new Promise(resolve => { xhr.onload = () => resolve(xhr.status); });
                  xhr.send(body);
                  if (await result !== 200) return;
              } else {
                  const response = await fetch(url, {method:'POST',body});
                  if (!response.ok) return;
              }
              if (scenario === 'duplicate') await fetch(url, {method:'POST',body});
              if (scenario === 'spa' || scenario === 'intercepted_form') history.pushState(null, '', '/app');
              else location.assign('/app');
          };
          if (scenario === 'early' || scenario === 'intercepted_early') pass.oninput = submit;
          fetch('/bootstrap?lang=zh').then(r => {
              if (!r.ok) return;
              if (scenario.startsWith('intercepted')) {
                  const form = document.querySelector('form');
                  form.onsubmit = event => { event.preventDefault(); submit(); };
              } else enter.onclick = submit;
          });
          </script>""".replace("SCENARIO", json.dumps(scenario))
        if native_form:
            html = html.replace("<form>", '<form action="/declared-login" method="post">').replace(
                'type="button" id="enter"', 'type="submit" id="enter"')
        body = html.encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def scripted_post(handler):
        """只让带选定账号、密码和普通协议的合成请求创建会话；记录路径以检查是否重发。"""
        received.append(handler.path)
        fields = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        if handler.path != "/api/session" or fields != {
            "account": profile.username, "password": profile.password, "terms": True, "news": False,
        }:
            handler.respond(401)
        elif scenario == "resend":
            handler.respond(307, location="/login")
        else:
            token = handler.server.issue_session("active", handler.cookie_token())
            handler.respond(200, b"ok", token=token)

    monkeypatch.setattr(DemoHandler, "do_GET", scripted_page)
    monkeypatch.setattr(DemoHandler, "do_POST", scripted_post)
    evidence = {}
    if code:
        with pytest.raises(PageFailure) as error:
            execute_login(profile, no_challenge, evidence=evidence)
        assert error.value.code == code
        assert profile.load_state() is None
        unsent = scenario in {"early", "intercepted_early", "foreign", "password_url", "no_request"}
        assert received == ([] if unsent else ["/api/session"])
        assert ("已提交登录请求" in str(error.value)) == (not unsent)
    else:
        assert "首次登录" in execute_login(profile, no_challenge, evidence=evidence)
        assert evidence["checkpoint_url"] == origin + "/app" and received == ["/api/session"]
        assert True in app_sessions and app_sessions[-1] is False and profile.load_state()
    assert not external_reads


@pytest.mark.parametrize("site_login", [True, False])
def test_protected_entry_routing_by_login_state(site, monkeypatch, site_login):
    """原首页按身份跳往仪表盘时可完成站点登录；详情仍须能核对原地址。"""
    profile, _, posts = site
    dashboard = profile.config.protected_url
    entry = dashboard.removesuffix("/app") + "/start"
    profile.action_url = profile.config.login_url
    profile.site_login = site_login
    profile.config = replace(profile.config, protected_url=entry, read_paths=())
    original_get = DemoHandler.do_GET
    entry_states = []

    def route_entry(handler):
        """记录原入口确实先在匿名会话、再在有效身份下访问过。"""
        if handler.path == "/start":
            active = handler.server.session_state(handler.cookie_token()) == "active"
            entry_states.append(active)
            handler.respond(302, location="/app" if active else "/login")
        else:
            original_get(handler)

    monkeypatch.setattr(DemoHandler, "do_GET", route_entry)
    monkeypatch.setattr(login_browser, "_ACTION_MS", 2000)
    evidence = {}
    if site_login:
        assert "首次登录" in execute_login(profile, no_challenge, evidence=evidence)
        assert evidence["checkpoint_url"] == dashboard and profile.load_state()
    else:
        with pytest.raises(PageFailure) as error:
            execute_login(profile, no_challenge, evidence=evidence)
        assert error.value.code == "checkpoint_missing" and profile.load_state() is None
    assert entry_states == [False, True] and posts == ["/login"]


def test_login_reuse_and_server_expiry(site):
    """真实表单只提交一次，新浏览器复用会话，服务端撤销会话后才再次登录。"""
    profile, server, posts = site
    assert "首次登录" in execute_login(profile, no_challenge)
    assert posts == ["/login"]
    assert "复用" in execute_login(profile, no_challenge)
    assert posts == ["/login"]
    with server.lock:
        server.sessions.clear()
    assert "重新登录" in execute_login(profile, no_challenge)
    assert posts == ["/login", "/login"]


def test_user_selected_site_logs_in_and_reuses_session(monkeypatch):
    """用另一套站点地址、表单字段和账号显示名验证用户自选站点可以登录并复用。"""
    username, password = "shift-qa", "synthetic-shift-pass"
    display_name = "排班测试员"
    login_path, submit_path, protected_path = "/auth/sign-in", "/auth/session", "/backoffice/roster"
    requests = []

    class RosterHandler(DemoHandler):
        """用排班后台自己的表单和页面标志验证身份，复用合成站的服务端会话。"""

        def do_GET(self):
            """未认证的值班表引导登录，有效 Cookie 可查看当前操作员的显示名。"""
            requests.append(("GET", self.path))
            if self.path == login_path:
                self.page("操作员登录", f'<form action="{submit_path}" method="post">'
                          '<input name="badge"><input type="password" name="passphrase">'
                          '<button class="enter-roster">进入排班</button></form>')
            elif self.path != protected_path:
                self.respond(404)
            elif self.server.session_state(self.cookie_token()) == "active":
                self.page("值班表", f'<span data-current-operator>{display_name}</span>')
            else:
                self.respond(302, location=login_path)

        def do_POST(self):
            """仅在独立的会话提交入口核对合成工号和口令，成功后签发服务端会话。"""
            requests.append(("POST", self.path))
            if self.path != submit_path:
                self.respond(404)
                return
            fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            if fields != {"badge": [username], "passphrase": [password]}:
                self.respond(401)
                return
            token = self.server.issue_session("active", self.cookie_token())
            self.respond(303, location=protected_path, token=token)

    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    with DemoServer(("127.0.0.1", 0), "normal", 3600, username, password) as server:
        server.RequestHandlerClass = RosterHandler
        origin = f"http://127.0.0.1:{server.server_port}"
        config = SiteConfig(environment="排班测试环境", login_url=origin + login_path,
                            protected_url=origin + protected_path, post_paths=(submit_path,),
                            username_selector='[name="badge"]', password_selector='[name="passphrase"]',
                            submit_selector=".enter-roster", account_selector="[data-current-operator]",
                            account_text=display_name)
        state = {}
        profile = SimpleNamespace(config=config, username=username, password=password,
                                  load_state=lambda: state.get("snapshot"),
                                  save_state=lambda snapshot: state.update(snapshot=snapshot))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            assert "首次登录" in execute_login(profile, no_challenge)
            assert [path for method, path in requests if method == "POST"] == [submit_path]
            requests.clear()
            assert "复用" in execute_login(profile, no_challenge)
            assert requests == [("GET", protected_path)]
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("mode,expected", [
    ("invalid", "invalid_credentials"), ("forbidden", "permission_denied"), ("wrong_user", "wrong_account"),
])
def test_login_denial_preserves_secret_and_budget(site, mode, expected):
    """错密、缺权和账号不一致分别报告；不保存会话，也不重复提交或回显输入。"""
    profile, server, posts = site
    if mode == "invalid":
        profile.password = "合成的错误口令"
    elif mode == "forbidden":
        server.mode = "forbidden"
    else:
        profile.config = replace(profile.config, account_text="合成的另一账号")
    with pytest.raises(PageFailure) as error:
        execute_login(profile, no_challenge)
    assert error.value.code == expected
    assert posts == ["/login"]
    assert profile.load_state() is None
    assert profile.password not in str(error.value) and DEMO_ACCOUNT not in str(error.value)


def test_human_challenge_resumes_same_window(site, monkeypatch):
    """模拟本人点击浏览器里的挑战按钮，验证等待提示及原运行继续核对账号。"""
    profile, server, posts = site
    server.mode = "challenge"
    waiting = []
    completed = []
    original_wait = Page.wait_for_timeout

    def complete_visible_challenge(page, timeout):
        """在等待状态验证站点的按钮可见，并通过页面真实表单确认。"""
        if waiting and not completed and page.locator("#challenge").is_visible():
            completed.append(page.url)
            page.locator("#challenge button").click()
        original_wait(page, timeout)

    monkeypatch.setattr(Page, "wait_for_timeout", complete_visible_challenge)
    assert "首次登录" in execute_login(profile, lambda: waiting.append(True))
    assert waiting == [True] and len(completed) == 1
    assert posts == ["/login", "/challenge"]


def test_wait_timeout_preserves_original_state(site, monkeypatch):
    """等待超时明确结束，不会把待人工确认的 Cookie 缓存为成功登录。"""
    profile, server, posts = site
    server.mode = "challenge"
    waiting = []
    monkeypatch.setattr(login_browser, "_MANUAL_SECONDS", 0)
    with pytest.raises(PageFailure) as error:
        execute_login(profile, lambda: waiting.append(True))
    assert error.value.code == "manual_timeout" and waiting == [True]
    assert posts == ["/login"] and profile.load_state() is None


def test_combined_challenge_form_is_filled_once(site, monkeypatch):
    """验证码与密码同表单时，先填账号密码，再由本人完成挑战和唯一一次提交。"""
    profile, _, posts = site
    waiting = []
    completed = []
    original_wait = Page.wait_for_timeout

    def combined_form(handler, invalid=False):
        """在合成站的登录表单中加入必填的人工输入框。"""
        handler.page("登录", '<form action="/login" method="post">'
                     '<input id="username" name="username"><input id="password" type="password" name="password">'
                     '<input id="challenge" name="answer" required><button type="submit">登录</button></form>')

    def complete_combined_form(page, timeout):
        """模拟本人只填写挑战答案并提交，在此之前用户名和密码应已由工具填写。"""
        if waiting and not completed and page.locator("#challenge").is_visible():
            completed.append(True)
            assert page.locator("#username").input_value() == DEMO_ACCOUNT
            assert page.locator("#password").input_value() == DEMO_PASSWORD
            page.locator("#challenge").fill("synthetic")
            page.locator("button[type=submit]").click()
        original_wait(page, timeout)

    monkeypatch.setattr(DemoHandler, "login_form", combined_form)
    monkeypatch.setattr(Page, "wait_for_timeout", complete_combined_form)
    assert "首次登录" in execute_login(profile, lambda: waiting.append(True))
    assert waiting == [True] and completed == [True] and posts == ["/login"]


def test_stops_unapproved_redirect_before_request(site, monkeypatch):
    """先经过允许的跳转，再由获准入口跳往越界路径，验证越界请求未到达服务端。"""
    profile, _, posts = site
    reads = []
    original_get = DemoHandler.do_GET

    def redirect_login(handler):
        """让正常登录页再跳一次，保留收到的真实路径用于验证。"""
        reads.append(handler.path)
        if handler.path == "/login":
            handler.respond(302, location="/outside")
        else:
            original_get(handler)

    monkeypatch.setattr(DemoHandler, "do_GET", redirect_login)
    with pytest.raises(PageFailure) as error:
        execute_login(profile, no_challenge)
    assert error.value.code == "out_of_scope"
    assert "/app" in reads and "/login" in reads and "/outside" not in reads and not posts


def test_get_form_never_sends_password(site, monkeypatch):
    """表单拼接查询字符串时，站点只收到原始页面访问，密码没有出现在请求地址。"""
    profile, _, posts = site
    received = []
    original_get = DemoHandler.do_GET

    def get_form(handler):
        """返回可实际填写的 GET 表单并记录收到的测试请求。"""
        received.append(handler.path)
        if handler.path == "/login":
            handler.page("登录", '<form method="get" action="/login"><input id="username" name="u">'
                         '<input type="password" id="password" name="p"><button type="submit">登录</button></form>')
        else:
            original_get(handler)

    monkeypatch.setattr(DemoHandler, "do_GET", get_form)
    with pytest.raises(PageFailure) as error:
        execute_login(profile, no_challenge)
    assert error.value.code in {"out_of_scope", "unsupported_login"}
    assert not posts and all("?" not in path for path in received)
    assert profile.password not in str(error.value)


def test_anonymous_account_marker_is_not_authentication(site, monkeypatch):
    """匿名用户可读的账号文字不能作为本次登录成功的证明。"""
    profile, _, posts = site

    def public_checkpoint(handler):
        """模拟选错了公开页面，匿名首访就展示完全匹配的账号文本。"""
        handler.page("公开页", f'<p id="account">{DEMO_ACCOUNT}</p>')

    monkeypatch.setattr(DemoHandler, "do_GET", public_checkpoint)
    with pytest.raises(PageFailure) as error:
        execute_login(profile, no_challenge)
    assert error.value.code == "public_checkpoint" and not posts
    assert profile.load_state() is None


def test_different_query_cannot_pass_checkpoint(site, monkeypatch):
    """同路径的预览页可用独立查询参数装载，但不能充当指定的保护页。"""
    profile, _, posts = site
    original_get = DemoHandler.do_GET

    def preview(handler):
        """将真正的保护页跳往同路径预览并在预览中展示指定用户。"""
        if handler.path == "/app":
            handler.respond(302, location="/app?preview=yes")
        elif handler.path == "/app?preview=yes":
            handler.page("预览", f'<p id="account">{DEMO_ACCOUNT}</p>')
        else:
            original_get(handler)

    monkeypatch.setattr(DemoHandler, "do_GET", preview)
    monkeypatch.setattr(login_browser, "_ACTION_MS", 1500)
    with pytest.raises(PageFailure) as error:
        execute_login(profile, no_challenge)
    assert error.value.code == "checkpoint_missing"
    assert posts == ["/login"] and profile.load_state() is None
