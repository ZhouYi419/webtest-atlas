"""用站点实收核对浏览器异步动作、协议授权及更正后的业务结果。"""
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import pytest

from test_agent_browser import ref
from test_browser_controls import FIELDS, login_page
from test_details import current_ref
from test_landing import website
from webtest_atlas.agent_browser import _Session
from webtest_atlas.agent_transport import ControlDenied
from webtest_atlas.browser_tasks import start_task, step_task
from webtest_atlas.private_account_refs import handle_account_ref
from webtest_atlas.store import Store
from webtest_atlas.task_accounts import private_task

pytestmark = pytest.mark.browser


def test_login_stats_before_late_post(monkeypatch):
    """统计先返回不能截断后续提交，更不能把统计回执当成业务结果。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = f"""<form onsubmit="return false">{FIELDS}
        <button type=button onclick="fetch('/metrics',{{method:'POST'}});
        setTimeout(()=>fetch('/session',{{method:'POST'}}).then(()=>document.body.innerText='资料已到达'),850)">登录</button></form>"""
    with login_page(markup) as (worker, filled, visits):
        result = worker.action("submit_login", ref(filled, "登录"))
        worker._active().wait_for_function("document.body.innerText.includes('资料已到达')", timeout=2500)
        assert visits.count(("POST", "/session")) == visits.count(("POST", "/metrics")) == 1
        assert result["login_transport"]["state"] == "multiple"


@pytest.mark.parametrize("code,status", [(True, 200), (True, 429), (False, 200)])
def test_deferred_operation_reaches_site(monkeypatch, code, status):
    """输入框已出现、查询条件已填好时仍要检查延迟请求实际抵达。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    inner = ('<input autocomplete=username aria-label=账号><input autocomplete=one-time-code aria-label=验证码>'
             if code else '<input type=search aria-label=条件>')
    label = "获取验证码" if code else "查询"
    markup = f"""<form role={'form' if code else 'search'}>{inner}
        <button type=button onclick="setTimeout(()=>fetch('/target',{{method:'POST'}})
        .then(()=>document.querySelector('output').innerText='回执'),{1650 if code else 850})">{label}</button></form>
        <output></output>"""
    with website({"/": (200, {}, markup), "/target": (status, {}, "")}) as (site, visits), ExitStack() as stack:
        worker = _Session(stack)
        first = worker.start(site, login_method="verification_code" if code else None, explore=True)
        if code:
            box = ref(first, "账号")
            origin = worker.inspect(username_ref=box)
            first = worker.fill_private("demo-only", None, origin, username_ref=box)
        else:
            first = worker.action("fill", ref(first, "条件"), "demo")
        page = worker._active()
        page.evaluate("window.savedAPIs = [fetch, XMLHttpRequest.prototype.send, setTimeout, clearTimeout]")
        result = worker.action("send_code" if code else "click", ref(first, label))
        assert visits.count(("POST", "/target")) == 1
        assert "回执" in result["snapshot"]
        if code:
            assert result["otp_input"]["state"] == ("ready" if status == 200 else "send_error")
            assert result["code_transport"] == {"state": "response", "http_status": status}
            assert "login_transport" not in result
        # 本次观察结束后，页面 API 应还原，探索也不能借上一动作再发无关请求。
        assert page.evaluate("[fetch, XMLHttpRequest.prototype.send, setTimeout, clearTimeout].every((fn,i)=>fn===savedAPIs[i])")
        assert page.evaluate("fetch('/other', {method:'POST'}).then(()=>false,()=>true)")
        assert ("POST", "/other") not in visits


@pytest.mark.parametrize("disabled,mixed", [(False, False), (True, False), (False, True)])
def test_visible_agreement_label(monkeypatch, disabled, mixed):
    """仅激活可见、可用、仅包含协议的关联标签。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    title = "同意用户协议" + ("并订阅营销通知" if mixed else "")
    markup = f"""<form>{FIELDS}<label><input type=checkbox style="opacity:0;position:absolute"
        {'disabled' if disabled else ''}><span>{title}</span></label><button>登录</button></form>"""
    with login_page(markup) as (worker, filled, _):
        if disabled or mixed:
            with pytest.raises(ControlDenied):
                worker.action("click", ref(filled, title))
        else:
            worker.action("click", ref(filled, title))
        assert worker._active().get_by_role("checkbox").is_checked() == (not disabled and not mixed)


