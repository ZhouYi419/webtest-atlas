"""在独立回环站核对验证码登录、私有验证码卡和原任务自动续办。"""

import json
import os
import secrets
from contextlib import ExitStack

import pytest

from test_details import card, current_ref, deployment
from test_landing import website
from webtest_atlas import agent_browser, task_accounts
from webtest_atlas.browser_tasks import finish_task, start_task, step_task
from webtest_atlas.site_config import SiteConfigError, _seal
from webtest_atlas.store import Store


@pytest.mark.browser
@pytest.mark.parametrize("existing", [False, True])
def test_code_login_uses_only_identifier_and_confirms_live_page(tmp_path, monkeypatch, existing):
    """首次与已有身份都在私有卡提供验证码，重复提交不重发并从真实受保护页核实登录。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    phone = "188" + str(secrets.randbelow(10**8)).zfill(8)
    code = str(100000 + secrets.randbelow(900000))
    password = secrets.token_hex(16)
    login = """<meta charset=utf-8><title>测试登录</title><h1>验证码登录</h1>
    <label>手机号<input type=tel name=phone></label>
    <button onclick="fetch('/issue',{method:'POST'}).then(() => sent.hidden=false)">获取验证码</button>
    <p id=sent hidden>验证码已发送</p>
    <input type=text id=login-captcha placeholder="请输入验证码" oninput="echo.textContent=this.value"><p id=echo></p>
    <label><input type=checkbox>同意用户协议</label>
    <button onclick="if (document.querySelector('[type=checkbox]').checked && !document.querySelector('#sent').hidden &&
        document.getElementById('login-captcha').value === 'CODE') {
        localStorage.setItem('signed','yes'); location.href='/private'; }">登录</button>
    <script>if(localStorage.getItem('signed')) location.replace('/private')</script>""".replace("CODE", code)
    with website({"/": (200, {}, login), "/issue": (200, {}, ""),
                  "/private": (200, {}, "<meta charset=utf-8><h1>受保护的任务列表</h1>")}) as (origin, visits), ExitStack() as stack:
        # 使用正式 worker 分派和真实 Chromium，验证码只由私有卡传给本机浏览器。
        worker = agent_browser._Session(stack)
        monkeypatch.setattr(agent_browser, "launch_worker", lambda: {"pid": os.getpid()})
        monkeypatch.setattr(agent_browser, "call_worker", lambda handle, operation, **args: worker.dispatch(operation, args))
        account_id = "synthetic-remembered"
        previous_password = _seal({"password": password, "login": origin}, account_id + "/password")
        if existing:
            target, _ = deployment(store, url=origin, environment="测试环境")
            state = {"cookies": [], "origins": [{"origin": origin, "localStorage": [{"name": "signed", "value": "yes"}]}]}
            with store._transaction() as db:
                db.execute("""INSERT INTO deployment_accounts(account_id,deployment_id,number,username,credentials,session)
                              VALUES(?,?,1,?,?,?)""", (account_id, target["deployment_id"], _seal({"name": phone}, account_id + "/name"),
                              previous_password, _seal(state, account_id + "/session")))
        unseal = task_accounts._unseal

        def identifier_or_task_field(blob, purpose):
            """即使库中有密码，验证码链路也不应解密它。"""
            assert not purpose.endswith("/password")
            return unseal(blob, purpose)

        monkeypatch.setattr(task_accounts, "_unseal", identifier_or_task_field)
        started = start_task(store, url=origin, environment="测试环境", login=True, login_method="verification_code")
        run = started["run_id"]
        assert started["observation"]["login_method"] == "verification_code"
        assert "获取验证码" in started["observation"]["snapshot"] and ("GET", "/private") not in visits
        account_ref = current_ref(started, "textbox", "手机号")
        code_ref = current_ref(started, "textbox", "请输入验证码")
        with pytest.raises(agent_browser.BrowserTaskError, match="身份卡"):
            step_task(store, run, "fill", ref=account_ref, value="仅供测试")
        with pytest.raises(agent_browser.BrowserTaskError, match="验证码|人工验证"):
            step_task(store, run, "fill", ref=code_ref, value="仅供测试")
        with pytest.raises(agent_browser.BrowserTaskError, match="验证码登录"):
            step_task(store, run, "credentials", password_ref=code_ref)
        assert step_task(store, run, "credentials", username_ref=account_ref)["needs_account_input"]
        card(store, run, "bind_browser")
        private = card(store, run, "card")
        assert private["fixed_method"] == "verification_code" and not private["need_password"]
        values = {"account": account_id} if existing else {"username": phone}
        with pytest.raises(SiteConfigError, match="只需提供"):
            card(store, run, "submit", **values, password=password)
        assert card(store, run, "submit", **values)["resume_browser"]
        filled = step_task(store, run, "observe")
        sent = step_task(store, run, "click", ref=current_ref(filled, "button", "获取验证码"))
        page = worker._active()
        page.get_by_text("验证码已发送").wait_for()
        assert page.get_by_label("手机号").input_value() == phone
        assert sent["status"] == "waiting" and sent["needs_account_input"] and sent["needs_verification_code"]
        challenge = card(store, run, "card")
        assert challenge["purpose"] == "verification_code" and challenge["card_id"] != private["card_id"]
        assert finish_task(store, run, "authenticated", "受保护的任务列表")["needs_verification_code"]
        assert step_task(store, run, "request_code", ref=code_ref)["needs_verification_code"]
        assert card(store, run, "card")["card_id"] == challenge["card_id"]
        assert card(store, run, "submit", card_id=private["card_id"], code=code)["status"] == "stale_card"
        with pytest.raises(SiteConfigError, match="不属于当前对话"):
            card(store, run, "submit", session="另一对话", code=code)
        assert card(store, run, "submit", code=code)["resume_browser"]
        assert card(store, run, "submit", card_id=challenge["card_id"], code=code)["resume_browser"]
        echoed = step_task(store, run, "observe")
        assert "〔私密〕" in echoed["observation"]["snapshot"]
        accepted = step_task(store, run, "click", ref=current_ref(echoed, "checkbox", "同意用户协议"))
        step_task(store, run, "click", ref=current_ref(accepted, "button", "登录"))
        page.get_by_role("heading", name="受保护的任务列表").wait_for()
        complete = finish_task(store, run, "authenticated", "受保护的任务列表")
        assert complete["status"] == "authenticated" and complete["run_id"] == run
        assert visits.count(("POST", "/issue")) == 1
        with store._transaction(mode="ro") as db:
            saved = db.execute("SELECT * FROM deployment_accounts").fetchone()
            assert saved["session"] and (saved["credentials"] == previous_password if existing else saved["credentials"] is None)
            assert [r["account_id"] for r in task_accounts.available_accounts(db, saved["deployment_id"])] == [saved["account_id"]]
        public = json.dumps([started, filled, sent, echoed, complete], ensure_ascii=False)
        for value in (phone, password, code):
            assert value not in public
            assert value.encode() not in (tmp_path / "atlas.sqlite3").read_bytes()
