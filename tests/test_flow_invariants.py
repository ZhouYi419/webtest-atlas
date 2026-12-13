"""跨任务入口核对只读范围、迟到的结果、登录状态、结案及下一次读取。"""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event

import pytest

from test_agent_browser import ref
from test_landing import website
from webtest_atlas import __main__ as api, agent_browser as browser, browser_tasks as tasks
from webtest_atlas.agent_transport import ControlDenied
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.store import Store
from webtest_atlas.task_accounts import private_task


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """让工具和浏览器只接触同一临时库，缩短单轮观察预算以制造跨轮等待。"""
    monkeypatch.setenv("WEBTEST_ATLAS_DB", str(tmp_path / "atlas.sqlite3"))
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_OBSERVE_RENDER_SECONDS", .2)
    monkeypatch.setattr(browser, "_WAIT_RENDER_SECONDS", .4)


@pytest.mark.browser
@pytest.mark.parametrize("explore", [False, True])
def test_same_permission_and_context(explore):
    """同一只读目标可查询，不得保存，也不得在另一站的弹窗上继续业务。"""
    page = """<main><button onclick="fetch('/count',{method:'POST'})">保存设置</button>
    <button onclick="fetch('/search',{method:'POST'})">查询</button></main>"""
    routes = {"/": (200, {}, page), "/count": (200, {}, "ok"), "/search": (200, {}, "ok")}
    with website(routes) as (site, visits), website({"/": (200, {}, "<input>")}) as (other, _), ExitStack() as stack:
        session = browser._Session(stack)
        obs = session.start(site, explore=explore)
        with pytest.raises(ControlDenied):
            session.action("click", ref=ref(obs, "保存设置"))
        session.action("click", ref=ref(obs, "查询"))
        assert [path for method, path in visits if method == "POST"] == ["/search"]
        original = session._active()
        with session.context.expect_page() as popup:
            original.evaluate("url => {window.open(url)}", other)
        popup.value.wait_for_load_state("domcontentloaded")
        session.action("select_tab", tab=1)
        session.export_state()
        assert session.action("select_tab", tab=2)["tab_recovery"] == "rejected"
        assert session._active() is original


@pytest.mark.browser
def test_action_wait_survives_another_observation():
    """旧结果留在屏幕时，再观察也要等同一个响应。放行后只收到一次请求。"""
    started, release = Event(), Event()

    def answer():
        """由测试决定响应时机，不以页面加载时间为前提。"""
        started.set()
        assert release.wait(20)
        return 200, {}, "本次结果乙"

    html = """<main><p id="out">上次结果甲</p>
    <button onclick="fetch('/fresh').then(r=>r.text()).then(t=>document.getElementById('out').textContent=t)">查询</button></main>"""
    with website({"/": (200, {}, html), "/fresh": answer}) as (site, visits), ExitStack() as stack:
        session = browser._Session(stack)
        obs = session.start(site, explore=True)
        try:
            clicked = session.action("click", ref=ref(obs, "查询"))
            assert started.is_set() and clicked["action_pending"]
            observed = session.action("observe")
            assert observed.get("action_pending") and observed["render"]["state"] == "loading"
        finally:
            release.set()
        actual = session.dispatch("wait_for_render", {})
        assert "本次结果乙" in actual["snapshot"] and not actual.get("action_pending")
        assert visits.count(("GET", "/fresh")) == 1


@pytest.mark.browser
@pytest.mark.parametrize("body", [
    '<div><aside><button>首页</button></aside><div><h1>详情</h1><button aria-label="消息">✉</button></div></div><script></script>',
    '<main aria-busy="true"><h1>详情</h1><p>旧订单</p><p>加载中</p></main>',
])
def test_shell_and_busy_data_cannot_finish(body):
    """通用外壳和明确正在加载的旧正文都不能提前完成。"""
    with website({"/": (200, {}, body)}) as (site, _), ExitStack() as stack:
        worker = browser._Session(stack)
        assert worker.start(site)["render"]["state"] == "loading"


def test_current_object_and_document_status():
    """同一订单的不同列可作证，另一行、页签标题和可用页面的状态码不可替代。"""
    obs = {"title": "工作台", "render": {"signal": "interactive", "http_status": 500},
           "snapshot": '- table:\n  - row:\n    - cell "A-001"\n    - cell "已拒绝"\n  - row:\n    - cell "B-002"\n    - cell "已通过"'}
    assert tasks.visible_evidence(obs, ["A-001", "已拒绝"])
    for proof in (["A-001", "已通过"], "工作台", "HTTP 500"):
        with pytest.raises(SiteConfigError):
            tasks.visible_evidence(obs, proof)


@pytest.mark.browser
def test_rejected_rebuilt_form_does_not_verify(tmp_path):
    """登录失败时原字段已消失，但页面仍有重建的表单，不能凭公共标题写入凭据。"""
    from secrets import token_hex

    html = """<title>工单中心</title><h1>工单中心</h1><form method=post action=/session>
    <label>用户名<input name=user autocomplete=username></label>
    <label>口令<input type=password name=pass autocomplete=current-password></label><button>登录</button></form>"""
    db = Store(tmp_path / "atlas.sqlite3")
    with website({"/": (200, {}, html), "/session": (200, {}, html + "<p>用户名或密码错误</p>")}) as (site, visits):
        start = tasks.start_task(db, site, environment="测试环境", mode="explore", login=True, login_method="password")
        run, obs = start["run_id"], start["observation"]

        def post(action, **data):
            """模拟合成会话在同一身份卡上提交。"""
            return private_task(db, dict(action=action, session="audit", **data), run)

        try:
            post("bind_browser")
            tasks.step_task(db, run, "credentials", username_ref=ref(obs, "用户名"), password_ref=ref(obs, "口令"))
            post("submit", username="fixture", password=token_hex(12), method="password", card_id=post("card")["card_id"])
            filled = tasks.step_task(db, run, "observe")["observation"]
            page = tasks.step_task(db, run, "submit_login", ref=ref(filled, "登录"))["observation"]
            assert "用户名或密码错误" in page["snapshot"] and visits.count(("POST", "/session")) == 1
            with pytest.raises(SiteConfigError):
                tasks.step_task(db, run, "confirm_login", value="工单中心")
            assert not db.get(run)["authenticated"]
            with db._transaction(mode="ro") as con:
                assert not con.execute("SELECT 1 FROM deployment_accounts WHERE last_verified IS NOT NULL OR credentials IS NOT NULL").fetchone()
        finally:
            tasks.step_task(db, run, "stop_exploration")


