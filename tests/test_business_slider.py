"""在真实 Chromium 通过浏览器任务动作设置普通数值滑块，并核对页面实际响应。"""

import pytest

from test_agent_browser import ref, running
from test_landing import website
from webtest_atlas.agent_browser import BrowserTaskError, browser_action


@pytest.mark.browser
def test_native_slider_range_step_and_trusted_result(monkeypatch):
    """使用原生滑块调整查询条件，拒绝越界和步长不符的输入，重复同值不再触发事件。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    html = """<label>Budget<input type=range min=2 max=8 step=0.5 value=4
        oninput="if(event.isTrusted) out.textContent='Budget '+this.value"></label>
        <p id=out>Budget 4</p><button>Save</button>"""
    with website({"/": (200, {}, html)}) as (site, _), running(site) as (handle, first):
        current = ref(first, "Budget")
        for invalid in ("8.5", "4.2", "nan", "infinite"):
            with pytest.raises(BrowserTaskError, match="范围|数值"):
                browser_action(handle, "set_slider", ref=current, value=invalid)
        with pytest.raises(BrowserTaskError, match="滑块"):
            browser_action(handle, "set_slider", ref=ref(first, "Save"), value="5")
        result = browser_action(handle, "set_slider", ref=current, value="6.5")
        assert result["performed"]["value"] == 6.5 and "Budget 6.5" in result["snapshot"]
        assert browser_action(handle, "set_slider", ref=ref(result, "Budget"), value="6.5")["performed"]["value"] == 6.5


@pytest.mark.browser
@pytest.mark.parametrize("knob", [False, True])
def test_pointer_only_business_slider_returns_visible_result(monkeypatch, knob):
    """校验 ARIA 标在轨道或把手上的业务组件，只有真正发生拖动才生成可见业务回执。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    attrs = 'role=slider aria-label="Budget" aria-valuemin=0 aria-valuemax=100 aria-valuenow=20'
    html = f"""<style>#track{{width:500px;height:28px;background:#DDD;position:relative}}
        #knob{{position:absolute;top:2px;left:18%;width:20px;height:24px;background:#444}}</style>
        <div id=track {'' if knob else attrs}><div id=knob {attrs if knob else ''}></div></div>
        <div id=out>Budget 20</div>
        <script>const slider=document.querySelector('[role=slider]'); let active=false;
        track.onpointerdown=e=>{{if(e.isTrusted){{active=true;track.setPointerCapture(e.pointerId)}}}};
        track.onpointerup=e=>{{if(!active)return; active=false;
          const next=Math.round(100*(e.clientX-track.getBoundingClientRect().left)/track.clientWidth);
          setTimeout(()=>{{slider.setAttribute('aria-valuenow',next);out.textContent='Confirmed '+next}},100);
        }};</script>"""
    with website({"/": (200, {}, html)}) as (site, _), running(site) as (handle, first):
        result = browser_action(handle, "set_slider", ref=ref(first, "Budget"), value="70")
        assert result["performed"]["value"] == 70 and "Confirmed 70" in result["snapshot"]


@pytest.mark.browser
def test_disabled_or_unresponsive_slider_cannot_report_success(monkeypatch):
    """禁用控件和忽略操作的站点都保留真实结果，不生成已达到目标的动作回执。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    html = """<label>Disabled<input type=range disabled></label>
        <div role=slider aria-label="Estimate" aria-valuenow=45 style="width:300px;height:28px">Estimate 45</div>"""
    with website({"/": (200, {}, html)}) as (site, _), running(site) as (handle, first):
        with pytest.raises(BrowserTaskError, match="没有可操作"):
            browser_action(handle, "set_slider", ref=ref(first, "Disabled"), value="70")
        with pytest.raises(BrowserTaskError, match="实际读数为 45"):
            browser_action(handle, "set_slider", ref=ref(first, "Estimate"), value="70")
