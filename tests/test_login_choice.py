"""核对登录选择卡、逐步出现的方式与同名身份在同一浏览器运行中的真实结果。"""

import os
from contextlib import ExitStack

import pytest

from test_details import card, current_ref
from test_landing import website
from webtest_atlas import agent_browser
from webtest_atlas.browser_tasks import finish_task, start_task, step_task
from webtest_atlas.site_config import SiteConfigError, _seal
from webtest_atlas.store import Store


@pytest.mark.browser
@pytest.mark.parametrize("confirm_login", [False, True])
def test_account_first_then_method_in_original_run(tmp_path, monkeypatch, confirm_login):
    """账号先行的站点先补身份；方式出现后仅选方式及缺失密码，所有步骤留在原运行。"""
    page = """<meta charset=utf-8><title>测试门户登录</title><h1>登录</h1>
    <div id=one><label>账号<input autocomplete=username></label>
      <button onclick="one.hidden=true;two.hidden=false">下一步</button></div>
    <div id=two hidden><button onclick="secret.hidden=false">密码登录</button><button>验证码登录</button>
      <div id=secret hidden><label>密码<input type=password></label>
        <button onclick="location.href='/office'">登录</button></div></div>"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    with website({"/": (200, {}, page), "/office": (200, {}, "<meta charset=utf-8><h1>当前审批队列</h1>")}) as (origin, _), ExitStack() as stack:
        worker = agent_browser._Session(stack)
        monkeypatch.setattr(agent_browser, "launch_worker", lambda: {"pid": os.getpid()})
        monkeypatch.setattr(agent_browser, "call_worker", lambda handle, operation, **args: worker.dispatch(operation, args))
        started = start_task(store, url=origin, environment="测试环境", login=True)
        run = started["run_id"]
        card(store, run, "bind_browser")
        wait = step_task(store, run, "credentials", username_ref=current_ref(started, "textbox", "账号"))
        assert wait["needs_account_input"]
        first = card(store, run, "card")
        assert first["identifier_step"] and not first["methods"]
        card(store, run, "submit", username="test@example.test", alias="运营账号")
        filled = step_task(store, run, "observe")
        assert "test@example.test" not in filled["observation"]["snapshot"]
        step_task(store, run, "click", ref=current_ref(filled, "button", "下一步"))
        assert step_task(store, run, "choose_login")["needs_account_input"]
        choices = card(store, run, "card")
        assert choices["selected"] and set(choices["methods"]) == {"password", "verification_code"}
        assert not choices["fixed_method"] and len(choices["accounts"]) == 1
        with pytest.raises(SiteConfigError, match="卡已更新"):
            card(store, run, "submit", card_id=first["card_id"], method="password", account=choices["selected"], password="synthetic-pwd")
        card(store, run, "submit", method="password", account=choices["selected"], password="synthetic-pwd")
        chosen = step_task(store, run, "observe")
        assert chosen["observation"]["login_method"] == "password"
        opened = step_task(store, run, "click", ref=current_ref(chosen, "button", "密码登录"))
        filled = step_task(store, run, "credentials", password_ref=current_ref(opened, "textbox", "密码"))
        assert not filled.get("needs_account_input")
        assert worker._active().get_by_label("密码", exact=True).input_value() == "synthetic-pwd"
        step_task(store, run, "click", ref=current_ref(filled, "button", "登录"))
        with pytest.raises(SiteConfigError, match="auth_evidence"):
            finish_task(store, run, "found", "当前审批队列")
        with pytest.raises(SiteConfigError, match="页面不符"):
            finish_task(store, run, "found", "当前审批队列", auth_evidence="上一页的标志")
        opts = {"auth_evidence": "当前审批队列"} if confirm_login else {"auth_unconfirmed": "没有可复核的登录身份标志"}
        result = finish_task(store, run, "found", "当前审批队列", **opts)
        assert result["status"] == "read" and bool(result["authenticated"]) == confirm_login
        with store._transaction(mode="ro") as db:
            row = db.execute("SELECT last_method,last_run,alias FROM deployment_accounts").fetchone()
            if confirm_login:
                assert row["last_method"] == "password" and row["last_run"] == run and row["alias"]
            else:
                assert tuple(row) == (None,None,None) and "登录尚未核实" in result["reason"]
                assert not db.execute("SELECT 1 FROM query_methods WHERE source_run=?", (run,)).fetchone()


@pytest.mark.browser
def test_selected_identity_survives_late_personal_verification(tmp_path, monkeypatch):
    """身份卡打开后站点要求本人验证，暂停期间不记为已填；原窗口恢复后只沿用先前选择。"""
    page = """<meta charset=utf-8><title>测试门户</title><form><label>账号<input autocomplete=username></label>
      <label>密码<input type=password></label></form><dialog id=gate>请在手机上确认登录请求</dialog>"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    with website({"/": (200, {}, page)}) as (origin, _), ExitStack() as stack:
        worker = agent_browser._Session(stack)
        monkeypatch.setattr(agent_browser, "launch_worker", lambda: {"pid": os.getpid()})
        monkeypatch.setattr(agent_browser, "call_worker", lambda handle, operation, **args: worker.dispatch(operation, args))
        start = start_task(store, url=origin, environment="测试", login=True, login_method="password")
        run = start["run_id"]
        card(store, run, "bind_browser")
        assert step_task(store, run, "credentials", username_ref=current_ref(start, "textbox", "账号"),
                         password_ref=current_ref(start, "textbox", "密码"))["needs_account_input"]
        card(store, run, "submit", username="demo-account", password="fixture-only")
        window = worker._active()
        window.locator("dialog").evaluate("el => el.showModal()")
        waiting = step_task(store, run, "observe")
        assert waiting["needs_human_verification"] and window.get_by_label("密码").input_value() == ""
        with store._transaction(mode="ro") as db:
            row = db.execute("SELECT used_identity,executed_method,account_id FROM browser_tasks WHERE run_id=?", (run,)).fetchone()
            assert not row["used_identity"] and row["executed_method"] is None and row["account_id"]
        window.locator("dialog").evaluate("el => el.close()")
        ready = step_task(store, run, "observe")
        filled = step_task(store, run, "credentials", username_ref=current_ref(ready, "textbox", "账号"),
                           password_ref=current_ref(ready, "textbox", "密码"))
        assert filled["run_id"] == run and not filled.get("needs_account_input")
        assert window.get_by_label("账号").input_value() == "demo-account"
        assert window.get_by_label("密码").input_value() == "fixture-only"


