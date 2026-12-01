"""用本机合成页验证运行浏览器的操作引用、私有填写、现场保护与隔离。"""

import json
import os
import re
import secrets
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import pytest

from examples.demo_server import COOKIE_NAME, DemoServer
from test_landing import website
from webtest_atlas.agent_browser import (
    BrowserTaskError, browser_action, clean_method, close_browser, export_state, fill_private, inspect_private, start_browser,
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
