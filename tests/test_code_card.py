"""核对原对话验证码卡的重发授权、并发提交、丢包及重新观察。"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_details import card
from webtest_atlas import browser_tasks as tasks
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.store import Store
from webtest_atlas.task_accounts import identity_for_username


@pytest.fixture()
def challenge(tmp_path, monkeypatch):
    """准备已经在此来源使用合成账号的运行，测试只替换浏览器进程传输。"""
    store = Store(tmp_path / "atlas.sqlite3")
    origin = "https://code.example.test"
    obs = {"snapshot": "- textbox 验证码\n- paragraph: 验证码已过期\n- paragraph: 验证码错误", "code_requested": True,
           "code_request_control": True, "code_request_available": True}
    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: ({"pid": os.getpid()}, obs))
    monkeypatch.setattr(tasks.browser, "browser_action", lambda *args, **kwargs: dict(obs))
    monkeypatch.setattr(tasks.browser, "code_fields", lambda handle: ["s1:e1"])
    monkeypatch.setattr(tasks.browser, "inspect_code", lambda handle, refs, card_id, expected_origin: expected_origin)
    started = tasks.start_task(store, url=origin, environment="测试", login=True, login_method="verification_code")
    run = started["run_id"]
    with store._transaction() as db:
        dep = tasks.task_row(db, run)["deployment_id"]
        account = identity_for_username(db, dep, "synthetic@example.test")
        db.execute("""UPDATE browser_tasks SET account_id=?,used_identity=1,login_origin=?,selected_method='verification_code',
                   executed_method='verification_code' WHERE run_id=?""", (account["account_id"], origin, run))
    card(store, run, "bind_browser")
    return store, run


def test_card_resend_consumed_once_and_text_resend_while_waiting(challenge, monkeypatch):
    """私有卡的重发只产生一次授权；新卡允许真人在对话明确重发；旧卡不能更改新卡。"""
    store, run = challenge
    assert tasks.finish_task(store, run, "invalid_credentials", "验证码已过期")["needs_account_input"]
    first = card(store, run, "card")
    assert first["code_error"] == "expired" and first["can_resend"]
    assert card(store, run, "bind")["card_id"] == first["card_id"]
    with pytest.raises(SiteConfigError, match="有效的验证码"):
        card(store, run, "submit", code="not-current")
    assert card(store, run, "resend")["resume_browser"]
    assert card(store, run, "resend", card_id=first["card_id"])["resume_browser"]
    with pytest.raises(SiteConfigError, match="先用 observe"):
        tasks.step_task(store, run, "request_code", ref="s1:e1")
    assert tasks.step_task(store, run, "observe")["code_resend_requested"] is True
    assert "code_resend_requested" not in tasks.step_task(store, run, "observe")
    tasks.step_task(store, run, "request_code", ref="s1:e1", value="验证码错误")
    assert card(store, run, "card")["code_error"] == "invalid"
    assert card(store, run, "resend", card_id=first["card_id"])["status"] == "stale_card"
    assert tasks.step_task(store, run, "resend_code", ref="s1:e99")["status"] == "running"
    assert card(store, run, "card")["status"] == "closed"
    # 无验证码框、也无正在验证的页面证据时，模型不能直接把任务交回给用户。
    monkeypatch.setattr(tasks.browser, "code_fields", lambda handle: [])
    continued = tasks.step_task(store, run, "wait_for_user")
    assert continued["status"] == "running" and not continued.get("needs_human_verification")
    with store._transaction(mode="ro") as db:
        assert tasks.task_row(db, run)["phase"] == "active"


def test_delayed_otp_input_waits_in_original_run_without_replaying_send(challenge, monkeypatch):
    """迟挂载时只在原页观察；持续未就绪可续等，出现目标字段便在该运行直接弹卡。"""
    store, run = challenge
    base = {"title": "合成站", "snapshot": "- paragraph: 验证码已发送", "code_requested": True,
            "render": {"state": "ready", "signal": "interactive"}}
    sent = {**base, "performed": {"action": "click", "role": "button", "name": "获取验证码"},
            "otp_input": {"state": "waiting", "waited_seconds": 4}}
    actions, waits = [], []

    def observe_after_send(connection, *, restart):
        """用一次继续等待模拟原表单稍后挂载字段，保留同一浏览器连接和运行号。"""
        waits.append(restart)
        otp = {"state": "ready", "refs": ["s5:e2"]} if restart else {"state": "waiting", "waited_seconds": 20}
        return {**base, "otp_input": otp}

    monkeypatch.setattr(tasks.browser, "browser_action", lambda handle, action, **kwargs: actions.append(action) or sent)
    monkeypatch.setattr(tasks.browser, "wait_for_render", observe_after_send)
    assert tasks.step_task(store, run, "click", ref="s1:e1")["observation"]["render"]["state"] == "loading"
    paused = tasks.step_task(store, run, "click", ref="旧的密码登录页签")
    assert paused["waiting_for_render"] and "验证码框" in paused["reason"]
    assert tasks.finish_task(store, run, "blocked", "合成站")["waiting_for_render"]
    ready = tasks.step_task(store, run, "continue_render")
    assert ready["needs_verification_code"] and card(store, run, "card")["purpose"] == "verification_code"
    assert actions == ["click"] and waits == [False, True]


def test_human_verification_precedes_visible_code_field_then_resumes(challenge, monkeypatch):
    """短信框与站点本人验证同时出现，只等原窗口；站点撤下验证后原运行自动开卡。"""
    store, run = challenge
    base = {"title": "身份确认", "snapshot": "- textbox 验证码", "code_requested": True}
    verified = {**base, "render": {"state": "ready", "signal": "interactive"},
                "otp_input": {"state": "ready", "refs": ["s5:e2"]}}
    gate = {**verified, "human_verification": True,
            "render": {"state": "loading", "signal": "human_verification", "waited_seconds": 0}}
    calls = []
    monkeypatch.setattr(tasks.browser, "browser_action", lambda handle, action, **kwargs: calls.append((action, kwargs)) or gate)
    observations = iter([gate, verified])
    monkeypatch.setattr(tasks.browser, "wait_for_render", lambda handle, *, restart: next(observations))
    prompt = "请按站点提示完成本人验证"
    for result in (tasks.step_task(store, run, "wait_for_user", ref="s5:e3", value=prompt), tasks.step_task(store, run, "request_code")):
        assert result["needs_human_verification"] and "本人验证" in result["reason"]
        assert not result.get("needs_account_input") and card(store, run, "card")["status"] == "closed"
    assert calls == [("wait_for_user", {"ref": "s5:e3", "value": prompt})]
    resumed = tasks.step_task(store, run, "observe")
    assert resumed["run_id"] == run and resumed["needs_verification_code"]
    assert card(store, run, "card")["purpose"] == "verification_code"


def test_station_rejects_sending_without_creating_code_card(challenge, monkeypatch):
    """页面表示发码失败时保留实际反馈，旧引用和手动请求均不能创建一张无可用验证码的卡。"""
    store, run = challenge
    failed = {"snapshot": "- alert: 验证码发送失败", "code_requested": True,
              "otp_input": {"state": "send_error", "reason": "验证码发送失败"}}
    monkeypatch.setattr(tasks.browser, "browser_action", lambda *args, **kwargs: failed)
    result = tasks.step_task(store, run, "click", ref="button")
    assert result["status"] == "running" and result["observation"]["otp_input"]["state"] == "send_error"
    assert card(store, run, "card")["status"] == "closed"
    with pytest.raises(SiteConfigError, match="获取验证码失败"):
        tasks.step_task(store, run, "request_code", ref="s1:e1")


def test_card_resend_survives_intervening_personal_verification(challenge, monkeypatch):
    """重发由本人在卡内确认，验证期间不发码，原运行恢复后仅交给宿主一次。"""
    store, run = challenge
    tasks.step_task(store, run, "request_code", ref="s1:e1")
    assert card(store, run, "resend")["resume_browser"]
    gate = {"title": "本人验证", "snapshot": "", "human_verification": True,
            "render": {"state": "loading", "signal": "human_verification", "waited_seconds": 1}}
    ready = {"title": "登录", "snapshot": "- button 重新获取", "render": {"state": "ready", "signal": "interactive"}}
    monkeypatch.setattr(tasks.browser, "browser_action", lambda *args, **kwargs: gate)
    assert tasks.step_task(store, run, "observe")["needs_human_verification"]
    monkeypatch.setattr(tasks.browser, "wait_for_render", lambda *args, **kwargs: ready)
    assert tasks.step_task(store, run, "observe")["code_resend_requested"]
    monkeypatch.setattr(tasks.browser, "browser_action", lambda *args, **kwargs: ready)
    assert "code_resend_requested" not in tasks.step_task(store, run, "observe")


@pytest.mark.parametrize("lost_reply", [False, True])
def test_parallel_private_submission_never_replays_code(challenge, monkeypatch, lost_reply):
    """提交期间竞争与回包丢失都只触发一次实际填写；无法确认的结果要求先看原页。"""
    store, run = challenge
    entered, release = threading.Event(), threading.Event()
    received = []
    code = "TestCode-8481"

    def fill_once(handle, *, card_id, code, expected_origin):
        """模拟 worker 已收到私密输入，再让两个本机请求交错到达。"""
        received.append(code)
        entered.set()
        assert release.wait(10)
        if lost_reply:
            raise tasks.browser.BrowserTaskError("模拟浏览器响应丢失")

    monkeypatch.setattr(tasks.browser, "fill_code", fill_once)
    tasks.step_task(store, run, "request_code", ref="s1:e1")
    card_id = card(store, run, "card")["card_id"]
    with ThreadPoolExecutor() as pool:
        accepted = pool.submit(card, store, run, "submit", card_id=card_id, code=code)
        try:
            assert entered.wait(10)
            assert card(store, run, "submit", card_id=card_id, code=code)["status"] == "processing"
            assert card(store, run, "receipt", card_id=card_id)["status"] == "processing"
        finally:
            release.set()
        assert accepted.result(timeout=10)["resume_browser"]
    assert card(store, run, "submit", card_id=card_id, code=code)["resume_browser"]
    result = tasks.step_task(store, run, "observe")
    assert ("待核对" if lost_reply else "已在原窗口填写") in result["reason"]
    assert received == [code] and "code_resend_requested" not in result
    assert code not in repr(store.get(run)) and code.encode() not in store.db_path.read_bytes()