@pytest.mark.browser
def test_ambiguous_label_only_lists_matching_accounts(tmp_path, monkeypatch):
    """相同别名只列本部署匹配身份；不能改交其他账号，取消仍可恢复此前成功推荐。"""
    page = '<meta charset=utf-8><h1>登录</h1><label>密码<input type=password></label>'
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    with website({"/": (200, {}, page)}) as (origin, _), ExitStack() as stack:
        worker = agent_browser._Session(stack)
        monkeypatch.setattr(agent_browser, "launch_worker", lambda: {"pid": os.getpid()})
        monkeypatch.setattr(agent_browser, "call_worker", lambda handle, operation, **args: worker.dispatch(operation, args))
        with store._transaction() as db:
            dep = store._resolve_entry(db, origin + "/", "测试环境", login=True)["deployment_id"]
            for number, name in enumerate(("运营账号", "运营账号", "审核账号"), 1):
                account = "test-" + str(number)
                db.execute("""INSERT INTO deployment_accounts(account_id,deployment_id,number,username,credentials,alias,last_method,last_verified)
                           VALUES(?,?,?,?,?,?,'password',?)""", (account, dep, number, _seal({"name": account}, account + "/name"),
                           _seal({"password": "test", "login": origin}, account + "/password"), _seal({"alias": name}, account + "/alias"),
                           str(number)))
        run = start_task(store, url=origin, login=True, account_label="运营账号", login_method="password")["run_id"]
        card(store, run, "bind_browser")
        assert step_task(store, run, "choose_login")["needs_account_input"]
        choice = card(store, run, "card")
        assert choice["restricted_accounts"] and {r["id"] for r in choice["accounts"]} == {"test-1","test-2"}
        assert choice["recommended"] == "test-2" and not choice["selected"]
        with pytest.raises(SiteConfigError, match="候选"):
            card(store, run, "submit", account="test-3")
        with pytest.raises(SiteConfigError, match="匹配"):
            card(store, run, "submit", username="other", password="secret")
        assert card(store, run, "skip")["outcome"] == "skipped"
