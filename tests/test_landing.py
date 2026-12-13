"""用本地 HTTP 合成站验证首次匿名读取、渲染、地址记忆与请求边界。"""

import gzip
import json
import socket
from collections import Counter
from contextlib import contextmanager
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import sleep

import pytest

from webtest_atlas import landing
from webtest_atlas.browser import PageFailure
from webtest_atlas.landing import canonical_entry, read_landing


@contextmanager
def website(routes):
    """按请求路径提供独立合成响应，记录服务器确实收到的方法和路径。"""
    visits = []

    class Handler(BaseHTTPRequestHandler):
        """处理当前测试注册的资源，不与外部服务连接。"""

        def do_GET(self):
            """返回预设的页面或资源，同时记录是否访问未经授权的端点。"""
            visits.append((self.command, self.path))
            response = routes.get(self.path, (404, {}, ""))
            if callable(response):
                response = response()
            if response is None:
                return
            status, headers, body = response
            self.send_response(status)
            for key, value in {"Content-Type": "text/html; charset=utf-8", **headers}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else body.encode("utf-8"))

        do_POST = do_GET

        def log_message(self, format, *args):
            """以 visits 提供断言，不打印地址。"""

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", visits
        finally:
            server.shutdown()
            thread.join()


def test_canonical_entry_supports_stable_paths_and_hash_routes():
    """部署地址统一域名与默认端口，Vue 路由及中文路径保持可用。"""
    assert canonical_entry("HTTPS://EXAMPLE.TEST:443/#/orders") == "https://example.test/#/orders"
    assert canonical_entry("Example.test/orders") == "https://example.test/orders"
    assert canonical_entry("http://intranet.test:8081") == "http://intranet.test:8081/"
    assert canonical_entry("https://example.test/目录") == "https://example.test/%E7%9B%AE%E5%BD%95"
    assert canonical_entry("http://[::1]:8080/#/") == "http://[::1]:8080/#/"


@pytest.mark.parametrize("url", [
    "file:///tmp/doc", "https://account:FAKE_SECRET@host.test/app",
    "https://example.test/app?search=value", "https://example.test/#/orders?token=FAKE_SECRET",
    "https://example.test/#access_token=FAKE_SECRET", "https://example.test/%2e%2e/private",
    "https://example.test//other/path", "javascript:alert(1)",
])
def test_unsafe_or_parameterized_entry_is_not_persistable(url):
    """带凭据、参数、歧义路径或不支持协议的输入，不回显到失败说明。"""
    with pytest.raises(PageFailure) as result:
        canonical_entry(url)
    assert result.value.code == "invalid_url"
    assert url not in str(result.value)
    assert "FAKE_SECRET" not in str(result.value)


@pytest.mark.browser
def test_renders_same_origin_spa_and_preserves_hash_through_redirect():
    """同源脚本、数据请求、后台入口跳转和 Vue 哈希均交给真实页面渲染。"""
    html = '<meta charset=utf-8><title>入口</title><h1 hidden>隐藏提示</h1><div id=app></div><script src="entry.js?v=1"></script>'
    js = """
        async function mount() {
          const data = await (await fetch('/heading')).json();
          await new Promise(resolve => setTimeout(resolve, 1250));
          document.title = '公开申请后台';
          const h1 = document.createElement('h1');
          h1.textContent = location.hash === '#/orders' ? data.marker : '不是目标页面';
          document.querySelector('#app').append(h1);
        }
        mount();
    """
    routes = {
        "/start": (302, {"Location": "/shell/"}, ""),
        "/shell/": (200, {}, html),
        "/shell/entry.js?v=1": (200, {"Content-Type": "application/javascript; charset=utf-8"}, js),
        "/heading": (200, {"Content-Type": "application/json"}, json.dumps({"marker": "申请列表"})),
    }
    with website(routes) as (origin, visits):
        result = read_landing(origin + "/start#/orders")
    assert result == {"http_status": 200, "title": "公开申请后台", "marker": "申请列表", "password_field": False}
    assert visits == [("GET", path) for path in routes]


