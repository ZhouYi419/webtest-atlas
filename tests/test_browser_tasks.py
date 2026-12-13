"""核对浏览器新契约里的历史、同页多段证据和任务互斥。"""

import os
import sqlite3
from contextlib import closing

import pytest

from webtest_atlas import browser_tasks as tasks
from webtest_atlas.site_config import SiteConfigError, _seal
from webtest_atlas.store import RUN_STORE_VERSION, SiteSelectionError, Store
from webtest_atlas.task_accounts import private_task


def test_environment_and_batch_resolve_current_deployments_without_learned_queries(tmp_path, monkeypatch):
    """新对话按登记环境选站；批量按名称过滤，权限失败和成功证据各归各的运行。"""
    store = Store(tmp_path / "atlas.sqlite3")
    a_test, b_test = "https://a.test.example/", "https://b.test.example/"
    a_prod = "https://a.prod.example/"
    for name, env, url in (("Aweb", "测试环境", a_test), ("Bweb", "测试环境", b_test), ("Aweb", "生产环境", a_prod)):
        store.prepare_named_read(name, env, url)
    with pytest.raises(SiteSelectionError) as exc:
        tasks.start_task(store, environment="测试环境")
    options = exc.value.result
    assert options["status"] == "ambiguous_site"
    assert [choice["label"] for choice in options["targets"]] == ["Aweb（测试环境）", "Bweb（测试环境）"]
    with store._transaction() as db:
        assert db.execute("SELECT count(*) FROM query_methods").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM browser_tasks").fetchone()[0] == 0
    batch = tasks.start_task(store, environment="测试环境", all_sites=True, site_names=["Bweb", "Cweb", "Aweb"])
    assert batch["status"] == "site_targets" and batch["missing_sites"] == ["Cweb"]
    assert batch["targets"] == list(reversed(options["targets"]))
    opened = []
    proofs = {b_test: "当前身份没有访问权限", a_test: "查询回执 A01", a_prod: "生产回执"}

    def open_target(url, **settings):
        """按打开的合成部署返回该站自己的页面证据。"""
        opened.append(url)
        return {"pid": os.getpid(), "url": url}, {"title": "回执", "snapshot": "- paragraph: " + proofs[url]}

    def observe_target(handle, action):
        """在同一个窗口重新读取拒绝访问的证据，供结案核实。"""
        return {"title": "回执", "snapshot": "- paragraph: " + proofs[handle["url"]]}

    monkeypatch.setattr(tasks.browser, "start_browser", open_target)
    monkeypatch.setattr(tasks.browser, "browser_action", observe_target)
    monkeypatch.setattr(tasks.browser, "close_browser", lambda handle: None)
    runs = []
    for target, status, url in zip(batch["targets"], ["blocked", "found"], [b_test, a_test]):
        run = tasks.start_task(store, environment="测试环境", deployment_id=target["deployment_id"])["run_id"]
        record = tasks.finish_task(store, run, status, proofs[url])
        assert record["outcome"] == status and record["deployment"]["deployment_id"] == target["deployment_id"]
        assert proofs[url] in record["reason"]
        runs.append(run)
    assert len(set(runs)) == 2 and opened == [b_test, a_test]
    with pytest.raises(SiteConfigError, match="原环境"):
        tasks.start_task(store, environment="生产环境", deployment_id=batch["targets"][0]["deployment_id"])
    sole = tasks.start_task(store, environment="生产环境")
    assert sole["environment"] == "生产环境" and sole["site_name"] == "Aweb" and opened[-1] == a_prod


