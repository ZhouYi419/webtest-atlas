"""沿浏览器任务、本机卡、证据和历史回查的完整入口验证通用功能测试。"""

import json
from pathlib import Path

import pytest

from examples.functional_site import ORIGINAL, functional_site
from test_query_testing import running_test
from webtest_atlas import __main__ as api
from webtest_atlas import browser_tasks
from webtest_atlas.site_config import SiteConfigError, _unseal
from webtest_atlas.task_accounts import private_task


def private(store, run, action, session="local", **fields):
    """只在本地测试入口模拟已绑定会话的私有交互，MCP 工具没有此权限。"""
    return private_task(store, {"session": session, "action": action, **fields}, run)


def propose(store, run, step, module="商品", session="local", **spec):
    """用户只需提供业务目的，操作计划由实际表单派生。"""
    assert private(store, run, "bind_browser", session)["status"] == "bound"
    return step("plan_function", functional={"module": module, **spec})


def approve(store, run, decision="once", session="local"):
    """仅向当前私有卡提交唯一标识和决策。"""
    card = private(store, run, "card", session)
    assert card and card["purpose"] == "test_changes", card
    receipt = private(store, run, "submit", session, card_id=card["card_id"], decision=decision)
    assert receipt.get("resume_browser"), receipt
    return card


@pytest.mark.browser
def test_card_to_case_history(monkeypatch, tmp_path):
    """未授权服务端零写入，授权后假成功保留真实截图。回查沿用原运行，不访问站点。"""
    with functional_site("fake") as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        result = propose(store, run, step, fields=["单价"], depth="quick")
        assert result["needs_test_confirmation"] and not site.calls
        assert step("check_test")["needs_test_confirmation"]
        with pytest.raises(SiteConfigError, match="不属于"):
            private(store, run, "card", "outsider")
        assert private(store, run, "submit", decision="once", card_id="forged")["status"] == "stale_card"
        card = approve(store, run)
        assert card["fields"] == ["单价"] and card["remember"] and "SKU-27" in card["target"]
        assert not site.calls
        checked = step("observe")
        assert checked["test"]["counts"]["failed"] == 1, checked
        assert len(site.calls) == 1
        step("check_test")
        assert len(site.calls) == 1
        report = step("finish_tests")["test"]
        visits = len(site.reads)
        assert api.get_run(run)["test"] == report
        assert len(site.reads) == visits
        failed = report["cases"][1]
        assert len(failed["images"]) == 2 and Path(failed["screenshot"]).is_file()
        assert "REQ-1" in report["report_text"] and "SKU-27" in report["report_text"]
        assert "截图" in report["report_text"] and "重新进入" in report["report_text"]
        with store._transaction(mode="ro") as db:
            assert db.execute("SELECT baseline FROM functional_runs WHERE run_id=?", (run,)).fetchone()[0] is None


@pytest.mark.browser
def test_full_form_with_real_restore_and_unknown_data(monkeypatch, tmp_path):
    """个人中心只传目标即可自动覆盖修改、头像、校验和取消。对话与数据库公开结果无原值。"""
    with functional_site() as site, running_test(tmp_path, monkeypatch, site, path="/profile") as (store, run, step):
        proposal = propose(store, run, step, "个人中心")
        assert not site.calls
        assert {"昵称", "类别", "生日", "头像"} == set(approve(store, run)["fields"])
        result = step("check_test")["test"]
        while result["pending"]:
            result = step("check_test")["test"]
        issues = [(c["name"], c["verdict"], c.get("actual")) for c in result["cases"] if c["verdict"] != "passed"]
        assert not issues
        linkage = next(c for c in result["cases"] if c["check"] == "linkage")
        assert "头像" not in linkage["actual"] and "切回原选项" in linkage["path"]
        assert not linkage["actions"][0]["sent"]
        assert any(c["check"] == "cancel" and c["field"] == "头像" for c in result["cases"])
        assert {c["check"] for c in result["cases"]} >= {"display", "edit", "upload", "required", "cancel", "linkage"}
        assert len(site.calls) >= 8 and site.state == ORIGINAL
        report = step("finish_tests")
        overview = report["test"]["overview"]
        assert overview["display_count"] == 5 and overview["exercise_count"] == 15
        assert len(overview["validation"]) == 1 and "422" in overview["validation"][0]
        assert not overview["notes"]
        for forbidden in ("合成小松鼠", "2024-02-29", ORIGINAL["badge"]):
            assert forbidden not in json.dumps([proposal, report], ensure_ascii=False)


