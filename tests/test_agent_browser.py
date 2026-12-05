"""用本机合成页验证运行浏览器的操作引用、私有填写、现场保护与隔离。"""

import json
import os
import re
import secrets
import socket
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Thread

import pytest

from examples.demo_server import COOKIE_NAME, DemoServer
from test_landing import website
from webtest_atlas.agent_browser import (
    BrowserTaskError, browser_action, clean_method, close_browser, export_state, fill_private, inspect_private, start_browser,
    _Session, code_fields, fill_code, inspect_code, login_options, select_login_method,
)


@contextmanager
def running(url, **options):
    """为每个测试建立独占运行，断言失败时也回收浏览器。"""
    handle, observed = start_browser(url, **options)
    try:
        yield handle, observed
    finally:
        close_browser(handle)


def ref(observed, name):
    """根据本次实际快照中的控件名称提取引用，不预先指定元素序号。"""
    line = next(line for line in observed["snapshot"].splitlines() if f'"{name}"' in line and "[ref=" in line)
    return re.search(r"\[ref=([^\]]+)\]", line)[1]


@pytest.mark.browser
def test_generic_captcha_id_opens_one_code_card_after_send(monkeypatch):
    """复现普通命名的验证码控件；保留图形挑战的区别，只向站点当前短信框填一次码。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>用户登录</title><form>
    <input autocomplete=username placeholder="手机号/邮箱">
    <input id=login_captcha placeholder="请输入验证码">
    <div><label>图形验证码<input id=imageCaptcha></label><canvas width=100 height=30></canvas></div>
    <button type=button onclick="window.issueCount=(window.issueCount||0)+1; this.disabled=true;
        this.textContent='60 秒后重发'; notice.textContent='验证码已发送'">获取验证码</button><p id=notice></p></form>"""
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = _Session(resources)
        first = worker.start(site)
        account = ref(first, "手机号/邮箱")
        origin = worker.inspect(username_ref=account)
        filled = worker.fill_private("synthetic", None, origin, username_ref=account, login_method="verification_code")
        assert not worker.code_fields()
        sent = worker.action("click", ref(filled, "获取验证码"))
        refs = sent["otp_input"]["refs"]
        assert sent["otp_input"]["state"] == "ready" and refs == [ref(sent, "请输入验证码")]
        assert sent["otp_input"]["waited_seconds"] >= 0
        with pytest.raises(BrowserTaskError, match="验证码框不符"):
            worker.inspect_code([ref(sent, "图形验证码")], "wrong-card", origin)
        worker.inspect_code(refs, "private-card", origin)
        worker.fill_code("private-card", "042763", origin)
        after = worker.observe()
        assert "otp_input" not in after and "042763" not in json.dumps(after)
        assert worker._active().locator("#login_captcha").input_value() == "042763"
        assert worker._active().locator("#imageCaptcha").input_value() == "" and worker._active().evaluate("issueCount") == 1


@pytest.mark.browser
def test_site_rejection_precedes_existing_code_field(monkeypatch):
    """已有验证码框但站点异步拒绝发送时报告可见错误，不能自动开卡或再次发码。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>验证码登录</title><input autocomplete=username placeholder="账号">
    <label>短信验证码<input></label><p id=error></p>
    <button onclick="window.sends=(window.sends||0)+1; error.textContent='正在发送验证码';
        setTimeout(()=>error.textContent=window.sends===1?'验证码发送失败':'验证码已发送',200)">获取验证码</button>"""
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = _Session(resources)
        first = worker.start(site)
        account = ref(first, "账号")
        origin = worker.inspect(username_ref=account)
        filled = worker.fill_private("synthetic", None, origin, username_ref=account, login_method="verification_code")
        sent = worker.action("click", ref(filled, "获取验证码"))
        assert sent["otp_input"]["state"] == "send_error" and "失败" in sent["otp_input"]["reason"]
        retry = worker.observe()
        assert "otp_input" not in retry
        with pytest.raises(BrowserTaskError, match="本次已操作发码"):
            worker.action("click", ref(retry, "获取验证码"))
        resent = worker.action("resend_code", ref(retry, "获取验证码"))
        assert resent["otp_input"]["state"] == "ready" and worker._active().evaluate("sends") == 2