def test_address_change_removes_old_candidate_but_preserves_direct_history_and_unnamed_site(tmp_path):
    """改址后环境清单只列新入口和独立登记的网址；显式重看旧 URL 不会使它重新出现在清单。"""
    store = Store(tmp_path / "atlas.sqlite3")
    old, new, unnamed = "https://old.example/", "https://new.example/", "https://unnamed.example/"
    env = "测试环境"
    run, _, _ = store.prepare_named_read("Aweb", env, old)
    store.finish(run, "read", "已读取原首页。", "原首页", None)
    history = store.get(run)
    store.begin_site_read(unnamed, env)
    store.update_site_address("Aweb", env, new)
    with store._transaction() as db:
        for requested in (None, env):
            assert tasks.locate(store, db, old, None, requested, True)[0]["deployment_id"] == history["deployment"]["deployment_id"]
        assert {row["entry_url"] for row in tasks.deployment_candidates(db, env)} == {new, unnamed}
        with pytest.raises(SiteConfigError, match="原环境"):
            tasks.locate(store, db, None, None, env, False, deployment_id=history["deployment"]["deployment_id"])
    batch = tasks.start_task(store, environment=env, all_sites=True)
    assert {item["label"] for item in batch["targets"]} == {"Aweb（测试环境）", "https://unnamed.example/（测试环境）"}
    assert store.get(run) == history
    store.update_site_address("Aweb", env, old)
    with store._transaction() as db:
        assert store._find_site(db, "Aweb", env)["deployment_id"] == history["deployment"]["deployment_id"]
        assert {row["entry_url"] for row in tasks.deployment_candidates(db, env)} == {old, unnamed}


@pytest.mark.parametrize("old_version", [2, 3])
def test_upgrade_keeps_finished_run_and_its_steps(tmp_path, monkeypatch, old_version):
    """从历史结构增量加入当前登录选择，原运行及步骤仍可查，未验证过的方式保持未知。"""
    path = tmp_path / "atlas.sqlite3"
    with monkeypatch.context() as legacy:
        legacy.setattr(Store, "_add_login_choices", staticmethod(lambda db: db.execute(f"PRAGMA user_version={RUN_STORE_VERSION}")))
        store = Store(path)
    run, _ = store.begin_site_read("https://example.test/", "测试环境")
    store.finish(run, "read", "已取得公开结果。", "入口", None)
    original = store.get(run)
    with closing(sqlite3.connect(path)) as db, db:
        target = db.execute("SELECT target_key FROM runs WHERE run_id=?", (run,)).fetchone()[0]
        for number in (1, 2):
            account = "synthetic-" + str(number)
            db.execute("INSERT INTO deployment_accounts VALUES(?,?,?,?,?,?,?)", (
                account, target, number, _seal({"name": account}, account + "/name"),
                _seal({"password": "test", "login": "https://example.test"}, account + "/password"),
                _seal({"cookies": []}, account + "/session"), number))
        existing = db.execute("SELECT * FROM deployment_accounts ORDER BY number").fetchall()
        if old_version == 2:
            for table in ("query_methods", "browser_tasks", "browser_entries"):
                db.execute("DROP TABLE " + table)
        db.execute(f"PRAGMA user_version={old_version}")
    assert Store(path).get(run) == original
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == RUN_STORE_VERSION
        migrated = db.execute("""SELECT account_id,deployment_id,number,username,credentials,session,revision
                               FROM deployment_accounts ORDER BY number""").fetchall()
        assert migrated == existing
        assert db.execute("SELECT count(*) FROM deployment_accounts WHERE last_method IS NULL AND last_run IS NULL").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM private_account_refs").fetchone()[0] == 0


def test_result_evidence_across_nodes():
    """同一页上的编号、状态、回执可直接组合；其他记录的值和引用标记不能充当证据。"""
    obs = {"title": "查询结果", "snapshot": '- heading "查询结果" [level=1]\n'
           '- paragraph [ref=s5:e2]: 申请编号 A-01\n- paragraph [ref=s5:e3]: 当前状态 待确认\n'
           '- paragraph [ref=s5:e4]: 本次回执 ACK-09'}
    fields = ["申请编号 A-01", "当前状态 待确认", "本次回执 ACK-09"]
    assert tasks.visible_evidence(obs, fields) == " · ".join(fields)
    assert tasks.visible_evidence(obs, "\n".join(fields)) == " · ".join(fields)
    assert tasks.visible_evidence(obs, " ".join(fields)) == " ".join(fields)
    for wrong in (["申请编号 A-01", "本次回执 ACK-08"], "s5:e4", "已完成"):
        with pytest.raises(SiteConfigError):
            tasks.visible_evidence(obs, wrong)


