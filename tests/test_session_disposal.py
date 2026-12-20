"""DSH 真正卸载会话时，通过本机私有入口停止原会话的浏览器和正在执行的功能测试。"""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import time_ns

import pytest

from examples.functional_site import ORIGINAL, functional_site
from test_functional_flow import approve, private, propose
from test_query_testing import running_test
from test_worker_lifetime import _wait_for_exit
from webtest_atlas import browser_tasks as tasks
from webtest_atlas.functional_access import original, private_state
from webtest_atlas.site_config import _unseal
from webtest_atlas.store import Store


def dispose(store, session, disposed_at=None):
    """向真实私有子进程传入合成宿主事件，使用已在临时目录建立的运行库。"""
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, WEBTEST_ATLAS_DB=str(store.db_path), PYTHONPATH=str(root / "src"))
    data = {"action": "dispose_session", "session": session,
            "disposed_at": time_ns() // 1_000_000 if disposed_at is None else disposed_at}
    result = subprocess.run([sys.executable, "-B", str(root / "integrations/dsh/private_input.py")],
                            cwd=root, env=env, input=json.dumps(data).encode(), capture_output=True,
                            timeout=20, check=True)
    return json.loads(result.stdout)


@pytest.mark.browser
def test_cancelled_start_without_tool_result_releases_only_unbound_runs(tmp_path, monkeypatch):
    """开页时主机取消工具回执，未交接的任务自行退出。同时启动且已绑定的会话仍可继续操作。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setenv("WEBTEST_ATLAS_DSH_BINDING", "1")
    store = Store(tmp_path / "atlas.sqlite3")
    with functional_site() as site:
        url = f"http://127.0.0.1:{site.server_port}/product"
        bound = tasks.start_task(store, url, mode="test")["run_id"]
        try:
            assert private(store, bound, "bind_browser", "other")["status"] == "bound"
            test = tasks.start_task(store, url, mode="test")["run_id"]
            ordinary = tasks.start_task(store, url)["run_id"]
            assert _wait_for_exit(store, test) == "test_stopped"
            assert _wait_for_exit(store, ordinary) == "skipped"
            assert "DSH" in store.get(ordinary)["reason"]
            assert any("DSH" in s["detail"] for s in store.get(test)["steps"])
            assert tasks.step_task(store, bound, "observe")["status"] == "running"
            assert not site.calls
        finally:
            tasks.step_task(store, bound, "stop_tests")


@pytest.mark.browser
def test_dispose_closes_all_bound_older_browsers_only(tmp_path, monkeypatch):
    """同一会话的测试和普通任务都应结束。保护另一会话以及销毁后才发起的同号新任务。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "合成.sqlite3")
    runs = []
    with functional_site() as site:
        url = f"http://127.0.0.1:{site.server_port}/product"

        def start(mode, session):
            """按真实工具先打开目标再绑定会话，不给会话销毁入口传入具体运行号。"""
            run = tasks.start_task(store, url, mode=mode)["run_id"]
            runs.append(run)
            assert private(store, run, "bind_browser", session)["status"] == "bound"
            return run

        try:
            chat = "original"
            old = start("task", chat)
            test = start("test", chat)
            timestamp = time_ns() // 1_000_000
            other = start("test", "different")
            later = start("explore", chat)
            assert dispose(store, "", timestamp)["status"] == "invalid"
            assert dispose(store, chat, timestamp + 3_600_000)["status"] == "invalid"
            assert dispose(store, chat, timestamp) == {"status": "closed", "count": 2}
            assert _wait_for_exit(store, old) == "skipped"
            assert _wait_for_exit(store, test) == "test_stopped"
            assert dispose(store, chat, timestamp) == {"status": "closed", "count": 0}
            for run in (other, later):
                assert tasks.step_task(store, run, "observe")["status"] == "running"
            assert dispose(store, chat) == {"status": "closed", "count": 1}
            assert _wait_for_exit(store, later) == "exploration_stopped"
            assert not site.calls
        finally:
            for run in runs:
                with store._transaction(mode="ro") as db:
                    handle = tasks.task_row(db, run)["handle"]
                if handle:
                    tasks.browser.close_browser(_unseal(handle, run + "/browser"))


@pytest.mark.browser
def test_disposed_session_preserves_inflight_save_and_restore(tmp_path, monkeypatch):
    """保存请求已到站时只请求停止，待独立回读与恢复结束再关窗口，留下未执行的下一项。"""
    with functional_site("hold") as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        propose(store, run, step, checks=["edit"])
        approve(store, run)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(step, "check_test")
            try:
                assert site.entered.wait(12)
                assert dispose(store, "local") == {"status": "closed", "count": 1}
                with store._transaction(mode="ro") as db:
                    assert tasks.exploration_row(db, run)["stop_requested"]
                    assert tasks.task_row(db, run)["phase"] == "acting"
                    record, _ = private_state(db, run)
                    assert record["recovery"] == "pending" and record["active_case"] == 1
                    assert original(record)["controls"]["品名"]["value"] == ORIGINAL["title"]
            finally:
                site.release.set()
            ended = future.result(timeout=20)
        assert ended["test"]["recovery"] == "restored" and ended["test"]["pending"] == 1
        assert _wait_for_exit(store, run) == "test_stopped"
        assert len(site.calls) == 2 and site.state == ORIGINAL


@pytest.mark.browser
def test_disposal_keeps_pending_recovery_without_replaying_request(tmp_path, monkeypatch):
    """提交重定向后尚未核实原记录。销毁会话必须保留原值及异常步骤，不能再次访问站点。"""
    with functional_site("redirect") as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        propose(store, run, step, checks=["edit"], fields=["单价"])
        approve(store, run)
        report = step("check_test")["test"]
        assert report["active_case"] == 1 and report["recovery"] == "pending"
        reads = len(site.reads)
        assert dispose(store, "local") == {"status": "closed", "count": 1}
        assert _wait_for_exit(store, run) == "test_stopped"
        final = store.get(run)["test"]
        assert final["active_case"] == 1 and final["recovery"] == "pending"
        assert final["cases"] == report["cases"]
        with store._transaction(mode="ro") as db:
            record, _ = private_state(db, run)
            assert original(record)["controls"]["单价"]["value"] == ORIGINAL["price"]
        assert len(site.calls) == 1 and len(site.reads) == reads
