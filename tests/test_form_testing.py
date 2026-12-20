"""用可交互的异常文档、真实浏览器控件和合成资料验证只读测试及历史报告。"""

import json

import pytest

from test_landing import website
from test_query_testing import Plan, running_test
from webtest_atlas import __main__ as api
from webtest_atlas.query_testing import _form_check
from webtest_atlas.site_config import SiteConfigError


PROFILE = """<!doctype html><html lang="zh-CN"><meta charset=utf-8><title>工作台</title>
<main><h1>工作台</h1>
<button id="avatar" aria-label="账户头像">头像</button>
<div id="menu" hidden><button role="menuitem" id="entry">个人中心</button></div>
<section id="profile" role="dialog" aria-label="个人中心" hidden>
<h2>个人中心</h2>
<form action="/save" method="post">
<label>昵称<input name="handle" value="DEMO-CONFIDENTIAL-NICK" required placeholder="请输入"></label>
<fieldset><legend>性别</legend>
<label><input type="radio" name="group" checked>男</label>
<label><input type="radio" name="group">女</label>
</fieldset>
<label>生日<input type="text" readonly placeholder="请选择" value="2000-02-29"></label>
<button type="submit">提 交</button></form></section></main>
<script>
document.getElementById("avatar").onpointerover = () => {menu.hidden=false};
document.getElementById("entry").onclick = () => {profile.hidden=false;menu.hidden=true};
</script></html>"""


def profile_plan(*checks):
    """用字段标签和预期控件建立计划，身份数据和个人资料均不属于计划参数。"""
    return Plan(module="个人中心", operation="资料展示", scenarios=[
        {"kind": "form", "field": name, "control": kind, "name": f"核对{name}展示"}
        for name, kind in checks
    ]).model_dump()


@pytest.mark.browser
def test_same_page_controls_and_document_error_are_independent(tmp_path, monkeypatch):
    """从头像菜单进入表单，检查四项、保留主文档异常。回查不访问站点且不暴露个人资料。"""
    with website({"/": (500, {}, PROFILE)}) as (origin, visits):
        with running_test(tmp_path, monkeypatch, origin, path="/") as (store, run, step):
            step("hover", "账户头像")
            page = step("click", "个人中心")
            assert "昵称" in page["observation"]["query_view"]["form_controls"]
            wrong = Plan(module="个人中心", operation="资料展示", scenarios=[
                {"kind": "field", "field": "性别", "conditions": {"昵称": "假设"}, "name": "核对性别"}
            ]).model_dump()
            with pytest.raises(SiteConfigError, match="kind=form"):
                step("plan_tests", plan=wrong)
            plan = profile_plan(("昵称", "text"), ("性别", "radio"), ("生日", "date"), ("提交", "button"))
            start = step("plan_tests", plan=plan)
            for action, label, value in [("fill", "昵称", "不应写入"), ("click", "提 交", None)]:
                with pytest.raises(SiteConfigError, match="只核对表单"):
                    step(action, label, value)
            first = step("check_test", scenario=1)
            assert first["test"]["pending"] == 3
            checked = step("check_test")
            assert step("check_test")["test"] == checked["test"]
            result = step("finish_tests")
            report = result["test"]["report_text"]
            assert result["test"]["counts"]["passed"] == 4, report
            assert all(term in report for term in ("个人中心", "HTTP 500", "悬停", "点击", "昵称", "已回填",
                        "性别", "已选 1 项", "日期有效", "提交", "预期", "实际", run))
            assert len([s for s in result["steps"] if s["detail"].startswith("主文档 HTTP 500")]) == 1
            assert all(c["conditions"] == {} for c in result["test"]["cases"])
            history = api.get_run(run)
            assert history == result
            with store._transaction(mode="ro") as db:
                saved = db.execute("SELECT evidence FROM query_results WHERE run_id=?", (run,)).fetchall()
                assert len(saved) == 4
                encoded = json.dumps([page, start, checked, result, [r[0] for r in saved]], ensure_ascii=False)
                assert "DEMO-CONFIDENTIAL-NICK" not in encoded and "2000-02-29" not in encoded
            assert visits.count(("GET", "/")) == 1 and not any(path == "/save" for _, path in visits)