@pytest.mark.parametrize(("login", "paused_status"), [(True, "waiting"), (False, "running")])
def test_render_pause_preserves_window_and_explicit_resume(tmp_path, monkeypatch, login, paused_status):
    """模拟慢页、结案请求与继续等待，核对运行归属、等待历史及页面恢复后的真实结果。"""
    store = Store(tmp_path / "atlas.sqlite3")
    handle = {"pid": os.getpid(), "port": 1, "token": "local"}
    blank = {"title": "测试入口", "snapshot": "", "render": {"state": "loading", "signal": "blank", "waited_seconds": 6}}
    paused = {**blank, "render": {"state": "timed_out", "signal": "blank", "waited_seconds": 60}}
    ready = {**blank, "snapshot": '- textbox "手机号"', "render": {"state": "ready", "signal": "interactive", "waited_seconds": 61}}
    waits, closed = [], []

    def wait_for_render(connection, *, restart):
        """计数实际等待调用，用同一个连接在明确续等时交还加载完成的表单。"""
        assert connection == handle
        waits.append(restart)
        return ready if restart else paused

    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: (handle, blank))
    monkeypatch.setattr(tasks.browser, "wait_for_render", wait_for_render)
    monkeypatch.setattr(tasks.browser, "close_browser", closed.append)
    first = tasks.start_task(store, "https://slow.example.test/", environment="测试环境", login=login)
    run = first["run_id"]
    private_task(store, {"session": "slow-chat", "action": "bind_browser"}, run)
    result = tasks.finish_task(store, run, "blocked", "测试入口")
    assert result["waiting_for_render"] and result["status"] == paused_status and "60 秒" in result["reason"]
    assert tasks.step_task(store, run, "observe")["waiting_for_render"] and waits == [False] and not closed
    last = {"session": "slow-chat", "action": "last_browser_target"}
    assert private_task(store, last, None)["waiting_for_render"]
    assert private_task(store, {**last, "session": "another-chat"}, None) == {}
    assert tasks.step_task(store, run, "continue_render")["observation"] == ready and waits == [False, True]
    assert "waiting_for_render" not in private_task(store, last, None)
    monkeypatch.setattr(tasks.browser, "browser_action", lambda connection, action: ready)
    for old_title in ("测试入口", "测试入"):
        rejected = tasks.finish_task(store, run, "blocked", old_title)
        assert rejected["status"] == "running" and rejected["observation"] == ready and not closed
    final = tasks.finish_task(store, run, "found", "手机号")
    assert final["status"] == "read" and closed == [handle]
    assert any("60 秒" in step["detail"] for step in final["steps"])


def test_render_wait_does_not_replay_click_and_accepts_real_http_failure(tmp_path, monkeypatch):
    """工作页加载中收到重复点击只观察；随后允许用真实主文档 HTTP 错误结束任务。"""
    store = Store(tmp_path / "atlas.sqlite3")
    handle = {"pid": os.getpid(), "port": 1, "token": "local"}
    blank = {"title": "读取中", "snapshot": "", "render": {"state": "loading", "signal": "loading_indicator", "waited_seconds": 6}}
    error = {"title": "HTTP 503", "snapshot": "", "render": {"state": "ready", "signal": "http_error",
                                                               "http_status": 503, "waited_seconds": 20}}
    calls = []
    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: (handle, blank))
    monkeypatch.setattr(tasks.browser, "wait_for_render", lambda connection, *, restart: error)
    monkeypatch.setattr(tasks.browser, "browser_action", lambda connection, action: calls.append(action) or error)
    monkeypatch.setattr(tasks.browser, "close_browser", lambda connection: None)
    run = tasks.start_task(store, "https://slow.example.test/")["run_id"]
    refreshed = tasks.step_task(store, run, "click", ref="old")
    assert refreshed["status"] == "running" and refreshed["observation"] == error and not calls
    result = tasks.finish_task(store, run, "blocked", "HTTP 503")
    assert calls == ["observe"] and result["outcome"] == "blocked" and "503" in result["reason"]


