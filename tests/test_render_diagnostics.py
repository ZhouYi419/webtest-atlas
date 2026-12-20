"""区分主文档异常、操作等待和用例结果，保留可按运行号回查的事实。"""

import os
from types import SimpleNamespace

import pytest

from test_agent_browser import ref
from test_landing import website
from webtest_atlas import agent_browser as browser, browser_tasks as tasks
from webtest_atlas.store import Store


def test_observation_gap_is_not_page_latency(monkeypatch):
    """页面早已可交互，下一次观察才发现，不能把两次调用的间隔报成页面响应耗时。"""
    now = 10.0
    page = SimpleNamespace(url="about:blank")
    worker = SimpleNamespace(_active=lambda: page, business_navigation_error=None, business_redirect=None,
                             loading_page=None, loading_since=None,
                             _render_signal=lambda page: ("interactive" if now >= 10.03 else "blank", None))
    monkeypatch.setattr(browser, "monotonic", lambda: now)
    assert browser._Session._wait_for_render(worker, 0, False)[1]["state"] == "loading"
    now += 48
    render = browser._Session._wait_for_render(worker, 0, False)[1]
    assert render["state"] == "ready" and render["waited_seconds"] == 48
    message = tasks.render_feedback({"render": render})
    assert "可交互" in message and "48 秒" in message and "调用间隔" in message and "不代表页面响应耗时" in message


@pytest.mark.parametrize("mode", ["test", "task", "explore"])
def test_only_test_runs_keep_document_diagnostics(tmp_path, monkeypatch, mode):
    """相同主文档反复观察不重复记错，不把其他范围的状态码或页面私密正文写入诊断。"""
    store = Store(tmp_path / "atlas.sqlite3")
    page = {"snapshot": "合成私密正文", "render": {"state": "ready", "signal": "content",
                                                   "http_scope": "main_document", "http_status": 502}}
    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: ({"pid": os.getpid()}, page))
    monkeypatch.setattr(tasks.browser, "browser_action", lambda *args, **kwargs: page)
    run = tasks.start_task(store, "https://demo.example.test/", mode=mode)["run_id"]
    tasks.step_task(store, run, "observe")
    page["render"].update(http_scope="fetch", http_status=503)
    tasks.step_task(store, run, "observe")
    page["render"].update(http_scope="main_document", http_status=200)
    tasks.step_task(store, run, "observe")
    details = [s["detail"] for s in store.get(run)["steps"]]
    errors = [text for text in details if text.startswith("主文档 HTTP ")]
    assert not any("合成私密正文" in text for text in details)
    if mode == "test":
        assert len(errors) == 1 and "502" in errors[0] and "可读内容" in errors[0]
    else:
        assert errors == []


def test_pending_action_records_ready_without_guessed_seconds(tmp_path, monkeypatch):
    """悬停后的异步任务已结束但当前渲染计时为零时，仍记恢复及主文档错误，不重放动作。"""
    store = Store(tmp_path / "atlas.sqlite3")
    ready = {"state": "ready", "signal": "interactive", "waited_seconds": 0}
    actions = []

    def hover(handle, action, **kwargs):
        """模拟已执行的悬停仍有工作待定，下一次应被动观察同一操作。"""
        actions.append(action)
        return {"performed": {"action": action, "name": "头像"}, "action_pending": True,
                "render": {"state": "loading", "signal": "action_pending", "waited_seconds": 0}}

    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: ({"pid": os.getpid()}, {"render": ready}))
    monkeypatch.setattr(tasks.browser, "browser_action", hover)
    monkeypatch.setattr(tasks.browser, "wait_for_render", lambda *args, **kwargs: {
        "render": {**ready, "http_scope": "main_document", "http_status": 500}})
    monkeypatch.setattr(tasks.browser, "close_browser", lambda handle: None)
    run = tasks.start_task(store, "https://demo.example.test/", mode="test")["run_id"]
    tasks.step_task(store, run, "hover", ref="profile")
    tasks.step_task(store, run, "observe")
    tasks.step_task(store, run, "stop_tests")
    result = Store(store.db_path).get(run)
    details = [s["detail"] for s in result["steps"]]
    assert actions == ["hover"] and not any(result["test"]["counts"].values())
    assert any("本次操作仍在处理" in text for text in details)
    assert any(text.startswith("等待结束，") and "可交互" in text and "秒" not in text for text in details)
    assert any(text.startswith("主文档 HTTP 500") and "可交互" in text for text in details)


@pytest.mark.browser
def test_interactive_error_kept_on_entry_and_navigation(tmp_path, monkeypatch):
    """真实入口与详情各自有脚本可用，但两次文档异常都要保留，且不能伪造成业务断言。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    routes = {"/": (500, {}, '<script></script><main><a href="/info">资料</a></main>'),
              "/info": (503, {}, '<script></script><main><label>昵称<input value="仅限合成"></label></main>')}
    with website(routes) as (site, visits):
        result = tasks.start_task(store, site + "/", mode="test")
        run = result["run_id"]
        try:
            tasks.step_task(store, run, "click", ref=ref(result["observation"], "资料"))
            tasks.step_task(store, run, "observe")
        finally:
            tasks.step_task(store, run, "stop_tests")
        assert visits.count(("GET", "/info")) == 1
    history = Store(store.db_path).get(run)
    errors = [s["detail"] for s in history["steps"] if s["detail"].startswith("主文档 HTTP ")]
    assert len(errors) == 2 and "500" in errors[0] and "503" in errors[1]
    assert all("仍可交互" in text and "不能据此判断业务接口状态" in text for text in errors)
    assert not any(history["test"]["counts"].values())
