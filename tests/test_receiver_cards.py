"""DSH 本机确认卡和实际网络之间的登录边界。"""

from contextlib import ExitStack, contextmanager
import secrets

import pytest

from test_agent_browser import ref
from test_auth_receivers import FIELDS, registration
from test_landing import website
from webtest_atlas.agent_browser import _Session
from webtest_atlas.agent_transport import ControlDenied
from webtest_atlas.auth_receivers import receiver_changed


@pytest.fixture(autouse=True)
def headless(monkeypatch):
    """使用独立无头浏览器，不复用个人窗口。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")


def test_new_receiver_warning(tmp_path):
    """在原登录页提示接收方变化，不把其他部署、用途和登录来源的配置当成旧授权。"""
    source = "https://web.example.org"
    db, (_, deployment) = registration(tmp_path, source, "https://first.example.net")
    card = {"source": source, "target": "https://second.example.net", "use": "login"}
    assert receiver_changed(db, deployment, card)
    assert not receiver_changed(db, "other", card)
    assert not receiver_changed(db, deployment, dict(card, source="https://other.example.org"))
    assert not receiver_changed(db, deployment, dict(card, use="issue"))


@contextmanager
def sites(kind):
    """建立相互独立的登录页和接收方，以接收端记录验证是否重复发送。"""
    pages, api = {}, {}
    with website(pages) as (site, _), website(api) as (target, visits):
        headers = {"Access-Control-Allow-Origin": site}
        api["/receive"] = (200, headers, "<main>已进入工作台</main>")
        send = f"fetch('{target}/receive',{{method:'POST',body:new FormData(this.form)}})"
        if kind == "native":
            markup = f'<form method=post action="{target}/receive">{FIELDS}<button>登录</button></form>'
        else:
            code = send + ".then(r=>r.ok && (document.body.innerHTML='已进入工作台'))"
            if kind == "multiple":
                code += ";" + send
            markup = f"""<form>{FIELDS}<button type=button onclick="{code}">登录</button></form>"""
        pages["/"] = (200, {}, markup)
        yield site, target, visits


@pytest.mark.browser
@pytest.mark.parametrize("kind", ["native", "fetch", "changed", "multiple", "expired", "review"])
def test_pause_original_action(tmp_path, kind):
    """原生动作未点击，脚本请求未送达。只有真实原页的一次许可可生效。"""
    scope = (str(tmp_path / "atlas.auth.json"), "deployment")
    with sites(kind) as (site, target, visits), ExitStack() as stack:
        worker = _Session(stack)
        start = worker.start(site, login_method="password", explore=True)
        fields = {"username_ref": ref(start, "用户名"), "password_ref": ref(start, "口令")}
        source = worker.inspect(**fields)
        filled = worker.fill_private("fixture", secrets.token_hex(12), source, receiver_scope=scope, receiver_cards=True, **fields)
        result = worker.action("submit_login", ref(filled, "登录"))
        assert not visits
        if kind == "multiple":
            assert result["login_transport"] == {"state": "multiple", "blocked": True}
            assert not worker.pending_receiver
            return
        card = result["receiver_request"]
        assert card["target"] == target and card["use"] == "login"
        assert not worker.receiver_current({**card, "target": site})
        assert worker.receiver_current(card)
        if kind == "review":
            worker.resume_receiver(card, "review")
            assert not visits and not worker.pending_receiver
            return
        if kind in {"changed", "expired"}:
            if kind == "expired":
                worker.pending_receiver["until"] = 0
            else:
                worker._active().evaluate("location.hash='changed'")
            with pytest.raises(ControlDenied):
                worker.resume_receiver(card, "once")
            assert not visits
            return
        response = worker.resume_receiver(card, "once")
        assert response["login_transport"] == {"state": "response", "http_status": 200}
        assert "已进入工作台" in worker.observe()["snapshot"]
        with pytest.raises(ControlDenied):
            worker.resume_receiver(card, "once")
        assert visits == [("POST", "/receive")]


@pytest.mark.browser
@pytest.mark.parametrize(("kind", "decision"), [("fetch", "once"), ("native", "remember"), ("fetch", "deny"),
                                                ("fetch", "remember"), ("fetch", "save_failed"), ("fetch", "revoke")])
def test_dialogue_approval(tmp_path, kind, decision, monkeypatch):
    """真实进程和私有回执共用原运行，跨会话、过期回执及伪造的目标均不能放行。"""
    from webtest_atlas.browser_tasks import finish_task, start_task, step_task
    from webtest_atlas.site_config import SiteConfigError
    from webtest_atlas.store import Store
    from webtest_atlas.task_accounts import private_task

    db = Store(tmp_path / "atlas.sqlite3")
    with sites(kind) as (site, target, visits):
        first = start_task(db, url=site, environment="测试环境", site_name="青河", login=True, login_method="password")
        run = first["run_id"]

        def post(action, session="dialogue", **data):
            """模拟已鉴权的本机卡片通道。"""
            return private_task(db, dict(action=action, session=session, **data), run)

        assert post("bind_browser")["status"] == "bound"
        obs = first["observation"]
        step_task(db, run, "credentials", username_ref=ref(obs, "用户名"), password_ref=ref(obs, "口令"))
        login = post("card")
        post("submit", username="fixture", password=secrets.token_hex(12), method="password", card_id=login["card_id"])
        filled = step_task(db, run, "observe")["observation"]
        waiting = step_task(db, run, "submit_login", ref=ref(filled, "登录"))
        assert waiting["needs_receiver_confirmation"] and target not in str(waiting)
        card = post("card")
        assert card["target"] == target and card["source"] == site and card["purpose"] == "receiver"
        assert not visits and step_task(db, run, "observe")["needs_receiver_confirmation"]
        token = card["card_id"]
        with pytest.raises(SiteConfigError, match="不属于"):
            post("submit", session="other", card_id=token, decision="once")
        assert post("submit", card_id=login["card_id"], decision="once")["status"] == "stale_card"
        if decision == "deny":
            assert post("skip", card_id=token)["status"] == "blocked"
            assert not visits
            return
        if decision == "revoke":
            assert post("submit", card_id=token, decision="remember")["resume_browser"]
            rule = post("receivers")["receivers"][0]
            assert not post("revoke_receiver", rule_id=rule["id"])["receivers"]
            with pytest.raises(ControlDenied, match="撤销"):
                step_task(db, run, "observe")
            assert not visits
            finish_task(db, run, "blocked", "登录授权已撤销")
            return
        if decision == "save_failed":
            with monkeypatch.context() as ctx:
                def denied(*args):
                    """模拟目录只读，用户可改用仅允许本次。"""
                    raise PermissionError()
                ctx.setattr("webtest_atlas.auth_receivers.update", denied)
                assert post("submit", card_id=token, decision="remember")["status"] == "save_failed"
            assert not visits and post("card")["card_id"] == token
            decision = "once"
        assert post("submit", card_id=token, decision=decision, target="https://other.example")["resume_browser"]
        assert post("submit", card_id=token, decision=decision)["resume_browser"]
        assert not visits
        result = step_task(db, run, "observe")["observation"]
        assert result["login_transport"]["http_status"] == 200 and visits == [("POST", "/receive")]
        assert "已进入工作台" in step_task(db, run, "observe")["observation"]["snapshot"]
        step_task(db, run, "confirm_login", value="已进入工作台")
        finish_task(db, run, "found", "已进入工作台")
        assert not post("receivers", session="other")["receivers"]
        rules = post("receivers")["receivers"]
        if decision == "remember":
            assert len(rules) == 1 and rules[0]["target"] == target
            post("revoke_receiver", session="other", rule_id=rules[0]["id"])
            assert post("receivers")["receivers"] == rules
            assert not post("revoke_receiver", rule_id=rules[0]["id"])["receivers"]
        else:
            assert not rules
        assert visits == [("POST", "/receive")]


@pytest.mark.browser
def test_issue_and_autosubmit_ask_separately(tmp_path):
    """发码和验证码填完即登录各弹一张，网站收到两笔不同用途的唯一请求。"""
    pages, api = {}, {}
    scope = (str(tmp_path / "atlas.auth.json"), "deployment")
    with website(pages) as (site, _), website(api) as (receiver, visits), ExitStack() as stack:
        pages["/"] = (200, {}, f"""<section><input autocomplete=username aria-label=Cuenta>
            <input autocomplete=one-time-code aria-label=Clave
              oninput="fetch('{receiver}/session',{{method:'POST'}}).then(()=>document.body.innerHTML='已进入工作台')">
            <button onclick="fetch('{receiver}/issue',{{method:'POST'}})">Enviar</button>
            <button>Validar</button></section>""")
        api["/issue"] = api["/session"] = (200, {"Access-Control-Allow-Origin": site}, "ok")
        worker = _Session(stack)
        first = worker.start(site, login_method="verification_code", explore=True)
        user = ref(first, "Cuenta")
        origin = worker.inspect(username_ref=user)
        filled = worker.fill_private("fixture", None, origin, receiver_scope=scope, receiver_cards=True, username_ref=user)
        issue = worker.action("send_code", ref(filled, "Enviar"))["receiver_request"]
        assert issue["use"] == "issue" and not visits
        sent = worker.resume_receiver(issue, "once")
        assert sent["code_transport"]["http_status"] == 200
        worker.inspect_code([ref(sent, "Clave")], "fixture", origin)
        worker.dispatch("fill_code", {"card_id": "fixture", "code": "023419", "expected_origin": origin})
        login = worker.action("observe")["receiver_request"]
        assert login["use"] == "login" and login["card_id"] != issue["card_id"]
        assert visits == [("POST", "/issue")]
        assert worker.resume_receiver(login, "once")["login_transport"]["http_status"] == 200
        assert "已进入工作台" in worker.observe()["snapshot"]
        assert visits == [("POST", "/issue"), ("POST", "/session")]