@pytest.mark.browser
def test_decline_honored_and_ordinary_action_blocked(monkeypatch, tmp_path):
    """仅只读不输入或提交，不允许再从普通动作或伪造工具结果绕过。"""
    with functional_site() as site, running_test(tmp_path, monkeypatch, site, path="/settings") as (store, run, step):
        propose(store, run, step, "通知设置", depth="quick")
        approve(store, run, "readonly")
        with pytest.raises(SiteConfigError):
            step("fill", value="1")
        report = step("check_test")["test"]
        assert report["counts"]["blocked"] == report["counts"]["passed"] == 2
        assert not site.calls
        report = step("finish_tests")["test"]
        assert report["permission"] == "readonly" and "仅只读" in report["report_text"]


@pytest.mark.browser
def test_grants_and_revoke(monkeypatch, tmp_path):
    """同部署测试环境指定范围可复用，新增字段另行确认，撤销后原运行也不能继续写。"""
    with functional_site() as site:
        with running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
            propose(store, run, step, fields=["品名"], depth="quick")
            approve(store, run, "remember")
            assert step("check_test")["test"]["counts"]["passed"] == 2
            step("finish_tests")
            grant = private(store, run, "receivers")["receivers"][0]
            assert grant["purpose"] == "test_changes"
            assert not private(store, run, "receivers", "outsider")["receivers"]
        with running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
            assert propose(store, run, step, depth="quick")["needs_test_confirmation"]
        with running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
            assert propose(store, run, step, fields=["品名"], depth="quick")["permission"] == "remembered"
            assert not private(store, run, "revoke_receiver", rule_id=grant["id"])["receivers"]
            assert step("check_test")["test"]["counts"]["blocked"] == 1
            assert len(site.calls) == 2


@pytest.mark.browser
def test_pending_scope_can_change_only_before_valid_confirmation(monkeypatch, tmp_path):
    """确认时限缩范围会直接更新本机卡，旧回执不能执行原计划。已通过的项目不会重新跑。"""
    with functional_site() as site, running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
        propose(store, run, step, checks=["edit"])
        first = private(store, run, "card")
        assert first["fields"] == ["单价", "品名"]
        with pytest.raises(SiteConfigError):
            step("plan_function", functional={"module": "其他模块", "fields": ["品名"]})
        assert private(store, run, "card")["card_id"] == first["card_id"]
        response = step("plan_function", functional={"module": "商品", "checks": ["edit"], "fields": ["品名"]})
        assert response["needs_test_confirmation"]
        updated = private(store, run, "card")
        assert updated["fields"] == ["品名"] and updated["card_id"] != first["card_id"]
        response = private(store, run, "submit", card_id=first["card_id"], decision="once")
        assert response["status"] == "stale_card" and not site.calls
        approve(store, run)
        first_result = step("check_test")["test"]["cases"][0]
        assert first_result["field"] == "品名" and first_result["verdict"] == "passed" and len(site.calls) == 2
        plan = step("plan_function", functional={"module": "商品", "checks": ["edit"]})
        assert plan["needs_test_confirmation"] and private(store, run, "card")["fields"] == ["单价"]
        approve(store, run)
        done = step("check_test")["test"]["cases"]
        assert done[0] == first_result and done[1]["field"] == "单价" and len(site.calls) == 4
        assert site.state == ORIGINAL
