"""验证本机观察迟到时保留原运行、清空旧控件且只查询一次登录提交的结果。"""

import os
from threading import Event
from unittest.mock import MagicMock

import pytest

from test_agent_browser import ref
from test_landing import website
from webtest_atlas import agent_transport as transport
from webtest_atlas import browser_tasks as tasks
from webtest_atlas.store import Store


@pytest.mark.parametrize(("stage", "failure", "sent"), [
    ("connect", TimeoutError(), 0),
    ("hello", TimeoutError(), 1),
    ("reply", TimeoutError(), 2),
    ("connect", ConnectionRefusedError(), 0),
    ("hello", b"invalid\n", 1),
    ("reply", b'{"other":true}\n', 2),
])
def test_worker_timeout_is_distinct_from_disconnect_and_bad_protocol(monkeypatch, stage, failure, sent):
    """模拟连接、握手和回执故障。只把超时标为结果未知，任何故障都不能自动再发。"""
    handle = {"port": 1, "token": "synthetic"}
    challenge = "a" * 48
    hello = transport._encode({"proof": transport._proof(handle["token"], "server", challenge),
                               "challenge": "b" * 48})
    connect = MagicMock()
    client = connect.return_value.__enter__.return_value
    stream = client.makefile.return_value.__enter__.return_value
    if stage == "connect":
        connect.side_effect = failure
    else:
        stream.readline.side_effect = [hello, failure] if stage == "reply" else [failure]
    monkeypatch.setattr(transport.secrets, "token_hex", lambda size: challenge)
    monkeypatch.setattr(transport.socket, "create_connection", connect)
    with pytest.raises(transport.BrowserTaskError) as exc:
        transport.call_worker(handle, "action", action="submit_login")
    if isinstance(failure, TimeoutError):
        assert isinstance(exc.value, transport.WorkerTimeout)
        assert "超时" in str(exc.value) and "不能重发" in str(exc.value)
    else:
        assert not isinstance(exc.value, transport.WorkerTimeout)
    connect.assert_called_once()
    assert client.sendall.call_count == sent


@pytest.mark.parametrize("pause", [False, True])
def test_login_observation_recovers_without_replaying_submit(tmp_path, monkeypatch, pause):
    """登录后等待回执超时，验证直接恢复和累计满 120 秒暂停后续办都只提交一次。"""
    store = Store(tmp_path / "atlas.sqlite3")
    handle = {"pid": os.getpid(), "port": 1, "token": "synthetic"}
    form = {"title": "登录", "snapshot": '- button "登录" [ref=s1:e1]', "tabs": [{"title": "登录"}]}
    pending = {**form, "performed": {"action": "submit_login", "role": "button", "name": "登录"},
               "login_transport": {"state": "pending"}, "action_pending": True,
               "render": {"state": "loading", "signal": "action_pending", "waited_seconds": 0}}
    ready = {"title": "工作台", "snapshot": '- heading "工作台"', "tabs": [{"title": "工作台"}],
             "render": {"state": "ready", "signal": "interactive", "waited_seconds": 1},
             "login_transport": {"state": "response", "http_status": 200}}
    now = 1000
    delays = [65, 4, 1] if pause else [65]
    actions, waits = [], []

    def dispatch(connection, operation, **arguments):
        """在同一合成连接上模拟登录、首次等回执和排队等待握手，最后送达原 POST 结果。"""
        nonlocal now
        assert connection == handle
        if operation == "action":
            actions.append(arguments["action"])
            return pending
        assert operation == "wait_for_render"
        waits.append(arguments["restart"])
        if delays:
            now += delays.pop(0)
            raise transport.WorkerTimeout("模拟超时")
        return ready

    monkeypatch.setattr(tasks, "monotonic", lambda: now)
    monkeypatch.setattr(tasks.browser, "start_browser", lambda *args, **kwargs: (handle, form))
    monkeypatch.setattr(tasks.browser, "call_worker", dispatch)
    run = tasks.start_task(store, "https://slow.example.test/", environment="测试环境", login=True)["run_id"]
    tasks.step_task(store, run, "submit_login", ref="s1:e1")
    first = tasks.step_task(store, run, "observe")
    assert first["status"] == "running" and "observe" in first["reason"] and "不可重发" in first["reason"]
    page = first["observation"]
    assert page["render"] == {"signal": "worker_pending", "state": "loading", "waited_seconds": 65}
    assert not page["snapshot"] and not page["tabs"] and "performed" not in page and "_worker_since" not in page
    if pause:
        now += 50  # 两次调用之间的间隔也计入从首次观察开始的等待。
        before = tasks.step_task(store, run, "submit_login", ref="s1:e1")
        assert before["observation"]["render"]["waited_seconds"] == 119
        assert before["observation"]["render"]["state"] == "loading"
        stopped = tasks.step_task(store, run, "observe")
        assert stopped["status"] == "waiting" and stopped["waiting_for_render"] and "继续" in stopped["reason"]
        assert stopped["observation"]["render"] == {"signal": "worker_pending", "state": "timed_out", "waited_seconds": 120}
        assert tasks.step_task(store, run, "observe")["waiting_for_render"]
        assert waits == [False, False, False]
        result = tasks.step_task(store, run, "continue_render")
        assert waits == [False, False, False, True]
    else:
        result = tasks.step_task(store, run, "submit_login", ref="s1:e1")
        assert waits == [False, False]
    assert result["run_id"] == run and result["status"] == "running" and result["observation"] == ready
    assert actions == ["submit_login"]
    steps = [step["detail"] for step in store.get(run)["steps"]]
    assert sum("submit_login" in step for step in steps) == 1
    assert sum("POST 返回 HTTP 200" in step for step in steps) == 1


@pytest.mark.browser
def test_worker_replies_after_original_connection_times_out(tmp_path, monkeypatch):
    """真实子进程处理页面时让首次观察超时。原连接关闭后继续同一运行，不再点击或重新开页。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    store = Store(tmp_path / "atlas.sqlite3")
    release = Event()

    def detail():
        """等待宿主已记录超时才返回唯一一次业务读取的结果。"""
        assert release.wait(35)
        return 200, {}, "工单已签收"

    html = """<main><button onclick="fetch('/detail').then(r=>r.text()).then(t=>this.textContent=t)">
        查看详情</button></main>"""
    with website({"/": (200, {}, html), "/detail": detail}) as (site, visits):
        start = tasks.start_task(store, site, environment="测试环境", mode="explore")
        run = start["run_id"]
        try:
            clicked = tasks.step_task(store, run, "click", ref=ref(start["observation"], "查看详情"))
            assert clicked["observation"]["action_pending"]
            with monkeypatch.context() as patch:
                patch.setitem(transport._REPLY_SECONDS, "wait_for_render", .15)
                delayed = tasks.step_task(store, run, "observe")
            assert delayed["observation"]["render"]["signal"] == "worker_pending"
            release.set()
            ready = tasks.step_task(store, run, "observe")
            assert ready["run_id"] == run and "工单已签收" in ready["observation"]["snapshot"]
            assert visits.count(("GET", "/")) == visits.count(("GET", "/detail")) == 1
        finally:
            release.set()
            tasks.step_task(store, run, "stop_exploration")