@pytest.mark.browser
def test_waits_for_delayed_labelled_code_instead_of_using_unrelated_inputs(monkeypatch):
    """两个无关候选或只读框不触发自动开卡；原页迟到的 ARIA 关联字段可接收验证码。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>用户登录</title><input autocomplete=username placeholder="账号"><div id=box>
    <label>短信验证码<input></label><label>邮箱验证码<input></label></div>
    <button onclick="window.sent=(window.sent||0)+1">获取验证码</button>"""
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = _Session(resources)
        first = worker.start(site)
        account = ref(first, "账号")
        origin = worker.inspect(username_ref=account)
        selected = worker.fill_private("synthetic", None, origin, username_ref=account, login_method="verification_code")
        waiting = worker.action("click", ref(selected, "获取验证码"))
        assert waiting["otp_input"]["state"] == "waiting" and waiting["otp_input"]["waited_seconds"] >= 3
        worker._active().evaluate("""() => {
          box.innerHTML='<span id="hint">短信验证码</span><input aria-labelledby="hint" readonly>';
          setTimeout(() => box.querySelector('input').readOnly=false, 200);
        }""")
        ready = worker.observe(restart=True)
        assert ready["otp_input"]["state"] == "ready" and ready["otp_input"]["refs"] == [ref(ready, "短信验证码")]
        assert worker._active().evaluate("sent") == 1


@pytest.mark.browser
def test_code_card_fill_is_private_and_duplicate_receipts_do_not_retype(monkeypatch):
    """卡片回执重试只填一次；站点把验证码回显在页面或存储时也不会带进观察和导出。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>登录</title><label>手机号<input type=tel></label>
    <label>短信验证码<input autocomplete=one-time-code oninput="
      count.textContent=Number(count.textContent)+1;display.textContent=this.value;
      localStorage.setItem('lastDraft',this.value);localStorage.setItem('role','test')"></label>
    <p id=count>0</p><p id=display></p><button>获取验证码</button>"""
    with website({"/": (200, {}, markup)}) as (site, _), running(site) as (handle, first):
        assert not code_fields(handle) and first["code_request_available"]
        uid = ref(first, "手机号")
        origin = inspect_private(handle, username_ref=uid)
        filled = fill_private(handle, username_ref=uid, username="synthetic", password=None,
                              expected_origin=origin, login_method="verification_code")
        refs = code_fields(handle)
        assert refs == [ref(filled, "短信验证码")]
        with pytest.raises(BrowserTaskError, match="页面不符"):
            inspect_code(handle, refs, "test-card", "https://other.example.test")
        assert inspect_code(handle, refs, "test-card", origin) == origin
        with pytest.raises(BrowserTaskError, match="变化"):
            fill_code(handle, "other-card", "never-used", origin)
        code = "0" + secrets.token_hex(4)
        fill_code(handle, "test-card", code, origin)
        result = browser_action(handle, "observe")
        fill_code(handle, "test-card", code, origin)
        assert "〔私密〕" in result["snapshot"] and code not in json.dumps(result)
        assert re.search(r'paragraph .*: "1"$', browser_action(handle, "observe")["snapshot"], re.M)
        assert export_state(handle)["origins"][0]["localStorage"] == [{"name": "role", "value": "test"}]


@pytest.mark.browser
def test_segmented_code_card_rejects_replaced_field_and_preserves_leading_zero(monkeypatch):
    """分格填码保留前导零；卡片等待时控件被替换，就不向新元素继续填写。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>登录</title><label>手机号<input type=tel></label>
    <fieldset><legend>邮箱验证码</legend><input maxlength=1><input maxlength=1><input maxlength=1><input maxlength=1></fieldset>
    <label>图片验证码<input name=captcha></label>"""
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = _Session(resources)
        first = worker.start(site)
        uid = ref(first, "手机号")
        origin = worker.inspect(username_ref=uid)
        worker.fill_private("synthetic", None, origin, username_ref=uid, login_method="verification_code")
        refs = worker.code_fields()
        assert len(refs) == 4
        page = worker._active()
        page.locator("fieldset").evaluate("""fieldset => {
            const extra = fieldset.cloneNode(true);
            extra.id = 'second-group';
            extra.querySelector('legend').textContent = '短信验证码';
            fieldset.after(extra);
        }""")
        worker.observe()
        assert worker.code_fields() == []
        page.locator("#second-group").evaluate("fieldset => fieldset.remove()")
        worker.observe()
        refs = worker.code_fields()
        worker.inspect_code(refs, "old-card", origin)
        fields = worker._active().locator("fieldset input")
        fields.first.evaluate("el => el.replaceWith(el.cloneNode())")
        with pytest.raises(BrowserTaskError, match="变化"):
            worker.dispatch("fill_code", {"card_id":"old-card", "code":"0813", "expected_origin":origin})
        assert fields.first.input_value() == ""
        worker.observe()
        worker.inspect_code(worker.code_fields(), "new-card", origin)
        with pytest.raises(BrowserTaskError, match="格数"):
            worker.fill_code("new-card", "123", origin)
        worker.fill_code("new-card", "0813", origin)
        assert fields.evaluate_all("els => els.map(el => el.value).join('')") == "0813"