@pytest.mark.browser
def test_slow_script_does_not_discard_an_already_visible_landing_page():
    """同源脚本尚未响应时，已显示的首屏标题和 HTTP 状态仍可作为证据。"""
    release = Event()
    wait_expired = Event()

    def pending_script():
        """保持脚本请求待定，等读取结束后释放，给测试失败留出有界退出时间。"""
        if not release.wait(timeout=12):
            wait_expired.set()

    html = '<title>库存看板</title><h1>本周库存</h1><script src="/slow.js"></script>'
    with website({"/": (200, {}, html), "/slow.js": pending_script}) as (origin, visits):
        try:
            result = read_landing(origin)
        finally:
            release.set()
    assert ("GET", "/slow.js") in visits
    assert not wait_expired.is_set()
    assert (result["http_status"], result["title"], result["marker"]) == (200, "库存看板", "本周库存")


@pytest.mark.browser
def test_slow_main_document_can_still_provide_page_evidence():
    """主文档响应稍慢但在首读总预算内时，仍能得到该文档自己的标题。"""
    def slow_document():
        """收到请求后超过原来的六秒限制再发送主文档及响应头。"""
        sleep(6.5)
        return 200, {}, "<title>公共服务</title><h1>办理进度</h1>"

    with website({"/": slow_document}) as (origin, visits):
        result = read_landing(origin)
    assert visits.count(("GET", "/")) == 1
    assert (result["http_status"], result["title"], result["marker"]) == (200, "公共服务", "办理进度")


@pytest.mark.browser
@pytest.mark.parametrize("stall_main", [True, False], ids=["main-document", "render-after-200"])
def test_timeout_reason_identifies_whether_the_main_document_arrived(monkeypatch, stall_main):
    """主文档未响应和收到 HTTP 200 后首屏仍无法渲染时，返回各阶段可核实的原因。"""
    monkeypatch.setattr(landing, "_PAGE_BUDGET_MS", 1400)
    release = Event()

    def hold_response():
        """阻塞主文档或最先执行的脚本，直至读取超时或测试结束。"""
        release.wait(timeout=8)

    blocking_html = '<script src="/slow.js"></script><title>稍后可见</title><h1>稍后可见</h1>'
    routes = {"/": hold_response} if stall_main else {"/": (200, {}, blocking_html), "/slow.js": hold_response}
    with website(routes) as (origin, _):
        try:
            with pytest.raises(PageFailure) as result:
                read_landing(origin)
        finally:
            release.set()
    if stall_main:
        assert result.value.code == "site_unreachable" and "主文档" in str(result.value)
    else:
        assert result.value.code == "render_timeout" and "HTTP 200" in str(result.value)


@pytest.mark.browser
def test_never_sends_form_or_external_requests_and_sees_visible_password():
    """页面自带的写请求、表单或跨源资源不会送达，单纯看到密码框只作为观察值。"""
    with website({}) as (other, external):
        html = f"""
        <title>站点首页</title><h1>账号登录</h1><form action="/submit" method="POST"><input type=password></form>
        <img src="{other}/image"><iframe src="{other}/frame"></iframe>
        <script>fetch('/modify', {{method:'POST'}}).catch(()=>{{}}); document.forms[0].submit();</script>
        """
        with website({"/": (200, {}, html)}) as (origin, visits):
            assert read_landing(origin) == {"http_status": 200, "title": "站点首页", "marker": "账号登录", "password_field": True}
    assert visits == [("GET", "/")]
    assert not external


@pytest.mark.browser
def test_cross_origin_redirect_stops_before_second_site():
    """不同端口代表不同来源，目标服务器不会收到跳转请求。"""
    with website({}) as (other, external):
        with website({"/": (302, {"Location": other + "/?token=FAKE_SECRET"}, "")}) as (origin, _):
            with pytest.raises(PageFailure) as result:
                read_landing(origin)
    assert result.value.code == "out_of_scope" and "FAKE_SECRET" not in str(result.value)
    assert not external


