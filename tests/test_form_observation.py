"""用真实 Chromium 合成表单验证只读控件状态与脱敏边界。"""

import json
import re
from contextlib import ExitStack

import pytest

from test_agent_browser import ref
from test_landing import website
from webtest_atlas.agent_browser import _Session


@pytest.mark.browser
def test_form_controls_use_associated_labels_and_never_echo_profile(monkeypatch):
    """原生标签、独立标题和只读日期输入都能核对，原值不得从标题、提示或其他快照旁路出现。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<title>合成用户-42</title><form action="/save">
        <label for="nick">昵称：</label><input id="nick" value="合成用户-42" required>
        <fieldset><legend>联系偏好</legend>
          <label><input type=radio name=pref checked>线上</label><label><input type=radio name=pref>线下</label>
        </fieldset>
        <div><span>出生日期</span><div><div><input placeholder="请选择" readonly value="2024-02-29"></div></div></div>
        <span id=desc>自我介绍</span><textarea aria-labelledby="desc" required></textarea>
        <button>提 交</button><output>合成用户-42 的日期为 2024-02-29</output>
        </form>"""
    with website({"/": (200, {}, markup)}) as (url, visits), ExitStack() as resources:
        worker = _Session(resources)
        original = worker.start(url, testing=True)
        fresh = worker.observe()
        for observed in (original, fresh):
            controls = observed["query_view"]["form_controls"]
            assert set(controls) == {"昵称", "联系偏好", "出生日期", "自我介绍", "提交"}
            assert controls["昵称"] == {"type": "text", "disabled": False, "required": True, "invalid": False,
                                      "filled": True, "readonly": False, "ambiguous": False}
            choice = controls["联系偏好"]
            assert choice["type"] == "radio" and choice["options"] == 2 and choice["selected"] == 1
            assert not choice["ambiguous"] and "[checked]" not in observed["snapshot"]
            day = controls["出生日期"]
            assert day["type"] == "date" and day["readonly"] and day["date_valid"] is True
            assert controls["自我介绍"]["required"] and not controls["自我介绍"]["filled"]
            assert controls["自我介绍"]["invalid"]
            assert controls["提交"] == {"type": "button", "disabled": False, "ambiguous": False}
            assert re.fullmatch(r"s\d+:e\d+", ref(observed, "提 交"))
            payload = json.dumps(observed, ensure_ascii=False)
            assert "合成用户-42" not in payload and "2024-02-29" not in payload
        assert visits.count(("GET", "/")) == 1 and not any("/save" in path for _, path in visits)


@pytest.mark.browser
def test_aria_conflict_invalid_date_and_duplicate_controls(monkeypatch):
    """如实保留冲突、重名、缺值与禁用事实，忽略隐藏项和弹窗外同名字段。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<input aria-label="预约日期" value="2024-10-01">
        <div role=dialog>
          <div role=radiogroup aria-required=true aria-label="类别">
            <div role=radio aria-checked=true>甲</div><div role=radio aria-checked=true>乙</div>
            <div role=radio aria-checked=true hidden>丙</div>
          </div>
          <label>备注<input value="首条备注"></label><input aria-label="备注">
          <div><label>预约日期</label><span><input placeholder="请选择" value="2023-02-29" readonly></span></div>
          <label>失效日<input type=date></label>
          <label>地区<select><option value="">请选择</option><option>东侧</option><option>西侧</option></select></label>
          <label>开启提醒<input type=checkbox checked disabled></label>
          <label>材料<input aria-invalid=true></label><div role=button aria-disabled=true>保存</div>
          <button style="display:none">确认</button>
        </div>"""
    with website({"/": (200, {}, markup)}) as (url, _), ExitStack() as resources:
        worker = _Session(resources)
        observed = worker.start(url, testing=True)
        controls = observed["query_view"]["form_controls"]
        group = controls["类别"]
        assert group["required"] and group["options"] == group["selected"] == 2
        assert controls["备注"]["ambiguous"]
        assert not controls["预约日期"]["ambiguous"] and controls["预约日期"]["date_valid"] is False
        assert not controls["失效日"]["filled"] and controls["失效日"]["date_valid"] is None
        assert controls["地区"]["options"] == 2 and controls["地区"]["selected"] == 0
        assert controls["开启提醒"]["selected"] == 1 and controls["开启提醒"]["disabled"]
        assert controls["材料"]["invalid"] and controls["保存"]["disabled"]
        assert "确认" not in controls
        assert "2023-02-29" not in json.dumps(observed)


