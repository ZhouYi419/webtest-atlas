"""核对浏览器新契约里的历史、同页多段证据和任务互斥。"""

import os
import sqlite3
from contextlib import closing

import pytest

from webtest_atlas import browser_tasks as tasks
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.store import Store
from webtest_atlas.task_accounts import private_task


def test_upgrade_keeps_finished_run_and_its_steps(tmp_path):
    """向已有第二版运行库添加浏览器表时，原 ID 仍查回同一站点、结果和步骤。"""
    path = tmp_path / "atlas.sqlite3"
    store = Store(path)
    run, _ = store.begin_site_read("https://example.test/", "测试环境")
    store.finish(run, "read", "已取得公开结果。", "入口", None)
    original = store.get(run)
    with closing(sqlite3.connect(path)) as db, db:
        for table in ("query_methods", "browser_tasks", "browser_entries"):
            db.execute("DROP TABLE " + table)
        db.execute("PRAGMA user_version=2")
    assert Store(path).get(run) == original
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3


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
        return {"pid": os.getpid(), "port": 1, "token": "synthetic-handle"}, observation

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
    tasks.finish_task(store, other, "found", "账号入口", method="打开查询入口")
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