def test_export_all_expectations_without_methods(monkeypatch):
    """只有规则没有方法时也能翻完所有页。"""
    db = api.open_store()
    monkeypatch.setattr(browser, "start_browser", lambda *args, **kw: ({"pid": os.getpid()}, {"snapshot": "- paragraph: 列表"}))
    run = tasks.start_task(db, "https://example.test/", environment="测试环境")["run_id"]
    for i in range(41):
        result = api.atlas_project_knowledge(run, "remember_expectation", module="订单", operation=f"查询{i}", expectation=f"预期{i}")
        assert result["status"] == "saved"
    first = api.atlas_project_knowledge(run, "export")
    assert first["next_offset"] == 40
    last = api.atlas_project_knowledge(run, "export", offset=first["next_offset"])
    assert last["next_offset"] is None
    assert {item["expectation"] for item in first["expectations"] + last["expectations"]} == {f"预期{i}" for i in range(41)}


def test_opening_stop_is_final_when_first_page_arrives(monkeypatch):
    """首屏请求在途登记停止，启动回执不得把已停止的运行重新交给模型。"""
    db = api.open_store()
    sent, release = Event(), Event()
    closed = []
    handle = {"pid": os.getpid()}

    def opening(*args, **kwargs):
        """首屏在停止登记后才返回。"""
        sent.set()
        assert release.wait(10)
        return handle, {"snapshot": "- paragraph: 入口"}

    monkeypatch.setattr(browser, "start_browser", opening)
    monkeypatch.setattr(browser, "close_browser", closed.append)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(tasks.start_task, db, "https://example.test/", mode="explore")
        try:
            assert sent.wait(5)
            with db._transaction(mode="ro") as conn:
                run = conn.execute("SELECT run_id FROM browser_tasks WHERE phase='opening'").fetchone()[0]
            assert tasks.step_task(db, run, "stop_exploration")["exploration"]["stop_requested"]
        finally:
            release.set()
        assert pending.result(timeout=5)["outcome"] == "exploration_stopped"
    assert api.get_run(run)["finished_at"] and closed == [handle]


@pytest.mark.parametrize("history_first", [True, False])
def test_old_window_closed_once_after_restart(monkeypatch, history_first):
    """模拟原宿主已退出且浏览器仍在。两种恢复顺序均应释放旧窗口一次。"""
    db = api.open_store()
    opened, closed = [], []

    def launch(*args, **kwargs):
        """分配不同窗口编号，检测误关新窗口和泄漏旧窗口。"""
        handle = {"pid": os.getpid(), "window": len(opened)}
        opened.append(handle)
        return handle, {"snapshot": "- paragraph: 入口"}

    monkeypatch.setattr(browser, "start_browser", launch)
    monkeypatch.setattr(browser, "close_browser", closed.append)
    old = tasks.start_task(db, "https://example.test/", mode="explore")["run_id"]
    private_task(db, {"action": "bind_browser", "session": "old"}, old)
    with db._transaction() as conn:
        conn.execute("UPDATE exploration_runs SET host_stamp='old-host' WHERE run_id=?", (old,))
    if history_first:
        assert api.get_run(old)["outcome"] == "interrupted"
    new = tasks.start_task(db, mode="explore", resume_run_id=old)
    assert api.get_run(old)["outcome"] == "interrupted" and closed == opened[:1]
    tasks.step_task(db, new["run_id"], "stop_exploration")
    assert closed == opened


@pytest.mark.browser
def test_last_step_does_not_offer_an_expired_card():
    """最后一步恰好需要身份时只报告预算耗尽。续查从新窗口发出可用卡。"""
    db = api.open_store()
    html = '<form><label>账号<input autocomplete=username></label><input type=password><button>登录</button></form>'
    data = {"session": "card"}
    with website({"/": (200, {}, html)}) as (site, _):
        run = tasks.start_task(db, site, environment="测试环境", login=True, login_method="password",
                               mode="explore", max_steps=1)["run_id"]
        private_task(db, {**data, "action": "bind_browser"}, run)
        reply = tasks.step_task(db, run, "choose_login")
        assert reply.get("outcome") == "exploration_budget" and not reply.get("needs_account_input")
        assert not private_task(db, {**data, "action": "pending"}, run)
        assert api.get_run(run)["finished_at"]
        resumed = tasks.start_task(db, mode="explore", resume_run_id=run)["run_id"]
        try:
            private_task(db, {**data, "action": "bind_browser"}, resumed)
            assert tasks.step_task(db, resumed, "choose_login")["needs_account_input"]
            assert private_task(db, {**data, "action": "card"}, resumed)["status"] == "input"
        finally:
            tasks.step_task(db, resumed, "stop_exploration")
