"""从现用的浏览器任务入口核对部署定位、私有卡、多身份及原详情续办。"""

import json
import re
from threading import Thread

import pytest

from examples.demo_server import DemoServer
from test_landing import website
from webtest_atlas.browser_tasks import finish_task, locate, start_task, step_task
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.store import SiteSelectionError, Store
from webtest_atlas.task_accounts import private_task


def deployment(store, *, name=None, environment=None, url=None, login=True):
    """用与浏览器任务相同的事务找到部署与本次实际访问地址。"""
    with store._transaction() as db:
        row, target = locate(store, db, url, name, environment, login)
        return dict(row), target


def test_url_only_login_asks_once_and_anonymous_history_keeps_its_environment(tmp_path):
    """完整网址已绑定生产后直接沿用；更早的匿名运行仍保留未指定环境。"""
    path = tmp_path / "atlas.sqlite3"
    store = Store(path)
    address = "https://portal.example.org/signin"
    with pytest.raises(SiteSelectionError) as missing:
        start_task(store, url=address, login=True)
    assert missing.value.result["status"] == "needs_environment" and missing.value.result["url"] == address
    with store._transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    original, _ = store.begin_site_read(address, "未指定")
    store.finish(original, "read", "已读匿名入口。", "入口", None)
    saved = store.get(original)
    with pytest.raises(SiteSelectionError) as missing:
        deployment(store, url=address)
    assert missing.value.result["status"] == "needs_environment"
    production, target = deployment(store, name="青河", environment="生产环境", url=address)
    assert target == address
    for label in (None, "生产环境", "未指定"):
        row, _ = deployment(Store(path), url=address, environment=label)
        assert row["deployment_id"] == production["deployment_id"]
    with pytest.raises(SiteSelectionError, match="已登记为生产环境"):
        deployment(store, url=address, environment="测试环境")
    assert Store(path).get(original) == saved
    assert saved["deployment"]["environment"] == "未指定"


def test_named_custom_environment_and_exact_deep_link_selection(tmp_path):
    """同名不同环境按实际地址区分；同源的另一部署不能领取点名站点的身份。"""
    store = Store(tmp_path / "atlas.sqlite3")
    first, other = "https://portal.example.org/app", "https://portal.example.org/qa"
    previous, _, _ = store.prepare_named_read("青河", None, first)
    store.finish(previous, "read", "读到首页。")
    with pytest.raises(SiteSelectionError) as missing:
        deployment(store, name="青河")
    assert missing.value.result["status"] == "needs_environment"
    chosen, target = deployment(store, name="青河", environment="灰度环境")
    assert target == first and chosen["environment"] == "灰度环境"
    trial, _ = deployment(store, name="青河", environment="测试环境", url=other)
    assert trial["deployment_id"] != chosen["deployment_id"]
    with pytest.raises(SiteSelectionError) as ambiguous:
        deployment(store, name="青河")
    assert set(ambiguous.value.result["environments"]) == {"测试环境", "灰度环境"}
    row, _ = deployment(store, name="青河", url=first)
    assert row["deployment_id"] == chosen["deployment_id"]
    with pytest.raises((SiteSelectionError, SiteConfigError)):
        deployment(store, name="青河", environment="灰度环境", url=other)
    with pytest.raises((SiteSelectionError, SiteConfigError)):
        deployment(store, name="青河", environment="灰度环境", url="https://elsewhere.example.org/")
    page = first + "/records/008"
    row, target = deployment(store, name="青河", environment="灰度环境", url=page)
    assert target == page and row["deployment_id"] == chosen["deployment_id"]
    with pytest.raises(SiteSelectionError) as unknown:
        deployment(store, url=page)
    assert unknown.value.result["status"] == "needs_environment"
    assert store.get(previous)["deployment"]["environment"] == "未指定"


