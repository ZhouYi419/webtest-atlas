"""用真实浏览器和合成数据复核按场景判定、历史回查及规则范围。"""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event
from time import monotonic

import pytest

from test_agent_browser import ref
from test_demo_site import demo_site
from test_details import card, request_identity, submit_login
from test_landing import website
from test_mcp import atlas_session, call
from webtest_atlas import __main__ as api
from webtest_atlas import browser_tasks as tasks
from webtest_atlas.query_testing import QueryRule, TestPlan as Plan
from webtest_atlas.site_config import SiteConfigError, _unseal
from webtest_atlas.store import RUN_STORE_VERSION, Store


def plan(*items):
    """从实际工具契约建立当前模块的独立检查清单。"""
    return Plan(module="申请管理", operation="申请查询", scenarios=list(items)).model_dump()


def case(kind, number=None, **fields):
    """组装用例，编号为筛选值而非预期结果。"""
    if number:
        fields["申请编号"] = number
    return {"name": kind, "kind": kind, "conditions": fields}


@contextmanager
def running_test(tmp_path, monkeypatch, site, *, path="/applications", **options):
    """所有场景沿用同一浏览器和临时库，失败时也回收专属进程。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setenv("WEBTEST_ATLAS_DB", str(tmp_path / "atlas.sqlite3"))
    store = api.open_store()
    origin = site if isinstance(site, str) else f"http://127.0.0.1:{site.server_port}"
    state = tasks.start_task(store, origin + path, mode="test",
                             environment="测试", goal="申请查询", **options)
    run = state["run_id"]

    def step(action, label=None, value=None, **kwargs):
        """从上一份快照选择本次操作，禁止绕开浏览器直接回填实际结果。"""
        nonlocal state
        control = ref(state["observation"], label) if label else None
        state = tasks.step_task(store, run, action, ref=control, value=value, **kwargs)
        return state

    try:
        assert state["status"] == "running", state
        yield store, run, step
    finally:
        if not store.get(run)["finished_at"]:
            tasks.step_task(store, run, "stop_tests")


def remember(run, quote, kind, **params):
    """通过真实知识入口注册规则，给新对话和原步骤补判复用。"""
    return api.atlas_project_knowledge(run, "remember_expectation", module="申请管理", operation="申请查询",
                                       expectation=quote, rule=QueryRule(kind=kind, **params))


@pytest.mark.browser
@pytest.mark.parametrize("fault", [False, True])
def test_hit_empty_failure_followed_by_other_case_and_history(tmp_path, monkeypatch, fault):
    """切换同一个站的错误开关，两项独立比较。失败时保留截图，旧编号仍能回看实际错误行。"""
    with demo_site() as site, running_test(tmp_path, monkeypatch, site) as (store, run, step):
        site.query_fault = fault
        registered = remember(run, "申请编号 NO-404 应当查不到记录", "empty", when={"申请编号": "NO-404"})
        assert registered["status"] == "saved"
        step("plan_tests", plan=plan(case("match", "DEMO-001"), case("empty", "NO-404")))
        with pytest.raises(SiteConfigError, match="实际执行"):
            step("check_test", scenario=1)
        with pytest.raises(SiteConfigError, match="逐项"):
            tasks.finish_task(store, run, "found", "DEMO-001")
        with pytest.raises(SiteConfigError, match="逐项"):
            step("finish_tests")
        step("observe")
        step("fill", "申请编号", "DEMO-001")
        step("click", "查询")
        first = step("check_test", scenario=1)
        assert first["test"]["pending"] == 1
        assert step("check_test", scenario=1)["test"] == first["test"]
        step("fill", "申请编号", "NO-404")
        step("click", "查询")
        step("check_test", scenario=2)
        ended = step("finish_tests")
        assert ended["status"] == "read" and ended["outcome"] == "tested"
        results = ended["test"]["cases"]
        assert [r["verdict"] for r in results] == ["failed" if fault else "passed"] * 2, results
        assert results[1]["rules"][0]["revision"] == registered["revision"]
        if fault:
            assert results[0]["actual"]["申请编号"] == "DEMO-002"
            assert all(Path(r["screenshot"]).read_bytes().startswith(b"\x89PNG") for r in results)
        else:
            assert not any("screenshot" in r for r in results)
    assert Store(store.db_path).get(run) == ended


@pytest.mark.browser
def test_method_and_rule_stay_with_original_deployment_and_confirmed_identity(tmp_path, monkeypatch):
    """走真实身份卡和登录页面，核对换账号、换部署、未核实身份和缺权时都不能借用个案知识。"""
    with demo_site() as site, demo_site() as other:
        site.accounts["second-fixture"] = "second-fixture-only"
        target = {**case("field", "DEMO-001"), "field": "状态"}
        for index, (user, password) in enumerate(site.accounts.items()):
            with running_test(tmp_path, monkeypatch, site, path="/app", login=True,
                              new_account=bool(index)) as (store, run, step):
                assert card(store, run, "bind_browser")["status"] == "bound"
                assert remember(run, "DEMO-001 应查到", "found", when={"申请编号":"DEMO-001"})["status"] == "blocked"
                assert request_identity(store, run, step("observe"))["needs_account_input"]
                accepted = submit_login(store, run, username=user, password=password)
                assert "申请列表" in accepted["observation"]["snapshot"]
                assert remember(run, "DEMO-001 应查到", "found", when={"申请编号":"DEMO-001"})["status"] == "blocked"
                confirmed = step("confirm_login", value="申请列表")
                assert not confirmed.get("expectations") and not confirmed["knowledge"]
                step("click", "申请管理")
                if index == 0:
                    saved = remember(run, "DEMO-001 的状态应为待处理", "equals", field="状态",
                                     expected="待处理", when={"申请编号":"DEMO-001"})
                    assert saved["status"] == "saved"
                registered = step("plan_tests", plan=plan(target))
                assert len(registered["applicable_rules"]) == (0 if index else 1)
                step("fill", "申请编号", "DEMO-001")
                step("click", "查询")
                step("check_test", scenario=1)
                end = step("finish_tests")
                assert end["authenticated"]
                assert end["test"]["cases"][0]["verdict"] == ("undetermined" if index else "passed")
                export = api.atlas_project_knowledge(run)
                assert export["expectation_total"] == (0 if index else 1)
                if not index:
                    method = export["methods"][0]
                    assert "DEMO-001" not in json.dumps(method)
                assert user not in json.dumps([end, export]) and password not in json.dumps([end, export])
        with running_test(tmp_path, monkeypatch, other, path="/app") as (_, run, step):
            assert not step("plan_tests", plan=plan(case("access")))["applicable_rules"]
            with pytest.raises(SiteConfigError, match="当前部署"):
                step("use_method", method_id=method["method_id"])
            step("check_test", scenario=1, issue="blocked", value="站点要求登录")
            assert step("finish_tests")["test"]["counts"]["blocked"] == 1


@pytest.mark.browser
def test_public_absence_does_not_determine_authenticated_result(tmp_path, monkeypatch):
    """公开条件下不可见的记录，登录后需按已确认身份重新判断，不能直接沿用匿名结论。"""
    with demo_site() as site:
        with running_test(tmp_path, monkeypatch, site, path="/app") as (_, run, step):
            saved = remember(run, "匿名访问时 DEMO-001 应该查不到", "empty", when={"申请编号": "DEMO-001"})
            assert saved["status"] == "saved"
            step("stop_tests")
        with running_test(tmp_path, monkeypatch, site, path="/app", login=True) as (store, run, step):
            card(store, run, "bind_browser")
            request_identity(store, run, step("observe"))
            submit_login(store, run, username=site.account, password=site.password)
            step("confirm_login", value="申请列表")
            step("click", "申请管理")
            original = step("plan_tests", plan=plan(case("match", "DEMO-001")))
            assert not original["applicable_rules"]
            step("fill", "申请编号", "DEMO-001")
            step("click", "查询")
            step("check_test", scenario=1)
            item = step("finish_tests")["test"]["cases"][0]
            assert item["verdict"] == "passed" and not item["rules"]


@pytest.mark.browser
def test_forbidden_on_live_query_preserves_identity_and_remaining_work(tmp_path, monkeypatch):
    """验证登录后突然收到真实 403。测试应报告阻塞，保持原身份，不把页面当作空列表。"""
    with demo_site() as site, running_test(tmp_path, monkeypatch, site, path="/app", login=True) as (store, run, step):
        card(store, run, "bind_browser")
        request_identity(store, run, step("observe"))
        submit_login(store, run, username=site.account, password=site.password)
        step("confirm_login", value="申请列表")
        step("click", "申请管理")
        step("plan_tests", plan=plan(case("match", "DEMO-001"), case("reset")))
        step("fill", "申请编号", "DEMO-001")
        site.mode = "forbidden"
        response = step("click", "查询")
        assert response["observation"]["render"]["http_status"] == 403
        item = step("check_test", scenario=1)["test"]["cases"][0]
        assert item["verdict"] == "blocked" and item["actual"] == "HTTP 403"
        assert "screenshot" not in item and item["image_note"]
        ended = step("stop_tests")
        assert ended["authenticated"] and ended["test"]["pending"] == 1
        assert len(site.sessions) == 1


@pytest.mark.browser
def test_conditions_detail_reset_and_unsupported_expectation(tmp_path, monkeypatch):
    """组合条件、重置、翻页、详情和猜测的空值各按独立动作核对。"""
    with demo_site() as site, running_test(tmp_path, monkeypatch, site) as (_, run, step):
        step("plan_tests", plan=plan(case("filter", "DEMO-001", 状态="待处理"), case("reset"),
                                      case("pagination"), case("detail", "DEMO-003"), case("empty", "NA-0")))
        step("fill", "申请编号", "DEMO-001")
        step("select", "状态", "待处理")
        step("click", "查询")
        step("check_test", scenario=1)
        step("click", "重置")
        step("check_test", scenario=2)
        step("click", "下一页")
        step("check_test", scenario=3)
        step("click", "DEMO-003")
        step("check_test", scenario=4)
        step("click", "返回申请管理")
        step("fill", "申请编号", "NA-0")
        step("click", "查询")
        step("check_test", scenario=5)
        results = step("finish_tests")["test"]["cases"]
        assert [c["verdict"] for c in results] == ["passed"] * 4 + ["undetermined"], results
        assert results[-1]["actual"] == "暂无匹配的申请"


@pytest.mark.browser
def test_append_only_rule_reassessment_and_temporary_override(tmp_path, monkeypatch):
    """同操作多个案和空提示并存，更正与本次覆盖不改变已结束运行的原判。"""
    query = {**case("field", "DEMO-001"), "field": "状态"}
    with demo_site() as site:
        with running_test(tmp_path, monkeypatch, site) as (store, run, step):
            step("plan_tests", plan=plan(query))
            step("fill", "申请编号", "DEMO-001")
            step("click", "查询")
            step("check_test", scenario=1)
            first = step("finish_tests")["test"]["cases"][0]
            assert first["verdict"] == "undetermined"
        quote = "DEMO-001 的状态应为已通过"
        target = {"module": "申请管理", "operation": "申请查询"}
        rule = QueryRule(kind="equals", when={"申请编号": "DEMO-001"}, field="状态", expected="已通过")
        saved = api.atlas_project_knowledge(run, "remember_expectation", **target, expectation=quote,
                                            rule=rule, recheck_step=first["step"])
        assert saved["assessment"]["verdict"] == "failed"
        assert "原步骤未保存截图" in saved["assessment"]["image_note"]
        assert remember(run, "查空应显示暂无匹配的申请", "empty_text", expected="暂无匹配的申请")["status"] == "saved"
        other = remember(run, "DEMO-002 的状态应为已通过", "equals", field="状态", expected="已通过",
                         when={"申请编号": "DEMO-002"})
        assert other["status"] == "saved"
        quote = "更正，DEMO-001 的状态应为待处理"
        revised = QueryRule(kind="equals", when={"申请编号": "DEMO-001"}, field="状态", expected="待处理")
        update = {"run_id": run, "action": "remember_expectation", **target, "expectation": quote, "rule": revised}
        assert "冲突" in api.atlas_project_knowledge(**update)["reason"]
        assert "版本" in api.atlas_project_knowledge(**update, replace_revision=other["revision"])["reason"]
        with running_test(tmp_path, monkeypatch, site) as (_, run2, step):
            plan_result = step("plan_tests", plan=plan(query))
            assert len(plan_result["applicable_rules"]) == 3
            step("fill", "申请编号", "DEMO-001")
            step("click", "查询")
            step("check_test", scenario=1)
            failed = step("finish_tests")["test"]["cases"][0]
            assert failed["verdict"] == "failed" and failed["rules"][0]["revision"] == saved["revision"]
        corrected = api.atlas_project_knowledge(**update, replace_revision=saved["revision"], recheck_step=first["step"])
        assert corrected["status"] == "saved"
        assert corrected["assessment"]["verdict"] == "passed"
        with running_test(tmp_path, monkeypatch, site) as (_, run3, step):
            step("plan_tests", plan=plan(query))
            override = api.atlas_project_knowledge(run3, "remember_expectation", **target, temporary=True, rule=rule,
                                                   expectation="仅本次 DEMO-001 的状态应为已通过")
            assert override["status"] == "temporary"
            step("fill", "申请编号", "DEMO-001")
            step("click", "查询")
            step("check_test", scenario=1)
            temp = step("finish_tests")["test"]["cases"][0]
            assert temp["verdict"] == "failed" and temp["rules"][0]["scope"] == "temporary"
        with running_test(tmp_path, monkeypatch, site) as (_, run4, step):
            step("plan_tests", plan=plan(query))
            step("fill", "申请编号", "DEMO-001")
            step("click", "查询")
            step("check_test", scenario=1)
            latest = step("finish_tests")["test"]["cases"][0]
            assert latest["verdict"] == "passed" and latest["rules"][0]["revision"] == corrected["revision"]
        assert api.atlas_project_knowledge(run4)["expectation_total"] == 3
    history = store.get(run)["test"]
    assert history["cases"] == [first]
    assert [item["verdict"] for item in history["reassessments"]] == ["failed", "passed"]
    assert store.get(run2)["test"]["cases"][0] == failed


@pytest.mark.browser
def test_stop_keep_partial_and_bound_plan(tmp_path, monkeypatch):
    """一次失败不影响下一项，已执行场景不能从计划删除，停止时保留未完成项。"""
    with demo_site() as site, running_test(tmp_path, monkeypatch, site) as (store, run, step):
        first, second = case("match", "DEMO-001"), case("empty", "XYZ")
        step("plan_tests", plan=plan(first, second))
        step("check_test", scenario=1, issue="blocked", value="无权限查看详情")
        with pytest.raises(SiteConfigError, match="已执行"):
            step("plan_tests", plan=plan(second))
        step("plan_tests", plan=plan(first, second, case("reset")))
        step("check_test", scenario=2, issue="error", value="页面请求异常")
        ended = step("stop_tests")
        assert ended["outcome"] == "test_stopped"
        assert [c["verdict"] for c in ended["test"]["cases"]] == ["blocked", "error", "pending"]
        assert store.get(run)["test"] == ended["test"]
        assert tasks.step_task(store, run, "click", ref="s1:e1")["finished_at"] == ended["finished_at"]


@pytest.mark.browser
def test_stopping_in_flight_waits_for_only_current_action(tmp_path, monkeypatch):
    """服务端收到查询时停止，当前动作收尾但不重发，不擅自判定刚到达的结果。"""
    started, release = Event(), Event()

    def slow_query():
        """由停止请求的回执释放服务端响应，避免用时间猜在途状态。"""
        started.set()
        assert release.wait(timeout=10)
        return 200, {}, "<table><tr><th>申请编号</th></tr><tr><td>Q-10</td></tr></table>"

    html = '<form action=/lookup><input name=q aria-label=申请编号><button>查询</button></form>'
    with website({"/": (200, {}, html), "/lookup?q=Q-10": slow_query}) as (origin, visits):
        with running_test(tmp_path, monkeypatch, origin, path="/") as (store, run, step):
            step("plan_tests", plan=plan(case("match", "Q-10"), case("reset")))
            step("fill", "申请编号", "Q-10")
            with ThreadPoolExecutor(max_workers=1) as pool:
                click = pool.submit(step, "click", "查询")
                try:
                    assert started.wait(timeout=8)
                    stopping = tasks.step_task(store, run, "stop_tests")
                    assert stopping["test"]["stop_requested"]
                finally:
                    release.set()
                stopped = click.result(timeout=12)
            assert stopped["outcome"] == "test_stopped" and stopped["test"]["pending"] == 2
            assert tasks.step_task(store, run, "observe") == stopped
            assert visits.count(("GET", "/lookup?q=Q-10")) == 1


@pytest.mark.browser
def test_browser_exit_preserves_original_results_and_unfinished_plan(tmp_path, monkeypatch):
    """关闭本次独立浏览器工作进程，重新打开数据库核实已通过和未执行两项仍可定位。"""
    with demo_site() as site, running_test(tmp_path, monkeypatch, site) as (store, run, step):
        step("plan_tests", plan=plan(case("match", "DEMO-001"), case("reset")))
        step("fill", "申请编号", "DEMO-001")
        step("click", "查询")
        first = step("check_test", scenario=1)["test"]["cases"][0]
        with store._transaction(mode="ro") as db:
            handle = _unseal(db.execute("SELECT handle FROM browser_tasks WHERE run_id=?", (run,)).fetchone()[0],
                             run + "/browser")
        tasks.browser.close_browser(handle)
        limit = monotonic() + 8
        while not (history := api.get_run(run)).get("finished_at") and monotonic() < limit:
            Event().wait(0.05)
        assert history["outcome"] == "interrupted" and history["test"]["stop_reason"] == "interrupted"
        assert history["test"]["cases"][0] == first and first["verdict"] == "passed"
        assert history["test"]["cases"][1]["verdict"] == "pending"
        assert Store(store.db_path).get(run) == history


@pytest.mark.browser
def test_exact_contains_and_required_use_each_rows_own_evidence(tmp_path, monkeypatch):
    """同一列不同条件按各自规则核对，禁止用第一条的值补齐第二条必填项。"""
    form = '<form><input aria-label=申请编号 name=q><button>查询</button></form>'

    def response(value, *, missing=False):
        """独立构造当前查询的筛选值和两条可见记录，第二条可缺少必要字段。"""
        body = form.replace("name=q", f'name=q value="{value}"')
        return 200, {}, body + """<table><tr><th>申请编号</th><th>状态</th></tr>
            <tr><td>REQ-01</td><td>待处理</td></tr><tr><td>REQ-02</td><td>""" + (
            "" if missing else "已通过") + "</td></tr></table>"

    routes = {"/": response(""), "/?q=REQ": response("REQ"), "/?q=REQ-": response("REQ-"),
              "/?q=REQ-0": response("REQ-0", missing=True)}
    with website(routes) as (origin, _), running_test(tmp_path, monkeypatch, origin, path="/") as (_, run, step):
        assert remember(run, "申请编号必须包含匹配", "contains", field="申请编号")["status"] == "saved"
        assert remember(run, "申请编号 REQ- 必须精确匹配", "exact", field="申请编号",
                        when={"申请编号":"REQ-"})["status"] == "saved"
        assert remember(run, "状态必须非空", "required", field="状态")["status"] == "saved"
        values = ["REQ", "REQ-", "REQ-0"]
        step("plan_tests", plan=plan(*[{**case("filter", v), "name": v} for v in values]))
        for n, value in enumerate(values, 1):
            step("fill", "申请编号", value)
            step("click", "查询")
            if n == 2:
                step("check_test", scenario=n, issue="undetermined", value="疑似模糊匹配")
            else:
                step("check_test", scenario=n)
        cases = step("finish_tests")["test"]["cases"]
        assert [c["verdict"] for c in cases] == ["passed", "failed", "failed"]
        assert cases[1]["actual"]["申请编号"] == "REQ-01"
        assert cases[2]["row_number"] == 2 and cases[2]["row"] == {"申请编号":"REQ-02", "状态":""}


@pytest.mark.browser
def test_test_budget_preserves_unfinished_case(tmp_path, monkeypatch):
    """已到上限的操作不能再发起查询，已记录的计划可按原编号回查。"""
    with demo_site() as site, running_test(tmp_path, monkeypatch, site, max_steps=1) as (_, _, step):
        step("plan_tests", plan=plan(case("match", "DEMO-001")))
        step("fill", "申请编号", "DEMO-001")
        stop = step("click", "查询")
        assert stop["outcome"] == "test_budget"
        assert stop["test"]["pending"] == 1
        assert not any("click" in s["detail"] for s in stop["steps"])


@pytest.mark.browser
def test_reuse_with_new_data_does_not_reuse_old_values_or_unrelated_rules(tmp_path, monkeypatch):
    """下一轮换编号，已知值仅适用原条件。跨部署不返回方法，最后一步用足预算仍可保存判定。"""
    with demo_site() as site, demo_site() as other:
        with running_test(tmp_path, monkeypatch, site) as (_, run, step):
            remember(run, "DEMO-001 的状态应为待处理", "equals", field="状态", expected="待处理",
                     when={"申请编号": "DEMO-001"})
            step("plan_tests", plan=plan(case("match", "DEMO-001")))
            step("fill", "申请编号", "DEMO-001")
            step("click", "查询")
            step("check_test", scenario=1)
            step("finish_tests")
            method = api.atlas_project_knowledge(run)["methods"][0]
            assert "DEMO-001" not in json.dumps(method)
        with running_test(tmp_path, monkeypatch, site, max_steps=2) as (_, second, step):
            used = step("use_method", method_id=method["method_id"])
            assert used["selected_method"]["source_run"] == run
            with pytest.raises(SiteConfigError, match="已验证方法"):
                step("plan_tests", plan={**plan(case("match", "DEMO-002")), "operation": "无关业务"})
            step("plan_tests", plan=plan(case("match", "DEMO-002")))
            step("fill", "申请编号", "DEMO-002")
            step("click", "查询")
            with pytest.raises(SiteConfigError, match="记录已执行"):
                step("plan_tests", plan=plan(case("match", "DEMO-001")))
            step("check_test", scenario=1, capture=True)
            ended = step("finish_tests")
            new = ended["test"]["cases"][0]
            assert ended["outcome"] == "tested" and new["verdict"] == "passed" and new["rules"] == []
            assert new["actual"]["状态"] == "已通过" and Path(new["screenshot"]).exists()
            assert api.atlas_project_knowledge(second)["methods"] == [method]
        with running_test(tmp_path, monkeypatch, other) as (_, third, step):
            export = api.atlas_project_knowledge(third)
            assert not export["methods"] and not export["expectations"]
            with pytest.raises(SiteConfigError, match="当前部署"):
                step("use_method", method_id=method["method_id"])


@pytest.mark.browser
def test_stale_results_wrong_form_and_warning_are_not_business_success(tmp_path, monkeypatch):
    """两个表单不得互借条件，单改标题不能证明旧行来自新查询，页面错误不得当成查空。"""
    markup = """<form onsubmit="event.preventDefault();document.title='已提交'">
        <input aria-label="申请编号"><button>查询</button></form>
        <form onsubmit="event.preventDefault();document.querySelector('td').textContent='A-1'">
        <input aria-label="其他条件"><button>筛选</button></form>
        <table><tr><th>申请编号</th></tr><tr><td>A-1</td></tr></table>
        <button onclick="document.querySelector('p').textContent='查询失败'">搜索</button><p role=alert></p>"""
    with website({"/": (200, {}, markup)}) as (origin, visits):
        with running_test(tmp_path, monkeypatch, origin, path="/") as (_, _, step):
            with pytest.raises(SiteConfigError, match="合并重复"):
                step("plan_tests", plan=plan(case("filter", "A-1"), {**case("field", "A-1"), "field": "申请编号"}))
            step("plan_tests", plan=plan(case("match", "A-1"), case("filter", "A-2"), case("empty", "A-3")))
            step("fill", "申请编号", "A-1")
            step("click", "查询")
            step("check_test", scenario=1)
            step("fill", "申请编号", "A-2")
            step("click", "筛选")
            step("check_test", scenario=2)
            step("fill", "申请编号", "A-3")
            step("click", "搜索")
            step("check_test", scenario=3)
            with pytest.raises(SiteConfigError, match="全部场景"):
                step("click", "搜索")
            cases = step("finish_tests")["test"]["cases"]
        assert cases[0]["verdict"] == "undetermined" and "回执" in cases[0]["expected"]
        assert cases[1]["verdict"] == "undetermined" and "提交" in cases[1]["expected"]
        assert cases[2]["verdict"] == "error" and cases[2]["actual"] == "查询失败"
        assert visits.count(("GET", "/")) == 1


@pytest.mark.browser
def test_stale_list_after_reset_or_page_number_change_is_not_success(tmp_path, monkeypatch):
    """重置只清输入框、翻页只改页码而旧结果未变时，分别保留不能确认的依据。"""
    markup = """<form><input aria-label=申请编号>
        <button type=button onclick="document.querySelector('td').textContent='Q-2'">查询</button>
        <button type=reset>重置条件</button></form>
        <table><tr><th>申请编号</th></tr><tr><td>Q-1</td></tr></table>
        <span aria-current=page>第1页</span>
        <button onclick="document.querySelector('span').textContent='第2页'">下一页</button>"""
    with website({"/": (200, {}, markup)}) as (origin, _):
        with running_test(tmp_path, monkeypatch, origin, path="/") as (_, _, step):
            step("plan_tests", plan=plan(case("match", "Q-2"), case("reset"), case("pagination")))
            step("fill", "申请编号", "Q-2")
            step("click", "查询")
            step("check_test", scenario=1)
            step("click", "重置条件")
            step("check_test", scenario=2)
            step("click", "下一页")
            step("check_test", scenario=3)
            cases = step("finish_tests")["test"]["cases"]
            assert [c["verdict"] for c in cases] == ["passed", "undetermined", "undetermined"]
            assert "列表仍" in cases[1]["expected"] and "只有页码" in cases[2]["expected"]


@pytest.mark.browser
def test_private_columns_and_prepopulated_input_not_in_evidence_or_screenshot(tmp_path, monkeypatch):
    """有个人字段的错误行仅保留脱敏文字。预填值、邮箱和姓名不能经其他输出重新出现。"""
    markup = """<label>申请编号<input value="preloaded-private"></label>
        <button onclick="document.querySelector('td').textContent='A-2'">查询</button>
        <table><tr><th>申请编号</th><th>姓名</th><th>邮箱</th><th>联系电话</th></tr>
        <tr><td>A-1</td><td>虚拟甲</td><td>fixture@example.org</td><td>13900000000</td></tr></table>"""
    with website({"/": (200, {}, markup)}) as (origin, _):
        with running_test(tmp_path, monkeypatch, origin, path="/") as (store, run, step):
            initial = step("plan_tests", plan=plan(case("match", "A-1")))
            step("fill", "申请编号", "A-1")
            page = step("click", "查询")
            result = step("check_test", scenario=1)
            ended = step("finish_tests")
            item = ended["test"]["cases"][0]
            assert item["verdict"] == "failed" and item["actual"]["申请编号"] == "A-2"
            assert "screenshot" not in item and item["image_note"]
            with store._transaction(mode="ro") as db:
                evidence = db.execute("SELECT evidence FROM query_results WHERE run_id=?", (run,)).fetchone()[0]
                assert not db.execute("SELECT test_context FROM exploration_runs WHERE run_id=?", (run,)).fetchone()[0]
            text = json.dumps([initial, page, result, ended, evidence], ensure_ascii=False)
            assert not any(secret in text for secret in ("虚拟甲", "fixture@example.org", "13900000000", "preloaded-private"))


def test_upgrade_v5_keeps_steps_and_rules(tmp_path, monkeypatch):
    """模拟实际第 5 版的表结构，升级后原规则、账号归属、旧步骤和可读编号不变。"""
    path = tmp_path / "v5.db"

    def previous(db):
        """只运行到旧版已有的知识表。"""
        db.execute("PRAGMA user_version=5")

    with monkeypatch.context() as old:
        old.setattr(Store, "_add_query_tests", staticmethod(previous))
        legacy = Store(path)
    with legacy._transaction(mode="rwc") as db:
        dep = legacy._resolve_entry(db, "https://synthetic.test/", "测试")["deployment_id"]
        run, _ = legacy._begin(db, "read", None, "原任务")
        db.execute("INSERT INTO browser_tasks(run_id,deployment_id,phase,new_account) VALUES(?,?,'done',0)", (run, dep))
        legacy._finish(db, run, "read", "已查到旧申请", None, None)
        db.execute("INSERT INTO knowledge_expectations VALUES(1,?,NULL,'申请','查询','申请','查询','原规则',?,2,'旧时间')", (dep,run))
        original = [tuple(r) for r in db.execute("SELECT * FROM steps")]
    monkeypatch.setenv("WEBTEST_ATLAS_DB", str(path))
    assert "test" not in api.get_run(run)
    assert api.atlas_project_knowledge(run)["expectations"][0]["expectation"] == "原规则"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == RUN_STORE_VERSION
        assert db.execute("SELECT * FROM steps").fetchall() == original
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.browser
def test_mcp_async_grid_freshness_rules_and_no_history_visit(tmp_path, monkeypatch):
    """独立 MCP 进程从另一种页面布局验证筛选条件、迟到的错误行、实际服务回执和历史只读。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    html = """<meta charset="utf-8"><main><h1>工单分派</h1>
        <label for="search">归属组</label><select id="search"><option value="">全部</option>
        <option>东区</option><option>西区</option></select><button>筛选</button>
        <div role="grid"><div role="row"><span role="columnheader">单号</span><span role="columnheader">归属组</span></div>
        <div role="row"><span role="gridcell">SR-45</span><span role="gridcell">东区</span></div>
        <div role="row"><span role="gridcell">SR-46</span><span role="gridcell" id="result">东区</span></div></div>
        <script>document.querySelector("button").onclick=async()=>{
          const resp=await fetch("/queue?group="+encodeURIComponent(document.querySelector("select").value));
          document.querySelector("#result").textContent=await resp.text();
        };</script></main>"""
    path = tmp_path / "grid.db"

    async def verify(url):
        """只从公开工具取得每次引用，不能以输出中排在前面的正确行替代错误行。"""
        async with atlas_session(path) as session:
            started = await call(session, "atlas_start_task", {"url": url, "mode":"test", "environment":"测试"})
            run = started["run_id"]

            async def step(action, **kwargs):
                """在同一个测试编号逐项执行。"""
                return await call(session, "atlas_browser_step", {"run_id":run, "action":action, **kwargs})

            planned = await step("plan_tests", plan={"module":"工单","operation":"组别筛选",
                "scenarios":[case("filter", 归属组="东区")]})
            selected = await step("select", ref=ref(planned["observation"], "归属组"), value="东区")
            executed = await step("click", ref=ref(selected["observation"], "筛选"))
            while executed["observation"]["render"]["state"] == "loading":
                executed = await step("observe")
            checked = await step("check_test", scenario=1)
            result = checked["test"]["cases"][0]
            assert result["verdict"] == "failed" and result["row_number"] == 2, checked
            assert result["actual"] == {"单号": "SR-46", "归属组": "西区"}
            assert "screenshot" in result
            denied = await step("click", ref=ref(checked["observation"], "筛选"))
            assert "finish_tests" in denied["reason"]
            end = await step("finish_tests")
        async with atlas_session(path) as second:
            history = await call(second, "get_run", {"run_id": run})
            assert history == end
            assert history["test"]["cases"][0] == result

    query_path = "/queue?group=%E4%B8%9C%E5%8C%BA"
    with website({"/": (200, {}, html), query_path: (200, {"Content-Type":"text/plain; charset=utf-8"}, "西区")}) as (url, visits):
        asyncio.run(verify(url))
    assert visits.count(("GET", query_path)) == 1
    assert visits.count(("GET", "/")) == 1
    assert not any(method == "POST" for method, _ in visits)