@pytest.mark.browser
def test_client_side_redirects_are_checked_in_the_browser():
    """页面自身的跳转可以落在同源入口，跨源跳转在发给目标服务器前停止。"""
    html = "<script>location.replace('/final')</script>"
    with website({"/": (200, {}, html), "/final": (200, {}, "<h1>最终页面</h1>")}) as (origin, visits):
        assert read_landing(origin)["marker"] == "最终页面"
        assert visits == [("GET", "/"), ("GET", "/final")]
    with website({}) as (other, external):
        with website({"/": (200, {}, f'<meta http-equiv="refresh" content="0;url={other}/next">')}) as (origin, _):
            with pytest.raises(PageFailure) as result:
                read_landing(origin)
    assert result.value.code == "out_of_scope"
    assert not external


@pytest.mark.browser
def test_repeated_main_redirect_has_a_request_limit():
    """重复跳转只访问八次主文档，Chromium 可能独立读取同源站点图标。"""
    with website({"/": (302, {"Location": "/"}, "")}) as (origin, visits):
        with pytest.raises(PageFailure) as result:
            read_landing(origin)
    assert result.value.code == "unexpected_page"
    requests = Counter(visits)
    assert requests[("GET", "/")] == 8, requests
    assert requests.keys() <= {("GET", "/"), ("GET", "/favicon.ico")}, requests


@pytest.mark.browser
def test_malformed_redirect_does_not_disclose_location():
    """站点给出损坏的跳转地址时按固定失败返回，避免将响应头带入日志或对话。"""
    with website({"/": (302, {"Location": "http://[invalid/FAKE_SECRET"}, "")}) as (origin, _):
        with pytest.raises(PageFailure) as result:
            read_landing(origin)
    assert result.value.code == "unexpected_page" and "FAKE_SECRET" not in str(result.value)


@pytest.mark.browser
@pytest.mark.parametrize("code,expected", [(401, "login_required"), (403, "access_denied"), (404, "http_error")])
def test_actual_http_failures_are_distinct_and_private(code, expected):
    """保留可以确定的实际状态，不将错误页正文或账号权限猜测回传。"""
    with website({"/": (code, {}, "<h1>FAKE_SECRET</h1>")}) as (origin, _):
        with pytest.raises(PageFailure) as result:
            read_landing(origin)
    assert result.value.code == expected and str(code) in str(result.value)
    assert "FAKE_SECRET" not in str(result.value)


@pytest.mark.browser
def test_minimal_evidence_when_title_is_sensitive_and_heading_invisible():
    """原始页面文本不适合公开时，仍保留真实 HTTP 结果和可见字段判断。"""
    html = "<title>ｔｏｋｅｎ samplevalue</title><h1 hidden>个人信息</h1><input hidden type=password>"
    with website({"/": (200, {}, html)}) as (origin, _):
        result = read_landing(origin)
    assert result == {"http_status": 200, "title": "", "marker": "", "password_field": False}


@pytest.mark.browser
@pytest.mark.parametrize("title,heading,safe", [
    ("Shipping & Returns", "News: Updates", True),
    ("Today's Orders", "产品 + 服务", True),
    ("Docs: https://example.invalid", "Public: demo@example.invalid", False),
    ("Account: sample-user", "账号：sample-user", False),
    ("Help: account.example.invalid", "密码：samplevalue", False),
])
def test_public_heading_punctuation_and_private_values(title, heading, safe):
    """两类标题都保留日常标点，网址、邮箱和带值的账号或凭据不进入证据。"""
    html = f"<title>{escape(title)}</title><h1>{escape(heading)}</h1>"
    with website({"/": (200, {}, html)}) as (origin, _):
        result = read_landing(origin)
    assert (result["title"], result["marker"]) == ((title, heading) if safe else ("", ""))


@pytest.mark.browser
def test_entry_unreachable_is_distinct_from_browser_start_error():
    """通过实际未监听的回环端口验证不可达原因。"""
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        with pytest.raises(PageFailure) as result:
            read_landing(f"http://127.0.0.1:{port.getsockname()[1]}")
    assert result.value.code == "site_unreachable"