@pytest.mark.parametrize("expired", [False, True])
def test_correct_wrong_identifier_in_same_task(tmp_path, monkeypatch, expired):
    """未验证的本次账号能在原任务更正，失效后不接收新输入。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    page = """<form onsubmit="return false"><label>账号<input id=u autocomplete=username
        onblur="msg.innerText=this.value.length===11?'':'帐号格式错误!'"></label><label>密码<input id=p type=password></label>
        <button type=button onclick="if(u.value.length===11 && p.value==='new-demo')
        fetch('/profile',{method:'POST'}).then(()=>document.body.innerText='资料已加载')">登录</button><p id=msg></p></form>"""
    with website({"/": (200, {}, page), "/profile": (200, {}, "")}) as (site, visits):
        request = {"session": "fixture", "action": "reserve_account_ref", "identifier": "1" * 12,
                   "password": "old-demo", "entry_url": site + "/"}
        key = handle_account_ref(store, request)["account_ref"]
        first = start_task(store, url=site + "/", environment="测试环境", login=True, account_ref=key,
                           mode="explore", goal="查看个人资料")
        run = first["run_id"]

        def local(action, **values):
            """以本机隔离会话读写当前测试卡。"""
            return private_task(store, {"action": action, "session": "fixture", **values}, run)

        def fields(view):
            """按实时快照定位两项，不能复用旧引用。"""
            return {k: current_ref(view, "textbox", name) for k, name in
                    (("username_ref", "账号"), ("password_ref", "密码"))}

        try:
            local("bind_browser")
            filled = step_task(store, run, "credentials", **fields(first))
            step_task(store, run, "correct_account", value="帐号格式错误!", **fields(filled))
            card = local("card")
            assert card["status"] == "input" and card["identifier_error"] and card["edit_identifier"]
            if expired:
                with store._transaction() as db:
                    db.execute("UPDATE exploration_runs SET deadline_at=? WHERE run_id=?",
                               ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), run))
                assert local("card")["status"] == "expired"
            result = local("submit", card_id=card["card_id"], method="password",
                           username="1" * 11, password="new-demo")
            if expired:
                assert result["status"] == "expired" and not result.get("resume_browser")
                assert ("POST", "/profile") not in visits
                return
            assert result["resume_browser"]
            updated = step_task(store, run, "observe")
            result = step_task(store, run, "submit_login", ref=current_ref(updated, "button", "登录"))
            assert "资料已加载" in result["observation"]["snapshot"]
            assert result["run_id"] == run and visits.count(("POST", "/profile")) == 1
        finally:
            step_task(store, run, "stop_exploration")


@pytest.mark.parametrize("expired", [False, True])
def test_resume_preserves_login_method_without_copying_input(tmp_path, monkeypatch, expired):
    """停止与到期均沿用原登录方式，旧卡失效，新卡仍要求在本机确认身份。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    markup = f"<form>{FIELDS}<button>登录</button></form>"
    session = {"session": "resume-fixture"}
    with website({"/": (200, {}, markup)}) as (site, visits):
        first = start_task(store, url=site + "/", environment="测试环境", login=True,
                           login_method="password", mode="explore", goal="核对本人资料")
        run = first["run_id"]
        private_task(store, {**session, "action": "bind_browser"}, run)
        step_task(store, run, "choose_login")
        card = private_task(store, {**session, "action": "card"}, run)
        assert card["fixed_method"] == "password"
        if expired:
            with store._transaction() as db:
                db.execute("UPDATE exploration_runs SET deadline_at=? WHERE run_id=?",
                           ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), run))
        else:
            step_task(store, run, "stop_exploration")
        # 同时覆盖模型只带原编号和复述原登录要求两种调用。
        extra = {"login": True, "login_method": "password"} if expired else {}
        resumed = start_task(store, mode="explore", resume_run_id=run, **extra)
        second = resumed["run_id"]
        try:
            assert second != run and resumed["resumed_from"]["run_id"] == run
            assert private_task(store, {**session, "action": "card"}, run)["status"] == "closed"
            private_task(store, {**session, "action": "bind_browser"}, second)
            step_task(store, second, "choose_login")
            fresh = private_task(store, {**session, "action": "card"}, second)
            assert fresh["card_id"] != card["card_id"] and fresh["explicit_method"]
            assert fresh["fixed_method"] == "password" and fresh["selected"] is None
            assert not any(method == "POST" for method, _ in visits)
        finally:
            step_task(store, second, "stop_exploration")
