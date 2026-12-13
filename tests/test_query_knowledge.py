"""核对项目知识的来源、迁移、账号边界、目标检索及探索进度。"""

import json

import pytest

from webtest_atlas import query_knowledge, store as store_module
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.store import Store, _utc_now


def browser_run(store, db, address, account=None):
    """登记合成站任务及可选身份，交还运行和所属部署。"""
    deployment = store._resolve_entry(db, address, "测试环境")["deployment_id"]
    if account:
        number = db.execute("SELECT count(*)+1 FROM deployment_accounts WHERE deployment_id=?", (deployment,)).fetchone()[0]
        db.execute("""INSERT INTO deployment_accounts(account_id,deployment_id,number,username) VALUES(?,?,?,?)
                    ON CONFLICT(account_id) DO NOTHING""", (account, deployment, number, b"synthetic"))
    run, _ = store._begin(db, "read", None, "打开合成站。")
    db.execute("""INSERT INTO browser_tasks(run_id,deployment_id,account_id,phase,new_account,authenticated)
        VALUES(?,?,?,'active',0,?)""", (run, deployment, account, bool(account)))
    return run, deployment


def discovery(store, db, run, deployment, module, operation, *, account=None, status="verified", method_id=None):
    """用合成的步骤回执调用真实入库入口，知识只保留允许的字段。"""
    now = _utc_now()
    proof = "本次页面回执 TEST-PRIVATE-SAMPLE"
    step = store._step(db, run, "read", proof, now)
    saved = query_knowledge.record_discovery(
        db, run_id=run, deployment_id=deployment, account_id=account, module=module, operation=operation,
        status=status, parameters=["申请编号"], method="打开导航并从状态列读结果。" if status == "verified" else "",
        actions=[{"action": "click", "role": "button", "name": "查询", "value": "synthetic-value"}], proof=proof,
        source_step=step, recorded_at=now, method_id=method_id, request_state="verified" if status == "verified" else "pending",
        requests=[{"method": "POST", "path_template": "/api/v1/search/{value}", "status": 200, "body": "synthetic-body"},
                  {"method": "GET", "path_template": "/api/search?token=raw", "status": 200}])
    return saved, step


def test_target_matches_older_method_after_reopen_and_respects_scope(tmp_path):
    """旧于最近十条的匹配仍会排第一，公开、身份和环境范围先于目标匹配生效。"""
    path = tmp_path / "atlas.db"
    store = Store(path)
    with store._transaction() as db:
        run, deployment = browser_run(store, db, "https://learn-a.test/", "synthetic-one")
        target, source_step = discovery(store, db, run, deployment, "申请办理", "按编号查询申请", account="synthetic-one")
        for index in range(12):
            discovery(store, db, run, deployment, "收件管理", f"核对第{index}类收件", account="synthetic-one")
        distinct, _ = discovery(store, db, run, deployment, "收件管理", "打开收件详情", account="synthetic-one")
        another_id, same_deployment = browser_run(store, db, "https://learn-a.test/", "synthetic-two")
        assert same_deployment == deployment
        private_other, _ = discovery(store, db, another_id, deployment, "申请办理", "按编号查询申请", account="synthetic-two")
        other_run, other_deployment = browser_run(store, db, "https://learn-b.test/")
        discovery(store, db, other_run, other_deployment, "申请办理", "按编号查询申请")
        public_run, _ = browser_run(store, db, "https://learn-a.test/")
        public, _ = discovery(store, db, public_run, deployment, "公开帮助", "查看公告")

    with Store(path)._transaction(mode="ro") as db:
        latest = query_knowledge.load_methods(db, deployment, "synthetic-one")
        assert target not in {method["method_id"] for method in latest}
        assert distinct in {method["method_id"] for method in latest}
        matching = query_knowledge.load_methods(db, deployment, "synthetic-one", "申请编号对应的状态帮我查一条")
        assert matching[0]["method_id"] == target
        assert matching[0]["source_run"] == run and matching[0]["source_step"] == source_step
        assert private_other not in {method["method_id"] for method in matching}
        assert query_knowledge.get_method(db, other_deployment, None, target) is None
        assert {method["method_id"] for method in query_knowledge.load_methods(db, deployment, None)} == {public}


def test_verification_history_preserves_evidence_and_exports_allowlisted_fields(tmp_path):
    """复核失败仍保留旧的可用方法，其依据和新发现从对应的运行步骤回读。"""
    store = Store(tmp_path / "atlas.db")
    with store._transaction() as db:
        run, deployment = browser_run(store, db, "https://learn-a.test/")
        db.execute("INSERT INTO exploration_runs(run_id,mode,step_limit,step_count) VALUES(?,'explore',8,4)", (run,))
        method_id, verified = discovery(store, db, run, deployment, "申请办理", "查申请")
        refreshed, denied = discovery(store, db, run, deployment, "申请办理", "查申请", status="denied", method_id=method_id)
        discovery(store, db, run, deployment, "系统设置", "设置页面", status="observed")
        assert refreshed == method_id
        export = query_knowledge.export_methods(db, deployment, None)
        method = next(item for item in export["methods"] if item["method_id"] == method_id)
        assert method["status"] == "verified" and method["source_step"] == verified
        assert method["latest_observation"]["status"] == "denied"
        assert [(check["status"], check["source_step"]) for check in method["checks"]] == [("denied", denied), ("verified", verified)]
        assert method["requests"] == [{"method": "POST", "path_template": "/api/v1/search/{value}", "status": 200}]
        exported = json.dumps(export, ensure_ascii=False)
        for private in ("TEST-PRIVATE-SAMPLE", "synthetic-value", "synthetic-body", "token=raw"):
            assert private not in exported
        assert {item["status"] for item in export["methods"]} == {"observed", "verified"}
        assert [item["method_id"] for item in query_knowledge.load_methods(db, deployment, None)] == [method_id]

    history = store.get(run)
    assert history["exploration"]["step_count"] == 4
    assert [item["status"] for item in history["exploration"]["discoveries"]] == ["verified", "denied", "observed"]
    assert next(step["detail"] for step in history["steps"] if step["seq"] == verified) == "本次页面回执 TEST-PRIVATE-SAMPLE"