@pytest.mark.browser
def test_explicit_login_link_direct_form_and_protected_entry():
    """公开首页保留匿名结果；明确登录才跟唯一登录链接，直达表单与保护页跳转都可识别。"""
    routes = {"/": (200, {}, '<h1>首页</h1><a href="/signin">登录</a>'),
              "/private": (302, {"location": "/signin"}, ""),
              "/signin": (200, {}, '<form action="/account/enter" method="post"><input name="account">'
                                   '<input type="password"><button>登录</button></form>')}
    with website(routes) as (origin, visits):
        form = {}
        assert read_landing(origin, login_form=form, entry_form=True)["marker"] == "首页"
        assert visits == [("GET", "/")] and form == {}
        read_landing(origin, login_form=form, login_entry=True)
        assert form == {"login_url": origin + "/signin", "action": origin + "/account/enter",
                        "redirected_to_login": False}
        for path, redirected in [("/signin", False), ("/private", True)]:
            form.clear()
            assert read_landing(origin + path, login_form=form, entry_form=True)["password_field"]
            assert form["redirected_to_login"] is redirected
        assert all(method == "GET" for method, _ in visits)


@pytest.mark.browser
def test_title_only_login_reports_observation_without_asking_for_credentials():
    """入口只渲染标题时，返回实际 HTTP 与缺失的表单证据，不收取凭据。"""
    with website({"/login": (200, {}, "<title>合成声文</title>")}) as (origin, visits):
        form = {}
        with pytest.raises(PageFailure, match="HTTP 200.*合成声文.*尚未渲染") as failure:
            read_landing(origin + "/login", login_entry=True, login_form=form)
        assert failure.value.code == "unsupported_login"
        assert not form and visits == [("GET", "/login")]


@pytest.mark.browser
def test_unsupported_login_links_and_registration_forms():
    """多个登录入口不能任选；第三方链接、注册表单都不得索取凭据。"""
    with website({}) as (external, external_visits):
        routes = {"/": (200, {}, '<a href="/a">登录</a><a href="/b">Sign in</a>'),
                  "/external": (200, {}, f'<a href="{external}/identity">Log in</a>'),
                  "/register": (200, {}, '<form method="post"><input name="u">'
                                        '<input type="password" autocomplete="new-password"><button>注册</button></form>')}
        with website(routes) as (origin, visits):
            for path, code in [("/", "unsupported_login"), ("/external", "out_of_scope"), ("/register", "unsupported_login")]:
                with pytest.raises(PageFailure) as error:
                    read_landing(origin + path, login_form={}, login_entry=True)
                assert error.value.code == code
        assert not external_visits and visits == [("GET", p) for p in ("/", "/external", "/register")]


@pytest.mark.browser
def test_explicit_login_waits_for_form_after_visible_heading():
    """首页标题提前出现时，明确登录仍会等随后渲染的账号密码表单。"""
    html = """<h1>站点</h1><script>setTimeout(() => {
      document.body.insertAdjacentHTML('beforeend', '<form method="post" action="/signin">' +
        '<input name="u"><input type="password"><button>登录</button></form>');
    }, 1700);</script>"""
    with website({"/": (200, {}, html)}) as (origin, _):
        form = {}
        assert read_landing(origin, login_form=form, login_entry=True)["password_field"]
        assert form["action"] == origin + "/signin"

@pytest.mark.browser
def test_login_mount_between_form_scan_and_readiness(monkeypatch):
    """扫描刚结束才挂载的表单必须重新核对，不能把新正文当成旧空壳已完成。"""
    monkeypatch.setattr(landing, "_LOGIN_RENDER_SECONDS", 0)
    scan = landing.switch_password_mode
    mounted = False

    def mount_after_scan(page):
        """精确控制页面从空壳变成登录页的时点，避免依靠脚本延迟撞上竞争窗口。"""
        nonlocal mounted
        switched = scan(page)
        if not mounted:
            mounted = True
            page.evaluate("""document.body.innerHTML =
                '<form method="post"><label>账号<input name="user"></label><input type="password"><button>登录</button></form>'""")
        return switched

    monkeypatch.setattr(landing, "switch_password_mode", mount_after_scan)
    shell = '<title>示例</title><body><script type="application/json" src="/unused"></script></body>'
    with website({"/login": (200, {}, shell)}) as (origin, _):
        assert read_landing(origin + "/login", login_entry=True)["password_field"]
        assert mounted