@pytest.mark.browser
def test_component_labels_and_known_filters_are_separate(monkeypatch):
    """样式化单选、无障碍组、日期组件和筛选条件都按各自结构识别，查询引用保持可用。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<form><div><label>范围</label><div>
          <label><input type=radio style="opacity:0" checked>甲</label>
          <label><input type=radio style="opacity:0">乙</label></div></div>
        <div role=radiogroup aria-label="类型"><div role=radio>甲</div><div role=radio aria-checked=false>乙</div></div>
        <div><div><label>开始</label></div><div class=date-picker><span>📅</span><input value="2025年2月3日" readonly></div></div>
        <label>编号<input value="A-1"></label><label>状态<select><option>进行中</option></select></label>
        <button>查询</button></form><table><tr><th>编号</th></tr><tr><td>A-1</td></tr></table>"""
    with website({"/": (200, {}, markup)}) as (url, _), ExitStack() as resources:
        worker = _Session(resources)
        current = worker.start(url, testing=True)
        view = current["query_view"]
        assert view["form_controls"]["范围"]["options"] == 2
        assert view["form_controls"]["范围"]["selected"] == 1
        assert view["form_controls"]["类型"]["ambiguous"]
        assert view["form_controls"]["开始"]["date_valid"] is True
        assert view["fields"]["状态"] == "进行中" and view["fields"]["编号"] == "〔未核实〕"
        assert view["rows"] == [{"编号": "A-1"}]
        changed = worker.action("fill", ref(current, "编号"), value="A-2")
        assert changed["query_view"]["fields"]["编号"] == "A-2"
        assert ref(changed, "查询")


@pytest.mark.browser
def test_short_values_do_not_corrupt_fields_refs_or_public_search(monkeypatch):
    """短值只遮盖实际回显，复查不破坏角色、引用和查询区下拉选项，保留相邻标签与日期证据。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<title>当前用户 e</title>
        <form><label>Nickname<input value="e"></label>
          <label>生 日<input type=date value="2004-03-02"></label>
          <label>邮箱<input type=email value="test@example.org"></label>
          <label>性别<select><option>合成选项甲</option><option>合成选项乙</option></select></label>
          <label>所在区域<select><option>合成区域</option></select></label>
          <label>偏好</label><label><input type=radio name=pref checked>甲</label>
          <label><input type=radio name=pref>乙</label>
          <button>提 交</button></form>
        <form><label>编号<input type=search value="REF-12"></label>
          <label>状态<select><option>进行中</option><option>已完成</option></select></label>
          <button>查询</button></form>
        <form><label>类型<select><option>公开选项</option></select></label><button>筛选</button></form>"""
    with website({"/": (200, {}, markup)}) as (url, _), ExitStack() as resources:
        worker = _Session(resources)
        for observed in (worker.start(url, testing=True), worker.observe()):
            view = observed["query_view"]
            assert observed["title"] == "当前用户 〔私密〕"
            assert 'textbox "Nickname"' in observed["snapshot"] and "[checked]" not in observed["snapshot"]
            assert view["form_controls"]["邮箱"]["type"] == "text"
            assert view["form_controls"]["生日"]["date_valid"] is True
            assert view["form_controls"]["偏好"]["selected"] == 1
            assert view["fields"]["性别"] == "〔私密〕" and view["fields"]["状态"] == "进行中"
            assert view["fields"]["所在区域"] == "〔私密〕" and view["fields"]["类型"] == "公开选项"
            assert ref(observed, "提 交") and ref(observed, "查询")
            payload = json.dumps(observed, ensure_ascii=False)
            assert all(v not in payload for v in ("2004-03-02", "test@example.org", "合成选项甲", "合成区域"))
        assert "REF-12" not in worker.secrets
