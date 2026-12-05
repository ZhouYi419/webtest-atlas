"""用真实 Chromium 验证同一窗口的延迟渲染、超时和恢复。"""

from contextlib import ExitStack

import pytest

from test_landing import website
from test_agent_browser import ref
from webtest_atlas import agent_browser as browser


@pytest.fixture
def short_wait(monkeypatch):
    """缩短单次观察的等待窗口，测试中的多次调用仍共用真实单调时钟。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_OBSERVE_RENDER_SECONDS", .18)
    monkeypatch.setattr(browser, "_WAIT_RENDER_SECONDS", .8)
    monkeypatch.setattr(browser, "_RENDER_POLL_SECONDS", .04)


@pytest.mark.browser
def test_delayed_login_in_same_document_is_visible_without_reopening(short_wait):
    """初读只有站名和空节点；异步表单替换加载提示后直接返回两个可用字段。"""
    page = "<title>合成站</title><main>合成站</main><div id='app'></div>"
    with website({"/": (200, {}, page)}) as (site, visits), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site)
        assert first["render"]["state"] == "loading" and first["render"]["signal"] == "blank"
        current = worker._active()
        current.evaluate("""() => { app.innerHTML = '<div aria-busy="true">正在加载，请稍候…</div>'; }""")
        spinner = worker.action("observe")
        assert spinner["render"]["state"] == "loading" and spinner["render"]["signal"] == "loading_indicator"
        current.evaluate("""() => { setTimeout(() => {
            app.innerHTML = '<label>账号<input></label><label>密码<input type=password></label>';
        }, 220); }""")
        ready = worker.dispatch("wait_for_render", {})
        assert ready["tab"] == first["tab"] and worker._active() == current
        assert ready["render"]["state"] == "ready" and ready["render"]["signal"] == "interactive"
        assert 'textbox "账号"' in ready["snapshot"] and 'textbox "密码"' in ready["snapshot"]
        assert visits.count(("GET", "/")) == 1 and not any(method == "POST" for method, _ in visits)


@pytest.mark.browser
def test_timeout_counts_time_between_calls_and_resumes_without_navigation(short_wait, monkeypatch):
    """调用之间的时间计入超时，继续只重置等待时间，原文档仍可自行渲染出正文。"""
    monkeypatch.setattr(browser, "_RENDER_TIMEOUT_SECONDS", 1)
    blank = (200, {}, "<title>空白页</title>")
    with website({"/": blank, "/pending": blank}) as (site, visits), ExitStack() as resources:
        worker = browser._Session(resources)
        assert worker.start(site)["render"]["state"] == "loading"
        current = worker._active()
        current.wait_for_timeout(1050)
        current.evaluate("location.replace('/pending')")
        current.wait_for_url("**/pending")
        expired = worker.observe()["render"]
        assert expired["state"] == "timed_out" and expired["signal"] == "blank" and expired["waited_seconds"] >= 1
        restarted = worker.dispatch("wait_for_render", {"restart": True})
        assert restarted["render"]["state"] == "loading" and restarted["render"]["waited_seconds"] == 0
        current.wait_for_timeout(300)
        assert worker.observe()["render"]["state"] == "timed_out"
        current.evaluate("document.body.textContent = '订单中心暂时不可用，请稍后再试'")
        result = worker.observe()
        assert result["render"]["state"] == "ready" and "订单中心暂时不可用" in result["snapshot"]
        assert visits.count(("GET", "/")) == 1


@pytest.mark.browser
def test_local_spinner_does_not_hide_usable_embedded_form_and_http_errors_are_reported(short_wait):
    """隐藏内嵌控件不算就绪，显示后识别影子树表单；空正文 HTTP 错误也有独立证据。"""
    markup = """<title>工作台</title><div role=progressbar aria-label=加载></div>
        <iframe hidden src=/form></iframe>"""
    form = """<div id=host></div><script>
        host.attachShadow({mode:'open'}).innerHTML = '<input aria-label="业务查询">';</script>"""
    routes = {"/": (200, {}, markup), "/form": (200, {}, form), "/down": (503, {}, "<title>不可用</title>")}
    with website(routes) as (site, _), ExitStack() as resources:
        worker = browser._Session(resources)
        assert worker.start(site)["render"]["state"] == "loading"
        page = worker._active()
        page.locator("iframe").evaluate("el => el.hidden = false")
        observed = worker.observe()
        assert observed["render"]["state"] == "ready" and 'textbox "业务查询"' in observed["snapshot"]
        page.goto(site + "/down")
        error = worker.dispatch("wait_for_render", {})
        assert error["render"] == {"state": "ready", "signal": "http_error", "http_status": 503, "waited_seconds": 0}


@pytest.mark.browser
def test_first_read_waits_for_app_and_action_starts_a_new_loading_period(short_wait, monkeypatch):
    """首次等待异步入口，点击后保留同文档的新加载段与动作回执，继续观察不会重放点击。"""
    monkeypatch.setattr(browser, "_RENDER_TIMEOUT_SECONDS", 1)
    markup = """<title>合成站</title><header>合成站<a href=/home>官网</a></header>
        <main id=app aria-busy=true>Loading…</main><script>
        window.clicks = 0;
        setTimeout(() => {
          app.innerHTML = '<button>进入查询</button>';
          app.firstElementChild.onclick = () => {
            window.clicks++;
            app.innerHTML = '<span style="opacity:0">未绘制的表单</span><span aria-busy=true>加载中</span>';
          };
        }, 420);
        </script>"""
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site)
        assert first["render"]["state"] == "ready" and 'button "进入查询"' in first["snapshot"]
        current = worker._active()
        current.wait_for_timeout(1050)
        after = worker.action("click", ref(first, "进入查询"))
        assert after["performed"]["action"] == "click"
        assert after["render"]["state"] == "loading" and after["render"]["signal"] == "loading_indicator"
        current.evaluate("() => { setTimeout(() => app.textContent = '查询结果已就绪', 120); }")
        result = worker.dispatch("wait_for_render", {})
        assert result["render"]["state"] == "ready" and "查询结果已就绪" in result["snapshot"]
        assert current.evaluate("window.clicks") == 1 and visits.count(("GET", "/")) == 1