@pytest.mark.browser
def test_password_mode_in_compressed_es_module_is_used_after_code_mode():
    """异步模块默认展示验证码，选择相邻的密码页签后才能找到同源表单，手机号可作账号。"""
    html = '<meta charset=utf-8><title>合成站</title><main></main><script type=module src="/entry.mjs"></script>'
    module = """import {mount} from './modes.mjs'; setTimeout(mount, 2600);"""
    modes = """export function mount() {
        document.querySelector('main').innerHTML = '<div><span>验证码登录</span><span id="password-mode">密码登录</span></div>';
        document.querySelector('#password-mode').onclick = () => {
          document.querySelector('main').insertAdjacentHTML('beforeend',
            '<form action="/session" method="post"><input type="tel"><input type="password"><button>登录</button></form>');
        };
    }"""
    headers = {"Content-Type": "text/javascript", "Content-Encoding": "gzip"}

    def delayed_module():
        """首屏关键模块超过旧的六秒资源等待，加上异步挂载后超过八秒观察时间。"""
        sleep(6.5)
        return 200, headers, gzip.compress(modes.encode())

    routes = {"/login": (200, {}, html), "/entry.mjs": (200, headers, gzip.compress(module.encode())),
              "/modes.mjs": delayed_module}
    with website(routes) as (origin, visits):
        form = {}
        assert read_landing(origin + "/login", login_form=form, login_entry=True)["password_field"]
        assert form["action"] == origin + "/session"
        assert visits == [("GET", path) for path in routes]


@pytest.mark.browser
def test_password_mode_excludes_submit_and_external_link(monkeypatch):
    """不能把同名的提交按钮、带外站目标的密码链接或静态标题当成模式切换。"""
    monkeypatch.setattr(landing, "_LOGIN_RENDER_SECONDS", 2)
    with website({}) as (external, external_visits):
        html = (f'<h2>密码登录</h2><form action="/unsafe" method="post"><button>密码登录</button></form>'
                f'<a href="{external}/outside"><span>密码登录</span></a>')
        with website({"/login": (200, {}, html)}) as (origin, visits):
            with pytest.raises(PageFailure, match="没有找到可操作") as error:
                read_landing(origin + "/login", login_form={}, login_entry=True)
            assert error.value.code == "unsupported_login" and visits == [("GET", "/login")]
        assert not external_visits


@pytest.mark.browser
@pytest.mark.parametrize("container,closing,known", [
    ('<form method="post" action="/session">', "</form>", True),
    ('<form method="get">', "</form>", False),
    ("<div>", "</div>", False),
])
def test_only_explicit_login_checks_required_terms_to_reveal_button(container, closing, known):
    """同一页的匿名读取保留原样；明确登录只勾普通协议，可识别脚本按钮、空格文案及独立协议行。"""
    html = container + """
        <input type="tel"><input type="password">
        <div><span><input type="checkbox" onchange="setTimeout(()=>document.querySelector('button').hidden=false,150)"></span>
          <span>登录您的帐户即表示您同意<a href="/terms">《用户协议》</a>和<a href="/privacy">《隐私政策》</a></span></div>
        <label><input type="checkbox" onchange="fetch('/marketing', {method:'POST'})">订阅营销消息</label>
        <button hidden>登 录</button>
    """ + closing
    with website({"/login": (200, {}, html), "/private": (302, {"Location": "/login"}, "")}) as (origin, visits):
        form = {}
        assert read_landing(origin + "/login", login_form=form, entry_form=True)["password_field"]
        assert not form
        # 受保护详情可以凭隐藏登录按钮和普通协议进入凭据流程，匿名阶段无需更改网页。
        protected = {}
        read_landing(origin + "/private", login_form=protected)
        assert protected == {"login_url": origin + "/login", "action": origin + "/session" if known else None}
        read_landing(origin + "/login", login_form=form, login_entry=True)
        assert form == {"login_url": origin + "/login", "action": origin + "/session" if known else None,
                        "redirected_to_login": False}
        assert visits == [("GET", "/login"), ("GET", "/private"), ("GET", "/login"), ("GET", "/login")]