def test_explicit_cancel_closes_only_paused_window(tmp_path, monkeypatch):
    """达到等待时限并收到结束指令后只关一次，历史可按原号查询。"""
    store = Store(tmp_path / "atlas.sqlite3")
    handle = {"pid": os.getpid(), "port": 1, "token": "local"}
    paused = {"title": "等候", "snapshot": "", "render": {"state": "timed_out", "signal": "blank", "waited_seconds": 62}}
    closed = []
    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: (handle, paused))
    monkeypatch.setattr(tasks.browser, "close_browser", closed.append)
    run = tasks.start_task(store, "https://slow.example.test/")["run_id"]
    assert tasks.step_task(store, run, "cancel_render")["outcome"] == "skipped"
    assert tasks.step_task(store, run, "cancel_render")["outcome"] == "skipped" and closed == [handle]


@pytest.mark.parametrize("check", ["confirm_login", "finish"])
def test_live_login_check_observes_pending_navigation(tmp_path, monkeypatch, check):
    """上一步表单已就绪，但提交后读取到空壳时保留现场，等受保护页面加载后再核实。"""
    store = Store(tmp_path / "atlas.sqlite3")
    handle = {"pid": os.getpid(), "port": 1, "token": "local"}
    before = {"title": "业务入口", "snapshot": '- button "登录"', "render": {"state": "ready", "signal": "interactive"}}
    loading = {"title": "工作台", "snapshot": "", "render": {"state": "loading", "signal": "blank", "waited_seconds": 6}}
    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: (handle, before))
    monkeypatch.setattr(tasks.browser, "browser_action", lambda connection, action: loading)
    run = tasks.start_task(store, "https://slow.example.test/", environment="测试环境", login=True)["run_id"]
    result = (tasks.finish_task(store, run, "authenticated", "工作台") if check == "finish" else
              tasks.step_task(store, run, "confirm_login", value="工作台"))
    assert result["status"] == "running" and result["observation"] == loading
    assert store.get(run)["finished_at"] is None


def test_task_busy_then_resumes_and_preserves_opaque_url(tmp_path, monkeypatch):
    """并发工具不能抢正在操作的浏览器，含参数的入口只在本机解密后交给浏览器。"""
    store = Store(tmp_path / "atlas.sqlite3")
    address = "https://portal.example.test/业务?ticket=synthetic-secret"
    observation = {"title": "业务", "snapshot": '- paragraph: 今日可查', "tab": 1}
    opened = []

    def open_browser(url, **settings):
        """记录实际传入驱动的网址，并提供只在测试进程有效的任务连接。"""
        opened.append(url)
        return {"pid": os.getpid(), "port": 1, "token": "synthetic-handle"}, observation

    monkeypatch.setattr(tasks.browser, "start_browser", open_browser)
    monkeypatch.setattr(tasks.browser, "browser_action", lambda connection, action: observation)
    monkeypatch.setattr(tasks.browser, "close_browser", lambda handle: None)
    first = tasks.start_task(store, address, "测试业务", "测试环境")
    run = first["run_id"]
    row, handle = tasks.claim_action(store, run)
    assert handle["pid"] == os.getpid()
    concurrent, second = tasks.claim_action(store, run)
    assert concurrent["phase"] == "acting" and second is None
    tasks.record_observation(store, row, observation)
    assert tasks.finish_task(store, run, "found", "今日可查")["outcome"] == "found"
    again = tasks.start_task(store, site_name="测试业务")
    assert opened == [address, address]
    assert tasks.finish_task(store, again["run_id"], "found", "今日可查")["reason"].endswith("今日可查")
    for plain in (b"synthetic-secret", b"synthetic-handle"):
        assert plain not in store.db_path.read_bytes()


