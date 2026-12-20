"""核实用户要求优先级、临时作用域和动态复用的操作方法。"""

import json

import pytest

from examples.functional_site import ORIGINAL, functional_site
from test_functional_flow import approve, propose
from test_query_testing import running_test
from webtest_atlas import __main__ as api
from webtest_atlas import query_knowledge as knowledge
from webtest_atlas.query_testing import QueryRule


def limit(run, amount, temporary=False):
    """使用真实知识入口写入一个明确的用户字段限制。"""
    return api.atlas_project_knowledge(run, "remember_expectation", module="书架", operation="功能测试",
        expectation=f"书架名称要求最多 {amount} 个字符", temporary=temporary,
        rule=QueryRule(kind="max_length", field="书架名称", expected=str(amount)))


@pytest.mark.browser
def test_temporary_overrides_confirmed_then_does_not_follow(tmp_path, monkeypatch):
    """临时规则覆盖历史，回到下一轮仍用已确认限制。页面未限制时必须真正写入、发现问题并恢复。"""
    with functional_site() as site:
        for i, target in enumerate([7, 4, 7]):
            with running_test(tmp_path, monkeypatch, site, path="/reading") as (store, run, step):
                if i == 0:
                    assert limit(run, 7)["status"] == "saved"
                if i == 1:
                    assert limit(run, 4, temporary=True)["status"] == "temporary"
                propose(store, run, step, "书架", checks=["validation"])
                approve(store, run)
                report = step("check_test")["test"]
                case = next(c for c in report["cases"] if c["check"] == "too_long")
                assert case["verdict"] == "failed" and case["recovery"] == "restored", case
                assert "最多字符 " + str(target) in case["basis"]
                assert ("本次确认", "本次指定", "已确认规则")[i] in case["basis"]
                assert site.calls[-2][2]["shelf"] == "A" * (target + 1)
                assert site.state == ORIGINAL and case["images"]
                step("finish_tests")


@pytest.mark.browser
def test_learn_only_verified_and_restored_path(tmp_path, monkeypatch):
    """假成功、恢复失败不留作方法。已验证方法跨运行按部署复用且不包含临时值、对象或历史结果。"""
    with functional_site("fake") as site:
        for fault in ["fake", "restore", ""]:
            site.fault = fault
            site.calls.clear()
            site.state = ORIGINAL.copy()
            with running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
                propose(store, run, step, checks=["edit"], fields=["品名"])
                approve(store, run)
                step("check_test")
                step("finish_tests")
                with store._transaction(mode="ro") as db:
                    deployment = db.execute("SELECT deployment_id FROM browser_tasks WHERE run_id=?", (run,)).fetchone()[0]
                    methods = knowledge.load_methods(db, deployment, None)
                assert len(methods) == int(not fault), methods
        method = methods[0]
        assert "恢复" in method["method"] and method["parameters"] == ["品名"]
        assert method["requests"] == [{"method": "POST", "path_template": "/api/changes", "status": 200}]
        text = json.dumps(method, ensure_ascii=False)
        assert all(v not in text for v in ("SKU-27", ORIGINAL["title"], site.calls[0][2]["title"]))
        with running_test(tmp_path, monkeypatch, site, path="/product") as (store, run, step):
            assert step("use_method", method_id=method["method_id"])["selected_method"]["method_id"] == method["method_id"]
            assert propose(store, run, step, checks=["edit"], fields=["品名"])["needs_test_confirmation"]
            assert len(site.calls) == 2