def test_explicit_unspecified_and_reclassification_preserve_original_account_scope(tmp_path):
    """显式选择的未指定可在重启后复用；分类到生产保留原账号的部署归属。"""
    path = tmp_path / "atlas.sqlite3"
    store = Store(path)
    url = "https://portal.example.org/login"
    old_run, _, _ = store.prepare_named_read("甲站", None, url)
    store.finish(old_run, "read", "已读公开入口。")
    chosen, _ = deployment(store, name="甲站", environment="未指定")
    with store._transaction() as db:
        db.execute("""INSERT INTO deployment_accounts(account_id,deployment_id,number,username)
                   VALUES('synthetic-old',?,1,X'01')""", (chosen["deployment_id"],))
    store = Store(path)
    restored, _ = deployment(store, url=url)
    assert restored["deployment_id"] == chosen["deployment_id"]
    production, _ = deployment(store, url=url, environment="生产环境")
    found, target = deployment(store, name="甲站")
    assert production["deployment_id"] != chosen["deployment_id"]
    assert found["deployment_id"] == production["deployment_id"] and target == url
    assert store.get(old_run)["deployment"]["environment"] == "未指定"
    with store._transaction() as db:
        assert db.execute("SELECT deployment_id FROM deployment_accounts").fetchone()[0] == chosen["deployment_id"]


def current_ref(result, role, name):
    """在一份实际页面观察中定位指定角色和文字的控件引用。"""
    line = next(line for line in result["observation"]["snapshot"].splitlines() if f'{role} "{name}"' in line)
    return re.search(r"\[ref=([^\]]+)\]", line)[1]


def request_identity(store, run, observed, *, retry=False):
    """依据当前页面真实字段请求身份，错密需引用站点实际错误提示。"""
    return step_task(store, run, "retry_credentials" if retry else "credentials",
                     username_ref=current_ref(observed, "textbox", "账号"), password_ref=current_ref(observed, "textbox", "密码"),
                     value="账号或密码错误。" if retry else None)


def card(store, run, action, *, session="原对话", **values):
    """模拟已认证私有接收端把当前会话的卡片字段交给运行服务。"""
    if action in {"submit", "skip", "resend"}:
        current = private_task(store, {"action": "card", "session": session}, run)
        if current.get("status") == "input":
            values.setdefault("card_id", current["card_id"])
            if action == "submit" and current["purpose"] != "verification_code":
                values.setdefault("method", current["fixed_method"])
    return private_task(store, {"action": action, "session": session, **values}, run)


def submit_login(store, run, **inputs):
    """经原卡片提交后从原运行重新观察，再点击此时页面上的登录按钮。"""
    queued = card(store, run, "submit", **inputs)
    assert queued["resume_browser"] and queued["run_id"] == run
    assert card(store, run, "receipt")["resume_browser"]
    filled = step_task(store, run, "observe")
    return step_task(store, run, "click", ref=current_ref(filled, "button", "登录"))