@pytest.mark.browser
@pytest.mark.parametrize("automatic", [False, True])
def test_code_login_submission_is_not_repeated_on_delayed_result(monkeypatch, automatic):
    """无论站点在填码后自动提交还是由 Agent 点击，延迟显示的同一表单只登录一次。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    trigger = "this.form.requestSubmit()" if automatic else ""
    markup = f"""<meta charset=utf-8><title>登录</title>
    <form onsubmit="event.preventDefault();receipt.textContent='登录请求 '+(++window.attempts)">
    <label>手机号<input type=tel></label><label>短信验证码<input autocomplete=one-time-code oninput="{trigger}"></label>
    <button type=submit>登录</button></form><p id=receipt></p><script>window.attempts=0</script>"""
    with website({"/": (200, {}, markup)}) as (site, _), running(site) as (handle, first):
        uid = ref(first, "手机号")
        origin = inspect_private(handle, username_ref=uid)
        page = fill_private(handle, username_ref=uid, username="synthetic", password=None,
                            expected_origin=origin, login_method="verification_code")
        inspect_code(handle, [ref(page, "短信验证码")], "test-submit-card", origin)
        fill_code(handle, "test-submit-card", "082036", origin)
        page = browser_action(handle, "observe")
        if not automatic:
            page = browser_action(handle, "click", ref=ref(page, "登录"))
        with pytest.raises(BrowserTaskError, match="已尝试提交登录"):
            browser_action(handle, "click", ref=ref(page, "登录"))
        assert "登录请求 1" in browser_action(handle, "observe")["snapshot"]


@pytest.mark.browser
def test_refresh_business_results_is_not_a_code_resend(monkeypatch):
    """普通页面用于刷新结果的“重新获取”由用户正常操作，不受验证码重发限制。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = '<meta charset=utf-8><h1>公开记录</h1><button onclick="this.textContent=\'刷新完成\'">重新获取</button>'
    with website({"/": (200, {}, markup)}) as (site, _), running(site) as (handle, first):
        assert not first.get("code_request_control")
        page = browser_action(handle, "click", ref=ref(first, "重新获取"))
        assert "刷新完成" in page["snapshot"]


