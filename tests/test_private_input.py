"""隔离核对 DSH 读取待办或提交卡片时使用的实际 Python 入口。"""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from webtest_atlas.store import RUN_STORE_VERSION, Store
from webtest_atlas.site_config import _seal


def request(path, action, run=None):
    """仅向合成运行库发送一条本机卡片请求，并取回公开回执。"""
    project = Path(__file__).resolve().parents[1]
    env = {**os.environ, "WEBTEST_ATLAS_DB": str(path), "PYTHONPATH": str(project / "src")}
    data = {"action": action, "session": "synthetic-session"}
    if run:
        data["run"] = run
    result = subprocess.run([sys.executable, "-B", str(project / "integrations/dsh/private_input.py")],
                            cwd=project, env=env, input=json.dumps(data).encode(), capture_output=True,
                            timeout=20, check=True)
    return json.loads(result.stdout)


def test_private_endpoint_does_not_create_or_upgrade(tmp_path):
    """真实卡入口对缺库和 v2 不落盘；绑定及提交明确报告需要由匹配的宿主准备运行库。"""
    path = tmp_path / "未建目录" / "atlas.sqlite3"
    run = "91ecc3d9-52ac-4593-b81d-63c69698be85"
    assert request(path, "pending") == {"run": None}
    assert request(path, "receivers") == {"receivers": []}
    assert request(path, "card", run) == {"status": "closed"}
    assert "运行库尚未就绪" in request(path, "submit", run)["reason"]
    assert not path.parent.exists()
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE history(run_id TEXT)")
        db.execute("INSERT INTO history VALUES('original')")
        db.execute("PRAGMA user_version=2")
    original = path.read_bytes()
    assert request(path, "pending") == {"run": None}
    assert request(path, "owns_browser", run) == {"status": "closed"}
    for action in ("bind_browser", "submit", "skip"):
        result = request(path, action, run)
        assert result["status"] == "error"
        assert "版本为 2" in result["reason"] and f"需要版本 {RUN_STORE_VERSION}" in result["reason"]
    assert path.read_bytes() == original


def test_private_card_reads_share_existing_writer(tmp_path):
    """主宿主正在写时，待办、当前卡、归属和回执均能读取自己的已提交任务。"""
    path = tmp_path / "正常 # % 运行库.sqlite3"
    store = Store(path)
    run, _ = store.begin_site_read("https://example.test/", "测试环境")
    with store._transaction() as db:
        db.execute("""INSERT INTO browser_tasks(run_id,deployment_id,phase,new_account,login_origin,private_fields)
                    SELECT run_id,target_key,'input',0,'https://example.test',? FROM runs WHERE run_id=?""",
                   (_seal({"username_ref": "s1:e1", "password_ref": "s1:e2", "methods": ["password"],
                           "fixed_method": "password", "card_id": "test-card"}, run + "/fields"), run))
    assert request(path, "bind_browser", run) == {"status": "bound"}
    with store._transaction(mode="ro") as reader, pytest.raises(sqlite3.OperationalError) as denied:
        reader.execute("UPDATE browser_tasks SET session_id='read-only' WHERE run_id=?", (run,))
    assert denied.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE browser_tasks SET session_id='uncommitted-other-session' WHERE run_id=?", (run,))
        assert request(path, "pending") == {"run": run, "card_id": "test-card"}
        assert request(path, "card", run)["status"] == "input"
        assert request(path, "owns_browser", run) == {"status": "bound"}
        assert request(path, "bind", run) == {"status": "bound", "card_id": "test-card"}
        writer.rollback()
    with store._transaction() as db:
        db.execute("UPDATE browser_tasks SET phase='ready' WHERE run_id=?", (run,))
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert request(path, "receipt", run)["resume_browser"] is True
        writer.rollback()
