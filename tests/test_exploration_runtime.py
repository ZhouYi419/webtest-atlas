"""核对探索运行的即时证据、预算续查和浏览器只读边界。"""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from test_agent_browser import ref, running
from test_landing import website
from webtest_atlas import browser_tasks as tasks
from webtest_atlas import query_knowledge
from webtest_atlas.agent_browser import BrowserTaskError, browser_action, export_state
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.store import Store
from webtest_atlas.task_accounts import private_task


def test_multiple_checkpoints_resume_and_reuse_with_new_result(tmp_path, monkeypatch):
    """两种查询的来源分别可查，预算结束后新运行沿用发现并复核新结果。"""
    store = Store(tmp_path / "atlas.sqlite3")
    handle = {"pid": os.getpid(), "port": 1, "token": "synthetic"}
    ready = {"title": "站点入口", "snapshot": '- button "查询" [ref=s1:e1]', "render": {"state": "ready"}}
    notes = iter(["申请查询回执 A1", "收件查询回执 B1", "申请查询回执 A2", "收件查询回执 B2"])
    latest = ready
    closed = []

    def site_action(connection, action, **kwargs):
        """模拟不同动作获得的独立快照，每次只能使用本次回执。"""
        nonlocal latest
        assert connection == handle
        if action == "observe":
            return latest
        assert action == "click"
        latest = {**ready, "snapshot": "- paragraph: " + next(notes)}
        return {**latest, "performed": {"action": "click", "role": "button", "name": "查询"}}

    def finding(module, evidence):
        """提供不带当次实参的操作说明和可单独核对的结果片段。"""
        return {"module": module, "operation": "按编号查询", "status": "verified", "parameters": ["编号"],
                "method": f"进入{module}，用新编号查询后从结果区读取回执。", "evidence": evidence}

    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: (handle, ready))
    monkeypatch.setattr(tasks.browser, "browser_action", site_action)
    monkeypatch.setattr(tasks.browser, "clean_method", lambda connection, text: text)
    monkeypatch.setattr(tasks.browser, "close_browser", closed.append)
    started = tasks.start_task(store, "https://explore.example.test/", site_name="探索站", mode="explore", max_steps=2)
    first = started["run_id"]
    private_task(store, {"session": "exploration-chat", "action": "bind_browser"}, first)
    saved = {}
    for module, proof in [("申请", "申请查询回执 A1"), ("收件", "收件查询回执 B1")]:
        tasks.step_task(store, first, "click", ref="s1:e1")
        with pytest.raises(SiteConfigError, match="当前页面不符"):
            tasks.step_task(store, first, "checkpoint", discovery=finding(module, "错误回执"))
        saved[module] = tasks.step_task(store, first, "checkpoint", discovery=finding(module, proof))
    ended = tasks.step_task(store, first, "click", ref="s1:e1")
    assert ended["outcome"] == "exploration_budget" and closed == [handle]
    assert len(ended["exploration"]["discoveries"]) == 2
    assert all(any(step["seq"] == result["source_step"] for step in ended["steps"]) for result in saved.values())

    reopened = Store(store.db_path)
    with pytest.raises(SiteConfigError, match="改变原登录要求"):
        tasks.start_task(reopened, mode="explore", resume_run_id=first, login=True, login_method="password")
    with pytest.raises(SiteConfigError, match="身份范围"):
        tasks.start_task(reopened, mode="explore", resume_run_id=first, account_number=2)
    resumed = tasks.start_task(reopened, mode="explore", resume_run_id=first)
    assert resumed["resumed_from"]["run_id"] == first
    assert {item["module"] for item in resumed["resumed_from"]["discoveries"]} == {"申请", "收件"}
    assert tasks.step_task(reopened, resumed["run_id"], "stop_exploration")["outcome"] == "exploration_stopped"

    replay = tasks.start_task(reopened, site_name="探索站", goal="按编号查申请")
    method = replay["knowledge"][0]
    assert method["method_id"] == saved["申请"]["discovery_id"] and method["source_run"] == first
    current = replay["run_id"]
    tasks.step_task(reopened, current, "use_method", method_id=method["method_id"])
    tasks.step_task(reopened, current, "click", ref="s1:e1")
    checkpoint = tasks.step_task(reopened, current, "checkpoint", discovery=finding("申请", "申请查询回执 A2"))
    assert checkpoint["discovery_id"] == method["method_id"]
    tasks.step_task(reopened, current, "click", ref="s1:e1")
    second = tasks.step_task(reopened, current, "checkpoint", discovery=finding("收件", "收件查询回执 B2"))
    assert second["discovery_id"] == saved["收件"]["discovery_id"]
    with pytest.raises(SiteConfigError, match="当前页面不符"):
        tasks.finish_task(reopened, current, "found", "申请查询回执 A2")
    completed = tasks.finish_task(reopened, current, "found", "收件查询回执 B2")
    assert "收件查询回执 B2" in completed["reason"]
    assert any("选用方法" in step["detail"] and first in step["detail"] for step in completed["steps"])
    fresh = tasks.start_task(Store(store.db_path), site_name="探索站", goal="按编号查申请")
    assert fresh["knowledge"][0]["source_step"] == checkpoint["source_step"]
    assert "进入申请" in fresh["knowledge"][0]["method"]