@pytest.mark.browser
def test_popup_during_tab_title_read_is_observed_next_time(monkeypatch):
    """获取标签标题时网站恰好打开弹窗，当前观察可完成，下一次能进入新标签。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = "<meta charset=utf-8><title>入口</title>"
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = _Session(resources)
        worker.start(site)
        page = worker._active()
        title = page.title

        def open_popup_then_title():
            """在真实驱动读取标题期间派发弹窗事件，固定复现回调更新标签表的时机。"""
            monkeypatch.setattr(page, "title", title)
            with worker.context.expect_page() as opened:
                page.evaluate("window.open('/')")
            opened.value.wait_for_load_state()
            return title()

        monkeypatch.setattr(page, "title", open_popup_then_title)
        worker.observe()
        assert len(worker.observe()["tabs"]) == 2


@pytest.mark.browser
def test_observed_login_choices_and_single_code_request(monkeypatch):
    """真实页面展开前后候选不同，私有卡选定身份前不能发码，重放普通点击也不会再发。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>登录</title><input autocomplete=username aria-label=手机号>
    <input type=password aria-label=密码><button onclick="this.hidden=true;alt.hidden=false">其他登录方式</button>
    <div id=alt hidden><button onclick="this.hidden=true;send.hidden=false;document.querySelector('[type=password]').hidden=true">
    使用动态凭据</button><button id=send hidden onclick="fetch('/issue')">获取验证码</button></div>"""
    with website({"/": (200, {}, markup), "/issue": (200, {}, "")}) as (site, visits), running(site) as (handle, first):
        options = login_options(handle)
        assert options["methods"] == ["password"] and options["active_method"] == "password" and options["more_options"]
        second = browser_action(handle, "click", ref=ref(first, "其他登录方式"))
        hints = {"verification_code": ref(second, "使用动态凭据")}
        assert login_options(handle, method_refs=hints)["methods"] == ["password", "verification_code"]
        chosen = select_login_method(handle, "verification_code")
        code = browser_action(handle, "click", ref=ref(chosen, "使用动态凭据"))
        assert login_options(handle)["active_method"] == "verification_code"
        with pytest.raises(BrowserTaskError, match="确认登录方式与账号"):
            browser_action(handle, "click", ref=ref(code, "获取验证码"))
        username_ref = ref(code, "手机号")
        origin = inspect_private(handle, username_ref=username_ref)
        ready = fill_private(handle, username_ref=username_ref, username="synthetic", password=None,
                             expected_origin=origin, login_method="verification_code")
        after = browser_action(handle, "click", ref=ref(ready, "获取验证码"))
        with pytest.raises(BrowserTaskError, match="本次已操作发码"):
            browser_action(handle, "click", ref=ref(after, "获取验证码"))
        assert visits.count(("GET", "/issue")) == 1


@pytest.mark.browser
def test_private_iframe_and_popup_are_observed_without_credentials(monkeypatch):
    """同一真实浏览器能跨源填写嵌入字段、保留跳转，回显和普通动作均不泄露账密。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    username, password = secrets.token_hex(10), secrets.token_hex(12)
    form = """<meta charset=utf-8><title>身份服务</title><form>
        <label>账号<input autocomplete=username oninput="document.title=this.value"></label>
        <label>密码<input type=password oninput="echo.textContent=this.value"></label>
        <button type=button onclick="this.textContent='表单已提交'">登录</button><div id=echo></div></form>"""
    with website({"/": (200, {}, form)}) as (auth, _):
        portal = f'<h1>Portal</h1><iframe src="{auth}"></iframe><a target="_blank" href="/query">报表</a>'
        with website({"/": (200, {}, "<meta charset=utf-8>" + portal),
                      "/query": (200, {}, "<meta charset=utf-8><h1>申请查询</h1>")}) as (site, _):
            with running(site) as (handle, observed):
                for _ in range(10):
                    if 'textbox "密码"' in observed["snapshot"]:
                        break
                    observed = browser_action(handle, "observe")
                account_ref, pass_ref = ref(observed, "账号"), ref(observed, "密码")
                with pytest.raises(BrowserTaskError, match="身份卡"):
                    browser_action(handle, "fill", ref=pass_ref, value="公开输入")
                assert inspect_private(handle, username_ref=account_ref, password_ref=pass_ref) == auth
                with pytest.raises(BrowserTaskError, match="变化"):
                    fill_private(handle, username_ref=account_ref, password_ref=pass_ref,
                                 username=username, password=password, expected_origin=site)
                filled = fill_private(handle, username_ref=account_ref, password_ref=pass_ref,
                                      username=username, password=password, expected_origin=auth)
                reply = json.dumps(filled, ensure_ascii=False)
                assert username not in reply and password not in reply
                clicked = browser_action(handle, "click", ref=ref(filled, "登录"))
                assert "表单已提交" in clicked["snapshot"]
                reply = json.dumps(clicked, ensure_ascii=False)
                assert username not in reply and password not in reply
                assert password not in clean_method(handle, f"查询 {username} {password} 后查看状态")
                assert clicked["performed"] == {"action": "click", "role": "button", "name": "登录"}
                with pytest.raises(BrowserTaskError, match="变化"):
                    browser_action(handle, "click", ref=account_ref)
                popup = browser_action(handle, "click", ref=ref(clicked, "报表"))
                for _ in range(10):
                    if len(popup["tabs"]) == 2 and "申请查询" in popup["snapshot"]:
                        break
                    popup = browser_action(handle, "observe")
                assert len(popup["tabs"]) == 2 and "申请查询" in popup["snapshot"]
                original = browser_action(handle, "select_tab", tab=observed["tab"])
                assert "Portal" in original["snapshot"] and original["tab"] != popup["tab"]