def test_retry_uses_the_bound_conversation_and_original_deployment(tmp_path, monkeypatch):
    """私有卡续办或宿主重开后按当前对话找回目标，其他对话和全库唯一查询都不能替登录选站。"""
    path = tmp_path / "atlas.sqlite3"
    store = Store(path)
    address = "https://portal.example.test/login?ticket=synthetic-secret"
    observation = {"title": "账号入口", "snapshot": "- paragraph: 用户名或密码错误", "tab": 1}
    opened = []

    def open_browser(url, **settings):
        """记录重开地址，并返回带可见拒绝原因的合成观察。"""
        opened.append(url)
        return {"pid": os.getpid(), "port": 1, "token": "synthetic-handle", "url": url}, observation

    def current_page(handle, action, **kwargs):
        """两个窗口返回各自正文，已学习的公开入口须有真实查询操作。"""
        if handle["url"] == address:
            return observation
        result = {"title": "业务入口", "snapshot": "- paragraph: 已查到公开记录"}
        if action == "click":
            result["performed"] = {"action": action, "role": "button", "name": "查询"}
        return result

    monkeypatch.setattr(tasks.browser, "browser_action", current_page)
    monkeypatch.setattr(tasks.browser, "start_browser", open_browser)
    monkeypatch.setattr(tasks.browser, "close_browser", lambda handle: None)
    first = tasks.start_task(store, address, "测试门户", "生产环境", login=True)["run_id"]
    session = {"session": "first-chat"}
    private_task(store, {**session, "action": "bind_browser"}, first)
    result = tasks.finish_task(store, first, "invalid_credentials", "用户名或密码错误")
    assert result["outcome"] == "invalid_credentials" and result["status"] == "blocked"
    assert "站点拒绝了登录凭据" in result["reason"]

    other = tasks.start_task(store, "https://other.example.test/", environment="测试环境")["run_id"]
    private_task(store, {"session": "other-chat", "action": "bind_browser"}, other)
    monkeypatch.setattr(tasks.browser, "clean_method", lambda handle, method: method)
    tasks.step_task(store, other, "click", ref="s1:e1")
    tasks.finish_task(store, other, "found", "已查到公开记录", method="打开查询入口")
    # 重新从磁盘读取，避免用仍在内存里的上一轮授权蒙混通过。
    reopened = Store(path)
    target = private_task(reopened, {**session, "action": "last_browser_target"}, None)
    assert target == {"run_id": first, "site_name": "测试门户", "environment": "生产环境"}
    assert private_task(reopened, {"session": "fresh-chat", "action": "last_browser_target"}, None) == {}
    with reopened._transaction() as db:
        assert tasks.locate(reopened, db, None, None, None, False)[1] == "https://other.example.test/"
        with pytest.raises(SiteConfigError, match="请指明要登录"):
            tasks.locate(reopened, db, None, None, None, True)
        with pytest.raises(SiteConfigError, match="环境与原任务不同"):
            tasks.locate(reopened, db, None, None, "测试环境", True, previous_run_id=first)
        with pytest.raises(SiteConfigError, match="切换站点"):
            tasks.locate(reopened, db, "https://other.example.test/", None, None, True, previous_run_id=first)
    retry = tasks.start_task(reopened, login=True, previous_run_id=first, login_method="verification_code")
    assert retry["environment"] == "生产环境" and opened[-1] == address
    with pytest.raises(SiteConfigError, match="找不到已绑定"):
        tasks.start_task(reopened, login=True, previous_run_id=retry["run_id"])