def test_stop_waits_for_claimed_browser_step_then_closes_once(tmp_path, monkeypatch):
    """已发出的动作可结束，但停止登记后不再向原窗口发起新的步骤。"""
    store = Store(tmp_path / "atlas.sqlite3")
    handle = {"pid": os.getpid(), "port": 1, "token": "synthetic"}
    ready = {"title": "列表", "snapshot": "- paragraph: 已读取", "render": {"state": "ready"}}
    action_started, allow_finish = Event(), Event()
    closed = []

    def wait_for_action(connection, action, **kwargs):
        """留下一个在执行中的步骤，让停止逻辑和真实动作顺序可控。"""
        action_started.set()
        assert allow_finish.wait(5)
        return ready

    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: (handle, ready))
    monkeypatch.setattr(tasks.browser, "browser_action", wait_for_action)
    monkeypatch.setattr(tasks.browser, "close_browser", closed.append)
    run = tasks.start_task(store, "https://explore.example.test/", mode="explore")["run_id"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        action = pool.submit(tasks.step_task, store, run, "observe")
        assert action_started.wait(5)
        stopping = tasks.step_task(store, run, "stop_exploration")
        assert stopping["exploration"]["stop_requested"] and not closed
        allow_finish.set()
        assert action.result(timeout=5)["outcome"] == "exploration_stopped"
    assert tasks.step_task(store, run, "observe")["outcome"] == "exploration_stopped" and closed == [handle]


@pytest.mark.browser
def test_exploration_allows_read_only_post_and_records_sanitized_request(monkeypatch):
    """只读表单实际收到 POST 回执，保存及不可识别的按钮没有触发外部动作。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>查单</title>
    <button onclick="fetch('/save', {method:'POST'})">保存</button>
    <button onclick="fetch('/defer', {method:'POST'})">执行</button>
    <form action="/search?key=temporary-receipt" method="post">
        <label>编号<input name="order"></label><button>查询</button>
    </form>"""
    result = "<meta charset=utf-8><title>查询结果</title><p>新签发回执 R2</p>"
    with website({"/": (200, {}, markup), "/search?key=temporary-receipt": (200, {}, result)}) as (site, visits):
        with running(site, explore=True) as (handle, first):
            export_state(handle)
            with pytest.raises(BrowserTaskError, match="改变业务数据"):
                browser_action(handle, "click", ref=ref(first, "保存"))
            with pytest.raises(BrowserTaskError, match="尚不能核实"):
                browser_action(handle, "click", ref=ref(first, "执行"))
            filled = browser_action(handle, "fill", ref=ref(first, "编号"), value="order-secret")
            checked = browser_action(handle, "click", ref=ref(filled, "查询"))
            assert "新签发回执 R2" in checked["snapshot"]
            assert checked["action_network"] == {"request_state": "verified", "requests": [
                {"method": "POST", "path_template": "/search", "status": 200}]}
        assert ("POST", "/search?key=temporary-receipt") in visits
        assert not any(path in {"/save", "/defer"} for _, path in visits)


@pytest.mark.browser
def test_exploration_checks_every_redirect_before_following(monkeypatch):
    """同源入口跳转链实际经过两跳，浏览器在请求第二个站点前停止。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    with website({"/": (200, {}, "<h1>另一个站点</h1>")}) as (other, foreign_visits):
        routes = {"/": (200, {}, '<meta charset=utf-8><title>入口</title><a href="/first">申请详情</a>'),
                  "/first": (302, {"Location": "/second"}, ""),
                  "/second": (302, {"Location": other + "/"}, "")}
        with website(routes) as (site, visits), running(site, explore=True) as (handle, first):
            export_state(handle)
            with pytest.raises(BrowserTaskError, match="另一个来源"):
                browser_action(handle, "click", ref=ref(first, "申请详情"))
            assert ("GET", "/first") in visits and ("GET", "/second") in visits
            assert foreign_visits == []


@pytest.mark.browser
def test_new_background_poll_is_not_proof_of_local_filter(tmp_path, monkeypatch):
    """本地筛选有可见结果，首次出现的定时读取只标待核实，不能成为该业务的请求证据。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>档案检索</title>
    <main id="panel"><button onclick="filterLocal()">筛选档案</button></main>
    <script>
    const panel = document.querySelector('#panel');
    let armed = false;
    function filterLocal() { panel.textContent = '加载中'; armed = true; }
    setInterval(async () => {
        if (!armed) return;
        armed = false;
        await fetch('/first-heartbeat');
        panel.textContent = '本地滤出档案 ARC-01';
    }, 30);
    </script>"""
    routes = {"/": (200, {}, markup), "/first-heartbeat": (200, {}, "background ok")}
    store = Store(tmp_path / "atlas.sqlite3")
    with website(routes) as (site, visits):
        started = tasks.start_task(store, site + "/", mode="explore")
        run = started["run_id"]
        try:
            first = started["observation"]
            result = tasks.step_task(store, run, "click", ref=ref(first, "筛选档案"))["observation"]
            assert "本地滤出档案 ARC-01" in result["snapshot"]
            assert result["action_network"] == {"request_state": "pending"}
            checkpoint = tasks.step_task(store, run, "checkpoint", discovery={"module": "档案", "operation": "筛选档案",
                "status": "verified", "method": "从档案入口筛选并核对结果", "evidence": "本地滤出档案 ARC-01"})
            with store._transaction(mode="ro") as db:
                saved = query_knowledge.get_method(db, started["deployment_id"], None, checkpoint["discovery_id"])
            assert saved["status"] == "verified" and saved["request_state"] == "pending" and saved["requests"] == []
            assert [(method, path) for method, path in visits if path == "/first-heartbeat"] == [("GET", "/first-heartbeat")]
        finally:
            tasks.step_task(store, run, "finish_exploration")