def test_corrected_expectation_reopens_with_prior_revision_and_scoped_source(tmp_path):
    """用户规则沿用当前部署和账号，修订可回查且不成为页面观察。"""
    path = tmp_path / "atlas.db"
    store = Store(path)
    with store._transaction() as db:
        run, deployment = browser_run(store, db, "https://learn-a.test/", "synthetic-one")
        for rule in ("空结果显示暂无数据", "空结果显示未找到申请"):
            now = _utc_now()
            seq = store._step(db, run, "read", rule, now)
            query_knowledge.record_expectation(db, deployment_id=deployment, account_id="synthetic-one", module="申请",
                operation="查询", expectation=rule, source_run=run, source_step=seq, recorded_at=now)
        with pytest.raises(SiteConfigError, match="不一致"):
            query_knowledge.record_expectation(db, deployment_id=deployment, account_id=None, module="申请", operation="查询",
                expectation=rule, source_run=run, source_step=seq, recorded_at=now)
        with pytest.raises(SiteConfigError, match="移除"):
            query_knowledge.record_expectation(db, deployment_id=deployment, account_id="synthetic-one", module="申请", operation="查询",
                expectation="密码：synthetic-secret", source_run=run, source_step=seq, recorded_at=now)
        redacted_step = store._step(db, run, "read", "已记录脱敏规则。", now)
        query_knowledge.record_expectation(db, deployment_id=deployment, account_id="synthetic-one", module="帮助",
            operation="返回提示", expectation="上限 80，提示 test@example.test 13800001111 https://learn-a.test/?ref=synthetic-ref",
            source_run=run, source_step=redacted_step, recorded_at=now)

    with Store(path)._transaction(mode="ro") as db:
        expectations = query_knowledge.load_expectations(db, deployment, "synthetic-one", "查申请")
        assert len(expectations) == 1 and expectations[0]["expectation"] == "空结果显示未找到申请"
        assert [entry["source_step"] for entry in expectations[0]["revisions"]] == [3, 2]
        assert query_knowledge.load_expectations(db, deployment, None) == []
        assert query_knowledge.load_methods(db, deployment, "synthetic-one") == []
        sanitized = query_knowledge.load_expectations(db, deployment, "synthetic-one", "帮助")[0]["expectation"]
        assert sanitized == "上限 80，提示 〔邮箱〕 〔电话〕 〔地址〕"


def test_v4_upgrade_keeps_method_and_original_run_with_steps(tmp_path, monkeypatch):
    """第 4 版历史方法迁移后可按业务目标复用，原运行、步骤和账号仍可查。"""
    path = tmp_path / "atlas.db"

    def create_legacy_version(db):
        """跳过知识增量，生成 T002 的第 4 版运行库。"""
        db.execute("PRAGMA user_version=4")

    with monkeypatch.context() as fixture:
        fixture.setattr(Store, "_add_query_knowledge", staticmethod(create_legacy_version))
        legacy = Store(path)
    with legacy._transaction(mode="rwc") as db:
        run, deployment = browser_run(legacy, db, "https://learn-a.test/", "synthetic-one")
        account_as_saved = tuple(db.execute("SELECT * FROM deployment_accounts").fetchone())
        legacy._finish(db, run, "read", "站点已返回申请。", None, None)
        db.execute("INSERT INTO query_methods VALUES(?,?,?,?,?,?)",
                   (run, deployment, "synthetic-one", "从申请菜单进入申请查询", "[]", _utc_now()))
        old_steps = [tuple(row) for row in db.execute("SELECT * FROM steps ORDER BY seq")]

    store = Store(path)
    assert store.get(run)["reason"] == "站点已返回申请。"
    with store._transaction(mode="ro") as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM steps ORDER BY seq")] == old_steps
        assert tuple(db.execute("SELECT * FROM deployment_accounts").fetchone()) == account_as_saved
        methods = query_knowledge.load_methods(db, deployment, "synthetic-one", "查申请")
        assert methods[0]["source_run"] == run and methods[0]["source_step"] == old_steps[-1][1]
        assert methods[0]["request_state"] == "not_observed"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("exited", ["browser", "host"])
def test_interrupted_exploration_reports_preserved_discoveries(tmp_path, monkeypatch, exited):
    """核实浏览器或宿主任一进程退出后，标记探索中断并回查已保存的发现。"""
    store = Store(tmp_path / "atlas.db")
    with store._transaction() as db:
        run, deployment = browser_run(store, db, "https://learn-a.test/")
        db.execute("UPDATE runs SET owner_stamp='browser' WHERE run_id=?", (run,))
        db.execute("""INSERT INTO exploration_runs(run_id,mode,step_limit,step_count,host_pid,host_stamp)
            VALUES(?,'explore',8,1,2,'host')""", (run,))
        discovery(store, db, run, deployment, "申请办理", "查申请")

    def owner_exited(pid, stamp):
        """用创建标记区分两个端点，只让指定一侧被判定退出。"""
        return stamp == exited

    monkeypatch.setattr(store_module, "_owner_exited", owner_exited)
    history = store.get(run)
    assert history["status"] == "error" and "探索进程已中断" in history["reason"]
    assert history["outcome"] == "interrupted"
    assert history["exploration"]["stop_reason"] == "interrupted"
    assert history["exploration"]["discoveries"][0]["operation"] == "查申请"
