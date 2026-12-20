"""验证文本日期选择器的计划、展示、填写、独立回读和恢复使用同一控件语义。"""

import json
from datetime import date

import pytest

from examples.functional_site import ORIGINAL, functional_site
from test_functional_flow import approve, propose
from test_landing import website
from test_query_testing import running_test
from webtest_atlas.functional_plan import sample


@pytest.mark.browser
def test_text_date_round_trip_with_document_error(tmp_path, monkeypatch):
    """文本实现的日期框正常参与修改，输入长度限制不能生成会提交合法日期的超长反例。"""
    with functional_site("document") as site:
        def form(name):
            """模拟组件把日期回填到普通文本框，服务端保留实际提交的年月日。"""
            return f"""<form method="post" action="/save" data-record-id="A-16">
                <div><span>生 日：</span><div><input name="day" type="text" maxlength="10"
                     value="{site.state['day']}" placeholder="请选择"></div></div>
                <button>提 交</button><output></output></form>"""

        monkeypatch.setattr(site, "form", form)
        with running_test(tmp_path, monkeypatch, site, path="/profile") as (store, run, step):
            planned = propose(store, run, step, "资料设置")
            assert planned["needs_test_confirmation"] and not site.calls
            assert approve(store, run)["fields"] == ["生日"]
            step("check_test")
            report = step("finish_tests")["test"]
            display, *edits = [case for case in report["cases"] if case["field"] == "生日"]
            assert display["verdict"] == "passed" and "日期有效" in display["actual"]
            assert [case["check"] for case in edits] == ["edit"]
            assert edits[0]["control"] == "date" and edits[0]["verdict"] == "passed"
            assert edits[0]["recovery"] == "restored" and "HTTP 500" in report["report_text"]
            assert len(site.calls) == 2
            changed, restored = [data["day"] for _, _, data in site.calls]
            assert date.fromisoformat(changed).isoformat() == changed != restored
            assert restored == ORIGINAL["day"] and site.state == ORIGINAL
            assert restored not in json.dumps([planned, report], ensure_ascii=False)


@pytest.mark.browser
def test_display_keeps_date_validation_and_native_input_semantics(tmp_path, monkeypatch):
    """不可编辑的非法日期仍应失败，邮件、电话、普通文本框显示均应通过。"""
    markup = """<form><label>预约日期<input readonly value="2025-02-29"></label>
        <label>起始<input readonly placeholder="请选择日期" value="2024/02/29"></label>
        <label>信箱<input type=email readonly value="qa@example.invalid"></label>
        <label>联系方式<input type=tel readonly></label>
        <label>生日祝福<input readonly value="合成祝词"></label></form>"""
    with website({"/": (200, {}, markup)}) as (origin, visits):
        with running_test(tmp_path, monkeypatch, origin, path="/") as (store, run, step):
            propose(store, run, step, "登记", checks=["display"])
            step("check_test")
            report = step("finish_tests")["test"]
            rows = {case["field"]: case for case in report["cases"]}
            assert "日期不存在" in rows["预约日期"]["actual"] and rows["预约日期"]["verdict"] == "failed"
            assert "日期有效" in rows["起始"]["actual"] and rows["起始"]["verdict"] == "passed"
            for label in ("信箱", "联系方式", "生日祝福"):
                assert rows[label]["control"] == "text" and rows[label]["verdict"] == "passed"
            assert not any(method != "GET" for method, _ in visits)
            assert "qa@example.invalid" not in json.dumps(report)


@pytest.mark.parametrize(("initial", "expected"), [
    ("2024/02/29", "2000/01/02"), ("2024年2月9日", "2000年1月2日"), ("2024.02.29", "2000.01.02"),
])
def test_text_date_sample_preserves_format(initial, expected):
    """依据已核实的日期排版生成合成日期，不照抄原始年月日。"""
    item = {"type": "date", "native": "text", "value": initial, "min": "", "max": ""}
    assert sample(item, "edit", "00000001") == expected
