"""在真实浏览器里复现主区先出现外框、切错标签以及回到原任务。"""

from contextlib import ExitStack, contextmanager

import pytest

from test_landing import website
from webtest_atlas import agent_browser as browser
from webtest_atlas.agent_transport import BrowserTaskError


@pytest.fixture(autouse=True)
def isolated_browser(monkeypatch):
    """缩短测试的单轮观察预算，由测试主动推进页面事件，不靠延时猜测加载进度。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_OBSERVE_RENDER_SECONDS", .15)
    monkeypatch.setattr(browser, "_WAIT_RENDER_SECONDS", .4)


SHELL = """<title>控制台</title>
<aside><a href="/">其他导航</a></aside>
<main><h2>设备详情</h2><button aria-label="消息"><img alt=""></button></main>
<script>addEventListener("details", () => {
  document.querySelector("main").insertAdjacentHTML("beforeend", "<label>型号<input></label>当前已连接")
})</script>"""


@pytest.mark.browser
@pytest.mark.parametrize("status", [200, 500])
def test_main_content_not_navigation_chrome(status):
    """导航、标题和图标没有提供详情，文档状态码在正文到达前后始终属于主文档。"""
    with website({"/": (status, {}, SHELL)}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        page = worker.start(site)
        assert page["render"]["state"] == "loading" and page["render"]["signal"] == "main_pending"
        worker._active().evaluate("dispatchEvent(new Event('details'))")
        result = worker.dispatch("wait_for_render", {})
        assert result["render"]["state"] == "ready" and "当前已连接" in result["snapshot"]
        if status == 500:
            assert result["render"]["http_status"] == 500
            assert result["render"]["http_scope"] == "main_document"
        assert visits == [("GET", "/")]


@pytest.mark.browser
def test_main_timeout_keeps_document(monkeypatch):
    """主文档 500 且主区等满后，仍允许在同一个页面接收迟到的正文。"""
    with website({"/": (500, {}, SHELL)}) as (site, visits), ExitStack() as stack:
        worker = browser._Session(stack)
        worker.start(site)
        worker.loading_since = browser.monotonic() - browser._RENDER_TIMEOUT_SECONDS
        assert worker.observe()["render"]["state"] == "timed_out"
        assert worker.dispatch("wait_for_render", {"restart": True})["render"]["state"] == "loading"
        worker._active().evaluate("document.querySelector('main').innerHTML='<p>没有匹配的数据</p>'")
        assert worker.observe()["render"]["state"] == "ready"
        assert visits == [("GET", "/")]


@contextmanager
def workspace():
    """复现登录前开过第二个站，核实身份后又切错标签的路径。"""
    routes = {"/login": (200, {}, "<h1>登录</h1><input>"), "/app": (500, {}, SHELL)}
    with website(routes) as (site, visits), website({"/": (200, {}, "<h1>其他站</h1>")}) as (other, _), ExitStack() as stack:
        worker = browser._Session(stack)
        worker.start(site + "/login", explore=True)
        original = worker._active()
        original.goto(site + "/app")
        with worker.context.expect_page() as popup:
            original.evaluate("url => {window.open(url)}", other)
        popup.value.wait_for_load_state("domcontentloaded")
        worker.action("select_tab", tab=1)
        worker.export_state()
        yield worker, original, visits


@pytest.mark.browser
def test_reject_wrong_tab_then_read_original():
    """目标不可用时返回真实原页，后到的正文可读取，且恢复尝试不重开登录入口。"""
    with workspace() as (worker, original, visits):
        rejected = worker.action("select_tab", tab=2)
        assert worker._active() is original and rejected["tab"] == 1
        assert rejected["tab_recovery"] == "rejected" and "performed" not in rejected
        assert all(t["id"] != 2 for t in rejected["tabs"])
        original.evaluate("dispatchEvent(new Event('details'))")
        resumed = worker.action("reopen_entry")
        assert resumed["tab"] == 1 and "当前已连接" in resumed["snapshot"]
        assert visits.count(("GET", "/login")) == 1


@pytest.mark.browser
def test_closed_tab_preserves_allowed_context():
    """业务标签关闭后回到最近的同来源页面，所有受信页面都关闭时拒绝读取其他来源。"""
    with workspace() as (worker, original, visits):
        original.evaluate("dispatchEvent(new Event('details'))")
        second = worker.context.new_page()
        second.goto(worker.business_origin + "/login")
        assert worker.action("select_tab", tab=3)["tab"] == 3
        second.close()
        answer = worker.action("reopen_entry")
        assert answer["tab"] == 1 and "当前已连接" in answer["snapshot"]
        assert answer["tab_recovery"] == "restored"
        original.close()
        with pytest.raises(BrowserTaskError, match="业务标签"):
            worker.action("observe")
        assert visits.count(("GET", "/login")) == 2


@pytest.mark.browser
def test_dialog_or_feedback_can_complete_an_empty_main():
    """非业务浮动按钮不能结束等待，明确的空结果和弹窗表单可以。"""
    page = SHELL + '<button style="position:fixed">工具</button>'
    with website({"/": (200, {}, page)}) as (site, _), ExitStack() as stack:
        worker = browser._Session(stack)
        assert worker.start(site)["render"]["state"] == "loading"
        current = worker._active()
        current.evaluate("""document.body.insertAdjacentHTML('beforeend','<dialog open><label>代码<input></label></dialog>')""")
        assert worker.observe()["render"]["state"] == "ready"
        current.evaluate("""() => {
            document.querySelector('dialog').remove()
            document.querySelector('main').innerHTML = '<p role=status>没有符合条件的记录</p>'
        }""")
        result = worker.observe()
        assert result["render"]["state"] == "ready" and "没有符合条件的记录" in result["snapshot"]


def test_exploration_wait_precedes_reopen_checkpoint_and_finish(tmp_path, monkeypatch):
    """同一探索收到误操作时先回到原页。延迟完成后才能按本轮实际内容结案。"""
    import os
    from webtest_atlas import browser_tasks as tasks
    from webtest_atlas.store import Store

    store = Store(tmp_path / "atlas.sqlite3")
    handle = {"pid": os.getpid(), "port": 1, "token": "local"}
    shell = {"title": "工作区", "snapshot": "- heading: 详情", "tab": 1,
             "render": {"state": "loading", "signal": "main_pending", "waited_seconds": 2}}
    complete = {**shell, "snapshot": "- paragraph: 交货状态", "render": {"state": "ready", "signal": "content"}}
    replies = iter([shell, shell, complete])
    closed = []

    def next_snapshot(connection, *, restart):
        """仅提供尚未到达和真正到达后的两种页面状态。"""
        assert connection == handle and not restart
        return next(replies)

    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: (handle, shell))
    monkeypatch.setattr(tasks.browser, "wait_for_render", next_snapshot)
    monkeypatch.setattr(tasks.browser, "close_browser", closed.append)
    first = tasks.start_task(store, "https://demo.example.test", mode="explore", site_name="详情")
    run = first["run_id"]
    for action in ("reopen_entry", "checkpoint"):
        assert tasks.step_task(store, run, action)["observation"]["render"]["state"] == "loading"
    result = tasks.step_task(store, run, "finish_exploration")
    assert result["observation"]["snapshot"] == complete["snapshot"] and not closed
    tasks.step_task(store, run, "finish_exploration")
    assert closed == [handle]