@pytest.mark.browser
@pytest.mark.parametrize("choice,blocked", [
    ('<input type="checkbox" checked onchange="this.form.submit()">我同意隐私政策', ""),
    ('<input type="checkbox" onchange="this.form.submit()">我同意隐私政策并订阅营销短信', "普通协议以外"),
    ('<input type="checkbox" onchange="this.form.submit()">我同意隐私政策', "仍未显示"),
    ('<input type="checkbox" onchange="location.assign(\'/unexpected\')">我同意隐私政策', "尝试提交"),
    ('<input type="checkbox" onchange="fetch(\'/unexpected\', {method:\'POST\'})">我已阅读并同意用户协议', "尝试提交"),
])
def test_login_terms_keep_existing_choice_and_block_bundles_and_early_requests(choice, blocked):
    """已勾选的协议保留原状；捆绑授权以及普通协议意外触发的提交均在到达服务器前停止。"""
    visibility = "hidden" if blocked else ""
    html = (f'<form method="post" action="/session"><input name="account"><input type="password">'
            f'<label>{choice}</label><button {visibility}>登录</button></form>')
    with website({"/login": (200, {}, html)}) as (origin, visits):
        form = {}
        if blocked:
            with pytest.raises(PageFailure, match=blocked):
                read_landing(origin + "/login", login_form=form, login_entry=True)
            assert not form
        else:
            read_landing(origin + "/login", login_form=form, login_entry=True)
            assert form["action"] == origin + "/session"
        assert visits == [("GET", "/login")]


@pytest.mark.browser
def test_complete_controls_open_card_before_touching_consent():
    """账号、密码、按钮已经可辨时，匿名窗口不勾任何协议；实际填写窗口再确认必要选择。"""
    html = """<form><input type="tel"><input type="password">
        <label><input type="checkbox" onchange="this.form.submit()">我同意隐私政策</label>
        <label><input type="checkbox">我同意用户协议并订阅活动短信</label><button>登录</button></form>"""
    with website({"/login": (200, {}, html)}) as (origin, visits):
        form = {}
        read_landing(origin + "/login", login_form=form, login_entry=True)
        assert form == {"login_url": origin + "/login", "action": None, "redirected_to_login": False}
        assert visits == [("GET", "/login")]


@pytest.mark.browser
def test_ambiguous_script_controls_and_declared_external_actions_never_open_card():
    """有两个登录按钮或有明确外站目标时停止，脚本按钮不能放宽站点边界。"""
    with website({}) as (external, external_visits):
        fields = '<input type="email"><input type="password">'
        routes = {"/many": (200, {}, '<div>' + fields + '<button>登录</button><button>Log in</button></div>'),
                  "/foreign": (200, {}, f'<form action="{external}/sso">' + fields + '<button>登录</button></form>')}
        with website(routes) as (origin, visits):
            for path, code in [("/many", "unsupported_login"), ("/foreign", "out_of_scope")]:
                form = {}
                with pytest.raises(PageFailure) as failure:
                    read_landing(origin + path, login_form=form, login_entry=True)
                assert failure.value.code == code and not form
        assert not external_visits and visits == [("GET", "/many"), ("GET", "/foreign")]


@pytest.mark.browser
def test_public_page_with_optional_inline_form_remains_anonymous():
    """广告侧栏或公开正文附带的可选表单不应把匿名阅读变成登录任务。"""
    form = '<form method="post" action="/session"><input name="u"><input type="password"><button>登录</button></form>'
    with website({"/": (200, {}, f'<h1>工作日历</h1><main><p>本周公开日程</p>{form}</main>'),
                  "/news": (200, {}, f'<h1>发布公告</h1><aside>{form}</aside>'),
                  "/gateway": (200, {}, f'<main><h1>产品名称</h1>{form}</main>')}) as (origin, _):
        for path in ("/", "/news"):
            observed = {}
            result = read_landing(origin + path, login_form=observed, entry_form=True)
            assert result["password_field"] and observed == {}
            read_landing(origin + path, login_form=observed, login_entry=True)
            assert observed["action"] == origin + "/session"
        only_form = {}
        read_landing(origin + "/gateway", login_form=only_form, entry_form=True)
        assert only_form["login_url"] == origin + "/gateway"