@pytest.mark.browser
def test_protected_detail_retries_same_identity_and_reuses_only_selected_accounts(tmp_path, monkeypatch):
    """从真实受保护详情出发，错密重填、登录回原详情和不同账号的可见结果均可回查。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    path = tmp_path / "atlas.sqlite3"
    store = Store(path)
    first, second = ("worker-synthetic", "worker-password-test"), ("reviewer-synthetic", "reviewer-password-test")
    with DemoServer(("127.0.0.1", 0), "normal", 300, *first, *second) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            detail = origin + "/requests/demo-001"
            previous = start_task(store, url=detail, environment="生产环境", site_name="青河", login=True)
            run = previous["run_id"]
            assert request_identity(store, run, previous)["needs_account_input"]
            assert card(store, run, "bind_browser")["status"] == "bound"
            assert card(store, run, "owns_browser", session="另一对话")["status"] == "closed"
            with pytest.raises(SiteConfigError, match="不属于"):
                card(store, run, "card", session="另一对话")
            assert card(store, run, "card")["accounts"] == []
            wrong = submit_login(store, run, username=first[0], password="invalid-synthetic")
            assert "账号或密码错误。" in wrong["observation"]["snapshot"]
            assert request_identity(store, run, wrong, retry=True)["needs_account_input"]
            current = card(store, run, "card")
            account = current["selected"]
            assert current["need_password"] and account and current["url"] == origin
            with pytest.raises(SiteConfigError, match="沿用"):
                card(store, run, "submit", username=second[0], password=second[1])
            accepted = submit_login(store, run, account=account, password=first[1])
            assert "申请列表" in accepted["observation"]["snapshot"]
            step_task(store, run, "confirm_login", value="申请列表")
            reopened = step_task(store, run, "reopen_entry")
            assert "申请详情 · 经办视图" in reopened["observation"]["snapshot"]
            finished = finish_task(store, run, "found", "申请详情 · 经办视图", method="从申请入口读取详情")
            assert finished["run_id"] == run and finished["status"] == "read" and finished["authenticated"]
            assert Store(path).get(run) == finished

            public = start_task(store, site_name="青河", login=False)
            assert public["knowledge"] == [] and 'textbox "密码"' in public["observation"]["snapshot"]
            finish_task(store, public["run_id"], "blocked", "登录")

            add = start_task(store, site_name="青河", login=True, new_account=True)
            another = add["run_id"]
            card(store, another, "bind_browser")
            assert request_identity(store, another, add)["needs_account_input"]
            submit_login(store, another, username=second[0], password=second[1])
            step_task(store, another, "confirm_login", value="申请列表")
            assert "申请详情 · 复核视图" in step_task(store, another, "reopen_entry")["observation"]["snapshot"]
            finish_task(store, another, "found", "申请详情 · 复核视图", method="核对复核视图")

            choose = start_task(store, site_name="青河", login=True)
            choose_run = choose["run_id"]
            card(store, choose_run, "bind_browser")
            assert choose["knowledge"] == [] and request_identity(store, choose_run, choose)["needs_account_input"]
            options = card(store, choose_run, "card")
            assert options["selected"] is None and [item["number"] for item in options["accounts"]] == [1, 2]
            with server.lock:
                before = set(server.sessions)
            card(store, choose_run, "submit", account=account, reuse=True)
            recovered = step_task(store, choose_run, "observe")
            assert "申请详情 · 经办视图" in recovered["observation"]["snapshot"]
            with server.lock:
                assert set(server.sessions) == before
            reused = finish_task(store, choose_run, "found", "申请详情 · 经办视图", auth_evidence="申请详情 · 经办视图")
            explicit = start_task(store, site_name="青河", login=True, account_number=2)
            assert {m["source_run"] for m in explicit["knowledge"]} == {another}
            restored_page = request_identity(store, explicit["run_id"], explicit)
            assert "申请详情 · 复核视图" in restored_page["observation"]["snapshot"]
            restored = finish_task(store, explicit["run_id"], "found", "申请详情 · 复核视图", auth_evidence="申请详情 · 复核视图")
            for secret in (*first, *second, "invalid-synthetic"):
                assert secret.encode() not in path.read_bytes()
                assert secret not in json.dumps([wrong, accepted, finished, reused, restored], ensure_ascii=False)
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.browser
def test_private_card_cannot_take_another_deployments_identity(tmp_path, monkeypatch):
    """即使两个测试部署显示相同表单，另一部署的私有账号标识也无法领用。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    markup = '<meta charset=utf-8><form><label>账号<input autocomplete=username></label><label>密码<input type=password></label></form>'
    with website({"/": (200, {}, markup)}) as (site, _), website({"/": (200, {}, markup)}) as (other, _):
        first = start_task(store, url=site, environment="生产环境", login=True)
        run = first["run_id"]
        card(store, run, "bind_browser")
        request_identity(store, run, first)
        card(store, run, "submit", username="fake-isolated-account", password="fake-isolated-password")
        step_task(store, run, "observe")
        with store._transaction() as db:
            account = db.execute("SELECT account_id FROM browser_tasks WHERE run_id=?", (run,)).fetchone()[0]
        finish_task(store, run, "blocked", "账号")
        fresh = start_task(store, url=other, environment="测试环境", login=True)
        second_run = fresh["run_id"]
        card(store, second_run, "bind_browser")
        request_identity(store, second_run, fresh)
        assert card(store, second_run, "card")["accounts"] == []
        with pytest.raises(SiteConfigError, match="不属于"):
            card(store, second_run, "submit", account=account, password="synthetic")
        assert card(store, second_run, "skip")["status"] == "blocked"
