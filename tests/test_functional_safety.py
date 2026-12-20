"""核实写入权限、停止、重启、图片隔离以及旧库升级。"""

import base64
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from examples.functional_site import ORIGINAL, functional_site
from test_functional_flow import approve, private, propose
from test_query_testing import running_test
from webtest_atlas import browser_tasks as tasks
from webtest_atlas.agent_transport import ControlDenied
from webtest_atlas.functional_access import original, private_state
from webtest_atlas.report_evidence import private_evidence
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.store import RUN_STORE_VERSION, Store


@pytest.mark.browser
@pytest.mark.parametrize("env", ["生产环境", "未指定", "测试环境2"])
def test_unverified_and_production_permissions(tmp_path, monkeypatch, env):
    """未核实环境不弹写入卡。生产环境伪造记住无效，明确仅本次仍可验证并恢复隔离合成数据。"""
    with functional_site() as site, running_test(tmp_path, monkeypatch, site, path="/reading") as (store, run, step):
        with store._transaction() as db:
            db.execute("UPDATE deployments SET environment=?", (env,))
        planned = propose(store, run, step, depth="quick", fields=["书架名称"])
        if env == "生产环境":
            card = private(store, run, "card")
            assert card["production"] and not card["remember"]
            with pytest.raises(SiteConfigError, match="不支持记住"):
                private(store, run, "submit", card_id=card["card_id"], decision="remember")
            assert not site.calls
            approve(store, run)
            assert step("observe")["test"]["counts"]["passed"] == 2
            assert len(site.calls) == 2 and site.state == ORIGINAL
        else:
            assert planned["permission"] == "readonly"
            assert step("check_test")["test"]["counts"]["blocked"] == 1 and not site.calls
        assert private(store, run, "receivers")["receivers"] == []


@pytest.mark.browser
def test_stop_waits_for_recovery_and_sealed_original(tmp_path, monkeypatch):
    """模拟提交在途时请求停止。只允许核实与恢复原字段，后续待办保持未执行。"""
    with functional_site("hold") as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        propose(store, run, step, checks=["edit"])
        approve(store, run)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(step, "check_test")
            try:
                assert site.entered.wait(12)
                with store._transaction(mode="ro") as db:
                    record, _ = private_state(db, run)
                    assert record["active_case"] == 1 and record["recovery"] == "pending"
                    assert ORIGINAL["title"].encode() not in record["baseline"]
                    assert original(record)["controls"]["品名"]["value"] == ORIGINAL["title"]
                reply = tasks.step_task(store, run, "stop_tests")
                assert reply["test"]["stop_requested"]
            finally:
                site.release.set()
            ended = future.result(timeout=20)
        assert ended["outcome"] == "test_stopped"
        assert ended["test"]["recovery"] == "restored" and ended["test"]["pending"] == 1
        assert len(site.calls) == 2 and site.state == ORIGINAL


@pytest.mark.browser
@pytest.mark.parametrize("chat", [True, False])
def test_stop_during_preflight_or_first_message(tmp_path, monkeypatch, chat):
    """停止发生在重进预检或对话第一轮时，不得启动下一次可写动作。已发送消息保留明确记录。"""
    with functional_site("hold-chat" if chat else "hold-read") as site, running_test(
            tmp_path, monkeypatch, site, path="/chat" if chat else "/product") as (store, run, step):
        propose(store, run, step, checks=["edit"], conversation=chat)
        approve(store, run)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(step, "check_test")
            try:
                assert site.entered.wait(12)
                with store._transaction(mode="ro") as db:
                    record, _ = private_state(db, run)
                    assert len(original(record)["active_marker"]) == 8
                assert tasks.step_task(store, run, "stop_tests")["test"]["stop_requested"]
            finally:
                site.release.set()
            report = future.result(timeout=20)["test"]
        assert report["cases"][0]["verdict"] == "blocked"
        assert report["recovery"] == ("residue" if chat else "unchanged")
        assert len(site.calls) == int(chat) and site.state == ORIGINAL


@pytest.mark.browser
def test_recovery_conflict_is_retained_and_no_later_write(tmp_path, monkeypatch):
    """冲突保留原值与异常步骤，其后依赖项禁止写入，历史回查不触发恢复。"""
    with functional_site("conflict") as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        propose(store, run, step, checks=["edit"])
        approve(store, run)
        report = step("check_test")["test"]
        assert report["active_case"] == 1 and report["recovery"] == "conflict"
        assert report["cases"][1]["verdict"] == "blocked"
        step("finish_tests")
        with store._transaction(mode="ro") as db:
            record, _ = private_state(db, run)
            assert original(record)["controls"]["单价"]["value"] == "8"
        assert Store(store.db_path).get(run)["test"]["active_case"] == 1
        assert len(site.calls) == 1 and site.state["price"] == "13"


@pytest.mark.browser
def test_restart_after_committed_write_before_result_saved(tmp_path, monkeypatch):
    """模拟服务端已落库、宿主未能登记结果就中断。新宿主只报告待核对项，不重试或覆盖。"""
    from webtest_atlas import functional_tests
    from webtest_atlas import store as storage

    def interrupt(*args, **kwargs):
        """中断发生在浏览器交还结果后、保存证据前。"""
        raise RuntimeError("synthetic interruption")

    with functional_site("restore") as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        propose(store, run, step, checks=["edit"], fields=["品名"])
        approve(store, run)
        monkeypatch.setattr(functional_tests, "_save", interrupt)
        with pytest.raises(RuntimeError, match="synthetic interruption"):
            step("check_test")
        assert len(site.calls) == 2 and site.state["title"] != ORIGINAL["title"]
        monkeypatch.setattr(storage, "_owner_exited", lambda pid, stamp: pid == os.getpid())
        recovered = Store(store.db_path).get(run)
        assert recovered["outcome"] == "interrupted" and recovered["test"]["recovery"] == "pending"
        assert recovered["test"]["active_case"] == 1 and "禁止重发" in recovered["reason"]
        with store._transaction(mode="ro") as db:
            record, _ = private_state(db, run)
            before = original(record)
            assert before["controls"]["品名"]["value"] == ORIGINAL["title"]
            assert before["active_marker"] in site.state["title"]
        assert before["active_marker"] not in json.dumps(recovered)
        assert Store(store.db_path).get(run) == recovered and len(site.calls) == 2


