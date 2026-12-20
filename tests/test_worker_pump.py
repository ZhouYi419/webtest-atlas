"""用真实工作进程验证两次宿主指令之间，浏览器仍可读取资源且写入保护持续生效。"""

from threading import Event

import pytest

from test_agent_browser import running
from test_landing import website
from webtest_atlas.agent_browser import browser_action


@pytest.mark.browser
def test_delayed_script_runs_with_write_guard_between_commands(monkeypatch):
    """启动返回后才允许加载脚本。站点须在下一次观察前读到脚本、拒绝写入并成功发出后续读取。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    release, completed = Event(), Event()

    def gate():
        """等到父进程收到第一份观察才放行，保证后续请求全部发生在两次浏览器命令之间。"""
        return (200 if release.wait(15) else 504), {}, ""

    def ready():
        """浏览器已经执行延迟脚本并确认两种写操作都被拒绝，通知测试端可以再次观察。"""
        completed.set()
        return 200, {}, ""

    page = """<button id="status">登录入口</button><script>
        fetch('/gate').then(response => {
            if (!response.ok) return;
            const script = document.createElement('script');
            script.src = '/late.js';
            document.head.append(script);
        });
    </script>"""
    script = """Promise.allSettled([
        fetch('/request', {method:'POST', body:'synthetic'}),
        fetch('/delete')
    ]).then(results => {
        if (results.every(result => result.status === 'rejected')) {
            document.querySelector('#status').textContent = '登录资源已加载';
            fetch('/ready');
        }
    });"""
    routes = {
        "/user/login": (200, {}, page),
        "/gate": gate,
        "/late.js": (200, {"Content-Type": "application/javascript; charset=utf-8"}, script),
        "/ready": ready,
    }
    with website(routes) as (site, visits):
        try:
            with running(site + "/user/login", testing=True) as (handle, first):
                assert "登录入口" in first["snapshot"] and not completed.is_set()
                release.set()
                # 不调用 observe 来推动网络，完全依据合成站的实际请求判断。
                assert completed.wait(5), visits
                assert "登录资源已加载" in browser_action(handle, "observe")["snapshot"]
        finally:
            release.set()
    assert [path for _, path in visits if path in routes] == list(routes)
    assert not any(method != "GET" or path in {"/request", "/delete"} for method, path in visits)