@pytest.mark.browser
def test_browser_session_isolation_and_selected_account_restore(monkeypatch):
    """两个任务各自隔离；只有可信端显式恢复的账号能读到之前的登录态。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    page = """<meta charset=utf-8><title>记录</title><h1 id=result></h1>
    <button onclick="localStorage.setItem('status','选择的身份'); result.textContent='已记住'">选择</button>
    <script>result.textContent=localStorage.getItem('status') ? '身份仍有效' : '未选择身份';</script>"""
    with website({"/": (200, {}, page)}) as (site, _):
        with running(site) as (first, original), running(site) as (second, other):
            with pytest.raises(BrowserTaskError):
                browser_action(dict(first, token=second["token"]), "observe")
            first_result = browser_action(first, "click", ref=ref(original, "选择"))
            assert "已记住" in first_result["snapshot"]
            assert "未选择身份" in other["snapshot"] and "未选择身份" in browser_action(second, "observe")["snapshot"]
            state = export_state(first)
        with running(site, storage_state=state) as (_, restored):
            assert "身份仍有效" in restored["snapshot"]


def test_reused_local_port_cannot_receive_private_fields():
    """原进程已退出、回环端口被他人复用时，未认证的接收者只看见一次性握手。"""
    received = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def fake_server():
            """记录错误接收者能读到的实际字节，在握手阶段给出无效证明。"""
            connection, _ = listener.accept()
            with connection, connection.makefile("rb") as stream:
                received.append(stream.readline())
                connection.sendall(b'{"proof":"invalid","challenge":"fake"}\n')
                received.append(stream.read())

        server = Thread(target=fake_server, daemon=True)
        server.start()
        handle = {"pid": 1, "token": secrets.token_hex(24), "port": listener.getsockname()[1]}
        private = secrets.token_hex(20)
        with pytest.raises(BrowserTaskError):
            fill_private(handle, password_ref="s1:e1", expected_origin="https://example.test",
                         username="synthetic", password=private)
        server.join(timeout=3)
    assert len(received) == 2 and received[1] == b""
    assert private.encode() not in received[0] and handle["token"].encode() not in received[0]


@pytest.mark.browser
def test_split_login_and_query_method_remove_only_real_inputs(monkeypatch):
    """表单按步骤出现时在同页继续，保存查询方法时移除实际查询条件。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>登录</title><h1>登录</h1>
    <input type=email aria-label="邮箱"><button onclick="this.hidden=true; next.hidden=false">继续</button>
    <section id=next hidden><input type=password aria-label="口令"></section>
    <form><label>业务编号<input type=search></label></form>"""
    with website({"/": (200, {}, markup)}) as (site, _), running(site) as (handle, first):
        uid, password, number = secrets.token_hex(12), secrets.token_hex(14), "NO-293831"
        uref = ref(first, "邮箱")
        origin = inspect_private(handle, username_ref=uref)
        filled = fill_private(handle, username_ref=uref, username=uid, password=password, expected_origin=origin)
        second = browser_action(handle, "click", ref=ref(filled, "继续"))
        pref = ref(second, "口令")
        assert inspect_private(handle, password_ref=pref) == origin
        last = fill_private(handle, password_ref=pref, username=uid, password=password, expected_origin=origin)
        searched = browser_action(handle, "fill", ref=ref(last, "业务编号"), value=number)
        assert searched["performed"]["name"] == "业务编号"
        assert clean_method(handle, f"输入 {number}，查看业务编号") == "输入 〔查询条件〕，查看业务编号"


@pytest.mark.browser
def test_another_client_restores_selected_state_on_same_protected_get(monkeypatch):
    """另一进程恢复可信会话后，原标签页重开先前点击且被重定向的 GET 详情。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    username, password = secrets.token_hex(12), secrets.token_hex(14)
    with DemoServer(("127.0.0.1", 0), "normal", 120, username, password) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            site = f"http://127.0.0.1:{server.server_port}"
            token = server.issue_session("active", "", account=username)
            state = {"cookies": [{"name": COOKIE_NAME, "value": token, "domain": "127.0.0.1", "path": "/",
                                  "httpOnly": True, "secure": False, "sameSite": "Strict", "expires": -1}],
                     "origins": []}
            with running(site) as (handle, first):
                login = browser_action(handle, "click", ref=ref(first, "DEMO-001"))
                uref, pref = ref(login, "账号"), ref(login, "密码")
                assert inspect_private(handle, username_ref=uref, password_ref=pref) == site
                code = ("import json,sys; from webtest_atlas.agent_browser import restore_session; "
                        "d=json.load(sys.stdin); print(json.dumps(restore_session(**d)))")
                env = os.environ.copy()
                env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
                client = subprocess.run([sys.executable, "-c", code], input=json.dumps({
                    "handle": handle, "storage_state": state, "secrets": [username, password]}),
                    capture_output=True, check=True, text=True, timeout=30, env=env)
                restored = json.loads(client.stdout)
                assert restored["tab"] == first["tab"] and "申请详情 · 经办视图" in restored["snapshot"]
                assert all(secret not in client.stdout for secret in (username, password, token))
                assert "申请详情 · 经办视图" in browser_action(handle, "observe")["snapshot"]
                with pytest.raises(BrowserTaskError, match="变化"):
                    browser_action(handle, "click", ref=pref)
        finally:
            server.shutdown()
            thread.join()