@pytest.mark.browser
def test_original_object_changes_after_card(tmp_path, monkeypatch):
    """授权卡出现后原站有人修改对象，预读发现新版本时停止，禁止把新值改回旧值。"""
    with functional_site() as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        propose(store, run, step, checks=["edit"])
        site.version += 1
        site.state["title"] = "另一位用户修改"
        approve(store, run)
        assert step("check_test")["test"]["counts"]["blocked"] == 2
        assert not site.calls and site.state["title"] == "另一位用户修改"


@pytest.mark.browser
def test_conflict_never_reuses_remembered_access(tmp_path, monkeypatch):
    """已记住的对象出现竞争后，新一轮必须提示异常并再次确认，不能悄悄接着改。"""
    with functional_site("conflict") as site:
        with running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
            propose(store, run, step, checks=["edit"], fields=["单价"])
            approve(store, run, "remember")
            assert step("check_test")["test"]["recovery"] == "conflict"
            step("finish_tests")
        with running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
            assert propose(store, run, step, checks=["edit"], fields=["单价"])["needs_test_confirmation"]
            card = private(store, run, "card")
            assert card["prior"] and not card["remember"]
            assert len(site.calls) == 1


@pytest.mark.browser
def test_no_interaction_before_approval_or_in_exploration(tmp_path, monkeypatch):
    """可自动保存的表单即使未登记计划也不能使用普通下拉或按钮操作。"""
    with functional_site() as site, running_test(tmp_path, monkeypatch, site, path="/settings") as (store, run, step):
        with pytest.raises(ControlDenied, match="授权"):
            step("select", "区域", "北")
        with pytest.raises(ControlDenied):
            step("click", "通知开关")
        assert not site.calls and not step("plan_function", functional={"module": "通知"})["test"]["counts"]["passed"]
        assert step("check_test")["test"]["permission"] == "readonly"
        assert not site.calls


@pytest.mark.browser
def test_report_images_are_limited_to_bound_session_and_case(tmp_path, monkeypatch):
    """原运行号不能代替消息归属或证据序号，换会话和换用例均无图。丢图时保留文字。"""
    with functional_site("fake") as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        propose(store, run, step, fields=["单价"], depth="quick")
        approve(store, run)
        step("check_test")
        text = step("finish_tests")["test"]
        expected = Path(text["cases"][1]["screenshot"])
        args = dict(turn=12, session="local", number=2, index=0, action="report_image")
        assert private_evidence(store, args, run)["status"] == "unavailable"
        assert private_evidence(store, {**args, "action": "bind_report"}, run)["status"] == "bound"
        assert base64.b64decode(private_evidence(store, args, run)["png"]) == expected.read_bytes()
        for update in [{"turn": 13}, {"session": "other"}, {"number": 1}, {"index": -1}, {"number": True}]:
            assert private_evidence(store, {**args, **update}, run)["status"] == "unavailable"
        view = private_evidence(store, {**args, "action": "report"}, run)
        assert "SKU-27" in str(view) and "png" not in str(view) and str(tmp_path) not in str(view)
        expected.rename(expected.with_suffix(".missing"))
        assert private_evidence(store, args, run)["status"] == "unavailable"
        assert private_evidence(store, {**args, "action": "report"}, run) == view


def test_v6_upgrade_preserves_completed_checks(tmp_path, monkeypatch):
    """模拟现有第六版结果库，以值、步骤、索引、外键和版本核对追加式升级。"""
    path = tmp_path / "previous.sqlite3"
    with monkeypatch.context() as old:
        old.setattr(Store, "_add_function_tests", staticmethod(lambda db: db.execute("PRAGMA user_version=6")))
        prior = Store(path)
    with prior._transaction(mode="rwc") as db:
        dep = prior._resolve_entry(db, "https://example.test/", "测试环境")["deployment_id"]
        run, _ = prior._begin(db, "read", None, "已有测试")
        db.execute("INSERT INTO browser_tasks(run_id,deployment_id,phase,new_account) VALUES(?,?,'done',0)", (run, dep))
        plan = {"module": "原模块", "operation": "只读", "scenarios": [
            {"name": "原检查", "field": "原值", "kind": "form", "conditions": {}}]}
        db.execute("INSERT INTO exploration_runs(run_id,mode,test_plan) VALUES(?,'task',?)", (run, json.dumps(plan)))
        seq = prior._step(db, run, "read", "已有步骤", "2026-01-10")
        db.execute("INSERT INTO query_results(run_id,step,scenario,verdict,evidence) VALUES(?,?,1,'passed',?)",
                   (run, seq, json.dumps({"expected": "原预期", "actual": "原结果"})))
        prior._finish(db, run, "read", "已完成", None, None)
        tables = ("runs", "steps", "query_results", "exploration_runs")
        expected = {name: [tuple(r) for r in db.execute("SELECT * FROM " + name)] for name in tables}
    store = Store(path)
    assert "原结果" in store.get(run)["test"]["report_text"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == RUN_STORE_VERSION
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {name: db.execute("SELECT * FROM " + name).fetchall() for name in tables} == expected