@pytest.mark.browser
def test_detect_form_failures_and_uncertain_labels(tmp_path, monkeypatch):
    """必填空、非法日期和单选冲突分别报告失败，重复标签保留证据缺口，其他字段继续核对。"""
    markup = """<main><h1>联系方式</h1><label>代号<input required></label>
        <div role=radiogroup aria-label="渠道"><span role=radio aria-checked=true>甲</span>
        <span role=radio aria-checked=true>乙</span></div>
        <label>预约日期<input value="2025-02-29"></label>
        <label>地区<input></label><label>地区<input></label>
        <label>可选备注<textarea></textarea></label><button disabled>保存</button></main>"""
    with website({"/": (200, {}, markup)}) as (url, visits):
        with running_test(tmp_path, monkeypatch, url, path="/") as (_, run, step):
            plan = profile_plan(("代号", "text"), ("渠道", "radio"), ("预约日期", "date"), ("地区", "text"),
                                ("可选备注", "textarea"), ("保存", "button"))
            step("plan_tests", plan=plan)
            step("check_test")
            result = step("finish_tests")["test"]
            assert [c["verdict"] for c in result["cases"]] == [
                "failed", "failed", "failed", "undetermined", "passed", "passed"]
            assert all(term in result["report_text"] for term in
                       ("必填", "已选 2 项", "日期不存在", "重名", "当前为空", "已禁用"))
            assert "未记录到主文档或操作请求的 HTTP 错误" in result["report_text"]
            assert "2025-02-29" not in json.dumps(api.get_run(run))
            assert all("screenshot" not in item for item in result["cases"])
            assert result["cases"][0]["images"][0]["caption"] == "当前控件（已遮盖资料）"
            assert all(c.get("images") or c.get("image_note") for c in result["cases"][:3])
            assert "截图" in result["report_text"] and "evidence/" + run in result["report_text"]
            assert not any(verb == "POST" for verb, _ in visits)


@pytest.mark.browser
def test_legacy_field_without_action_hides_conditions_and_keeps_original_verdict(tmp_path, monkeypatch):
    """旧版用同一资料值登记多项查询。回查不复述资料或编造实测结果，也不改写原证据。"""
    sample = "SYNTHETIC-PRIVATE-PROFILE"
    with website({"/": (200, {}, "<main><h1>个人中心</h1></main>")}) as (url, visits):
        with running_test(tmp_path, monkeypatch, url, path="/") as (store, run, step):
            plan = Plan(module="个人中心", operation="查看资料", scenarios=[
                {"kind": "field", "field": name, "name": f"核对{name}", "conditions": {"昵称": sample}}
                for name in ("昵称", "性别", "生日")])
            step("plan_tests", plan=plan.model_dump())
            for index in range(1, 4):
                step("check_test", scenario=index, issue="undetermined", value=f"页面已显示 {sample}")
            result = step("finish_tests")
            before = list(visits)
            history = api.get_run(run)
            assert visits == before and result == history
            assert sample not in json.dumps(history, ensure_ascii=False)
            assert history["test"]["counts"]["undetermined"] == 3
            assert all(not case["conditions"] for case in history["test"]["cases"])
            assert all(term in history["test"]["report_text"] for term in ("昵称", "性别", "生日", "独立的操作证据"))
            with store._transaction(mode="ro") as db:
                records = db.execute("SELECT evidence FROM query_results WHERE run_id=?", (run,)).fetchall()
                assert len(records) == 3 and all(sample in r["evidence"] for r in records)


def test_form_evidence_is_bound_to_page_and_current_control():
    """换标签、失去状态或遇到登录拦截时不能用旧控件判定。控件消失和日期格式不明要分开。"""
    case = profile_plan(("到期日期", "date"))["scenarios"][0]
    initial = {"type": "date", "filled": True, "ambiguous": False, "date_valid": True}
    view = {"form_controls": {"到期日期": initial}}
    ctx = {"form_page": ["t1", "route"], "baseline": view}
    page = {"tab": "t1", "navigation_key": "route", "render": {"state": "ready"}, "query_view": view}
    assert _form_check(case, {**page, "tab": "t2"}, ctx)["verdict"] == "undetermined"
    assert _form_check(case, {**page, "login_form_active": True}, ctx)["verdict"] == "blocked"
    assert _form_check(case, {**page, "render": {"state": "ready", "signal": "http_error",
                                               "http_status": 403}}, ctx)["verdict"] == "blocked"
    page["query_view"] = {"form_controls": {"保存": {"type": "button"}}}
    assert _form_check(case, page, ctx)["verdict"] == "failed"
    page["query_view"]["form_controls"]["到期日期"] = {**initial, "date_valid": None}
    assert _form_check(case, page, ctx)["verdict"] == "undetermined"
    page["query_view"]["form_controls"]["到期日期"] = {**initial, "disabled": True,
                                                       "required": True, "filled": False}
    result = _form_check(case, page, ctx)
    assert result["verdict"] == "passed" and "需有值" not in result["expected"] and "已禁用" in result["actual"]
