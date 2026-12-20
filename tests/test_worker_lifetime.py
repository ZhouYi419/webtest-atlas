"""真实回环浏览器在无人继续调用及宿主突然退出时的收尾行为。"""

import os
import subprocess
import sys
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

import pytest

from examples.functional_site import ORIGINAL, functional_site
from test_functional_flow import approve, propose
from webtest_atlas import browser_tasks as tasks
from webtest_atlas.store import Store, _owner_exited


def _wait_for_exit(store, run):
    """只查实际进程，不调 get 或 step_task 代替工作进程收尾。"""
    with store._transaction(mode="ro") as db:
        pid, stamp = db.execute("SELECT owner_pid,owner_stamp FROM runs WHERE run_id=?", (run,)).fetchone()
    deadline = monotonic() + 12
    while not _owner_exited(pid, stamp) and monotonic() < deadline:
        sleep(.1)
    assert _owner_exited(pid, stamp)
    with store._transaction(mode="ro") as db:
        row = db.execute("""SELECT finished_at,phase,outcome,handle FROM runs JOIN browser_tasks USING(run_id)
                          WHERE run_id=?""", (run,)).fetchone()
        assert row["finished_at"] and row["phase"] == "done" and not row["handle"]
        return row["outcome"]


def test_expiry_cannot_finish_a_live_claim_or_another_owner(tmp_path, monkeypatch):
    """工作进程刚返回回执时，宿主仍可能在保存结果。只有原进程且领取已结束才能写终态。"""
    store = Store(tmp_path / "lease.sqlite3")
    binding = {}

    def launch(url, **options):
        """将当前进程登记为工作进程，取得与真实启动相同的运行归属。"""
        binding.update(options["lifetime"])
        return {"pid": os.getpid()}, {"snapshot": "- paragraph: 测试记录"}

    monkeypatch.setattr(tasks.browser, "start_browser", launch)
    run = tasks.start_task(store, "https://example.test/", mode="test")["run_id"]
    tasks.claim_action(store, run)
    binding["deadline"] = "2000-01-01T00:00:00.000000+00:00"
    with store._transaction() as db:
        db.execute("UPDATE exploration_runs SET deadline_at=? WHERE run_id=?", (binding["deadline"], run))
    assert not tasks.worker_finished(binding)
    with store._transaction() as db:
        assert tasks.task_row(db, run)["phase"] == "acting"
        db.execute("UPDATE browser_tasks SET phase='active',actor_pid=NULL,actor_stamp=NULL WHERE run_id=?", (run,))
        db.execute("UPDATE runs SET owner_pid=? WHERE run_id=?", (os.getpid() + 1, run))
    assert tasks.worker_finished(binding)
    with store._transaction() as db:
        assert tasks.task_row(db, run)["phase"] == "active"
        db.execute("UPDATE runs SET owner_pid=? WHERE run_id=?", (os.getpid(), run))
    assert tasks.worker_finished(binding)
    assert store.get(run)["outcome"] == "test_budget"


@pytest.mark.browser
@pytest.mark.parametrize(("mode", "outcome"), [("test", "test_budget"), ("explore", "exploration_budget")])
def test_idle_budget_releases_only_its_own_worker(tmp_path, monkeypatch, mode, outcome):
    """预算到期后不再提交工具请求，原进程自行退出，另一个运行仍能操作。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "临时 运行库.sqlite3")
    with functional_site() as site:
        url = f"http://127.0.0.1:{site.server_port}/product"
        sibling = tasks.start_task(store, url, mode="test")["run_id"]
        try:
            first = tasks.start_task(store, url, mode=mode, max_seconds=4)
            run = first["run_id"]
            try:
                assert first["status"] == "running"
                assert _wait_for_exit(store, run) == outcome
                ended = store.get(run)
                assert ended["status"] == "read" and "预算" in ended["reason"]
                assert tasks.step_task(store, sibling, "observe")["status"] == "running"
                assert not site.calls
            finally:
                if not store.get(run)["finished_at"]:
                    tasks.step_task(store, run, "stop_tests" if mode == "test" else "stop_exploration")
        finally:
            tasks.step_task(store, sibling, "stop_tests")


def _crash_host():
    """仅供本文件的隔离子进程使用，等父测试确认合成请求在途后模拟宿主崩溃。"""
    sys.stdin.buffer.read(1)
    os._exit(42)


def _start_host():
    """在单独解释器中经本机卡确认合成商品修改或对话许可。"""
    store = Store(sys.argv[1])
    chat = sys.argv[3] == "chat"
    url = f"http://127.0.0.1:{int(sys.argv[2])}" + ("/chat" if chat else "/product")
    run = tasks.start_task(store, url, mode="test", environment="测试")["run_id"]

    def step(action, **kwargs):
        """沿用当前子进程的原运行及领取号。"""
        return tasks.step_task(store, run, action, **kwargs)

    propose(store, run, step, checks=["edit"], **({"conversation": True} if chat else {"fields": ["品名"]}))
    approve(store, run)
    Thread(target=_crash_host, daemon=True).start()
    step("check_test")


@pytest.mark.browser
@pytest.mark.parametrize("chat", [False, True])
def test_host_crash_during_submit_preserves_recovery_and_closes_worker(tmp_path, chat):
    """宿主未拿到回执时，允许在途恢复，禁止新消息。历史保留待确认原值和用例号。"""
    store = Store(tmp_path / "isolated.sqlite3")
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, WEBTEST_ATLAS_HEADED="0", WEBTEST_ATLAS_DB=str(store.db_path),
               PYTHONPATH=os.pathsep.join((str(root), str(root / "src"))))
    with functional_site("hold-chat" if chat else "hold") as site:
        cmd = [sys.executable, "-X", "utf8", __file__, str(store.db_path), str(site.server_port),
               "chat" if chat else "product"]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, env=env) as host:
            try:
                assert site.entered.wait(18)
                with store._transaction(mode="ro") as db:
                    run, = db.execute("SELECT run_id FROM runs").fetchone()
                host.stdin.write(b"x")
                host.stdin.flush()
                assert host.wait(6) == 42
            finally:
                site.release.set()
        try:
            assert _wait_for_exit(store, run) == "interrupted"
            assert site.state == ORIGINAL and len(site.calls) == (1 if chat else 2)
            assert len(site.history) == int(chat)
        finally:
            record = store.get(run)
        assert record["test"]["recovery"] == "pending" and record["test"]["active_case"] == 1
        assert "禁止重发" in record["reason"]
        assert store.get(run) == record and len(site.calls) == (1 if chat else 2)


if __name__ == "__main__":
    _start_host()
