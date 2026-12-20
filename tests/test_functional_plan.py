"""用陌生页面布局测试字段识别、用例优先级和不能执行的情况。"""

from contextlib import ExitStack

import pytest

from test_landing import website
from webtest_atlas.agent_browser import _Session
from webtest_atlas.agent_transport import ControlDenied
from webtest_atlas.functional_dom import element, inspect_group, read_again
from webtest_atlas.functional_plan import FunctionalSpec, design_cases, sample


FORM = """<main><h1>借阅偏好</h1><form action="/preferences/42" method="post" data-profile-id="42">
<label>推荐标签 <input name="interests" required minlength=2 maxlength=20 value="本机合成读者"></label>
<label>预约数量<input name="limit" type=number min=1 max=13 step=2 value=5></label>
<label>可借日期<input name="day" type=date min="2024-02-29" max="2024-06-01" value="2024-05-01"></label>
<fieldset><legend>借还方式</legend><label><input type=radio name=mode value="a" checked>线上</label>
<label><input type=radio name=mode value="b">自取</label></fieldset>
<label>订阅<select name=feed multiple><option value="Book" selected>书籍</option><option value="Art">绘画</option></select></label>
<button type=button role=switch aria-checked=false aria-label="接收提醒"></button>
<label>签名文件<input name="signature" type=file accept="image/png"></label>
<button type=reset>取消</button><button type=submit>保 存</button></form></main>"""


@pytest.mark.browser
def test_unknown_form_plans_are_derived_from_live_constraints(monkeypatch):
    """修改顺序和字段名无需模板，深度决定组合数量。仅分析时没有写入，页面换对象即拒绝。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    with website({"/": (200, {}, FORM)}) as (url, visits), ExitStack() as stack:
        worker = _Session(stack)
        worker.start(url, testing=True)
        spec = FunctionalSpec(module="借阅偏好").model_dump()
        form = inspect_group(worker, spec)
        assert form["submit"] == "保存" and form["target"] == url + "/preferences/42"
        controls = form["controls"]
        assert controls["接收提醒"]["value"] is False
        assert controls["借还方式"]["value"] == ["a"]
        assert sample(controls["借还方式"], "edit", "") == ["b"]
        assert sample(controls["订阅"], "edit", "") == ["Book", "Art"]
        assert sample(controls["可借日期"], "below", "") == "2024-02-28"
        assert sample(controls["预约数量"], "above", "") == "15"
        assert sample(controls["推荐标签"], "too_long", "") == "A"*21
        for c in controls.values():
            assert element(worker._active(), c).is_visible()
        quick = design_cases(form, {**spec, "depth": "quick"})
        standard = design_cases(form, spec)
        deep = design_cases(form, {**spec, "depth": "deep"}, remaining=80)
        assert "本机合成读者" not in str(deep)
        assert len(quick["scenarios"]) < len(standard["scenarios"]) < len(deep["scenarios"])
        kinds = {c["check"] for c in standard["scenarios"]}
        assert {"cancel", "below", "above", "edit", "linkage", "required", "too_long"} <= kinds
        limited = design_cases(form, spec, remaining=2)
        assert limited["omitted"] and limited["scenarios"][0]["check"] == "edit"
        restricted = design_cases(form, {**spec, "fields": ["推荐标签"], "checks": ["validation"]})
        assert {c["check"] for c in restricted["scenarios"]} == {"required", "too_short", "too_long"}
        # 未核实原件时保留可解释的阻塞，不因只要求取消或边界而扩写其他字段。
        for requested, expected in (("cancel", "cancel"), ("validation", "file_type"), ("upload", "upload")):
            only = design_cases(form, {**spec, "fields": ["签名文件"], "checks": [requested]})["scenarios"]
            assert len(only) == 1 and only[0]["check"] == expected and "可原样恢复" in only[0]["blocked"]
        worker._active().locator("form").evaluate("el=>el.dataset.profileId='43'")
        with pytest.raises(ControlDenied, match="原业务对象"):
            read_again(worker, spec, form)
        assert not any(verb != "GET" for verb, _ in visits)


@pytest.mark.browser
def test_ambiguous_forms_and_cross_origin_submission_denied(monkeypatch):
    """未指定时不猜控件所属表单，跨站目标在填写前拒绝。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    other = '<form action="https://unrelated.invalid"><label>别名<input></label><button>确定</button></form>'
    with website({"/": (200, {}, FORM + other)}) as (url, visits), ExitStack() as stack:
        worker = _Session(stack)
        worker.start(url, testing=True)
        spec = FunctionalSpec(module="借阅").model_dump()
        with pytest.raises(ControlDenied, match="唯一"):
            inspect_group(worker, spec)
        with pytest.raises(ControlDenied, match="超出"):
            inspect_group(worker, {**spec, "fields": ["别名"]})
        assert not any(method != "GET" for method, _ in visits)
