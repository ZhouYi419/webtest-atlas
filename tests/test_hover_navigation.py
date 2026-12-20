"""工作台先挂载头像、后接入菜单时，验证重进能真正触发悬停且每次只点击一次。"""

import pytest

from examples.functional_site import ORIGINAL, SCRIPT, STYLE, Handler, functional_site
from test_functional_flow import approve, propose
from test_query_testing import running_test


def hover_site(site, monkeypatch, scenario):
    """在独立容器挂载悬停菜单，按文档记录事件顺序和服务端真实返回的资料版本。"""
    events, reads = [], []
    original_get = Handler.do_GET

    def get(handler):
        """通过独立只读请求接收合成事件编号，按浏览器触发顺序记录，不依赖网络到达顺序。"""
        if handler.path.startswith("/trace/"):
            _, _, doc, seq, event = handler.path.split("/")
            events[int(doc)][int(seq)] = event
            return handler.response(204, "", "text/plain")
        return original_get(handler)

    def html(name):
        """重进时模拟组件事件尚未挂载，或菜单已展开但暂时无法点击或因视图重挂载而关闭。"""
        doc = len(events)
        events.append({})
        reads.append((len(site.calls), site.state["alias"]))
        return f"""<!doctype html><html lang="zh"><meta charset=utf-8><title>工作台</title>{STYLE}
          <style>
            #avatar,#popup,#mask {{position:fixed;left:20px;bottom:20px;cursor:pointer}}
            #popup,#mask {{bottom:70px;width:168px;height:45px;background:white}}
          </style>
          <main><p>当前工作空间</p>
            <img id="avatar" alt="avatar" width="44" height="44" src="data:image/png;base64,{site.state['badge']}">
            <template>{site.form(name)}</template>
          </main>
          <div id="popup" role="menu" hidden>
            <div role="menuitem"><span role="img" aria-label="user"></span> 个人中心</div>
          </div>
          <div id="mask" hidden></div>
          <script>
          const avatar = document.querySelector('#avatar'), popup = document.querySelector('#popup');
          const mask = document.querySelector('#mask');
          let seq=0, loading={int(bool(doc) and scenario in {"mask", "remount"})};
          const trace = event => fetch('/trace/{doc}/'+seq+++'/'+event);
          avatar.addEventListener('mouseenter', () => trace('enter'));
          const show = () => {{
            trace('open');
            popup.hidden = false;
            if (loading) {{
              loading=false;
              mask.hidden = false;
              setTimeout(() => {{
                if ({int(scenario == "remount")}) {{
                  popup.hidden = true;
                  trace('remount');
                }}
                mask.hidden=true;
                trace('uncover');
              }},350);
            }}
          }};
          let pending;
          const mount = () => {{
            trace('ready');
            avatar.onmouseenter = () => {{
              if ({int(bool(doc) and scenario == "later")}) pending = setTimeout(show, 650);
              else show();
            }};
          }};
          if ({int(bool(doc) and scenario == "hydrate")}) setTimeout(mount,350);
          else mount();
          avatar.onmouseleave = event => {{
            trace('leave');
            clearTimeout(pending);
            if (!popup.contains(event.relatedTarget)) popup.hidden = true;
          }};
          popup.onmouseleave = () => popup.hidden = true;
          popup.firstElementChild.onclick = () => {{
            trace('click');
            popup.hidden = true;
            document.querySelector('main').append(document.querySelector('template').content.cloneNode(true));
            {SCRIPT.replace('$FAULT', '""')}
          }};
          </script></html>"""

    monkeypatch.setattr(Handler, "do_GET", get)
    monkeypatch.setattr(site, "html", html)
    return reads, events


@pytest.mark.browser
@pytest.mark.parametrize("scenario", ["hydrate", "later", "mask", "remount"])
def test_reopen_hover_popup(tmp_path, monkeypatch, scenario):
    """同一菜单首次点击、预检、保存回读、恢复前后均只点击一次，服务端恰好收到两次写入。"""
    with functional_site("document") as site:
        reads, events = hover_site(site, monkeypatch, scenario)
        with running_test(tmp_path, monkeypatch, site, path="/profile") as (store, run, step):
            step("hover", "avatar")
            step("click", "user 个人中心")
            propose(store, run, step, "个人中心", fields=["昵称"], checks=["edit"])
            approve(store, run)
            assert not site.calls
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]

        ordered = [[log[i] for i in sorted(log)] for log in events]
        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), (case["actual"], ordered)
        assert all(log.count("click") == 1 and log.index("open") < log.index("click") for log in ordered)
        if scenario in {"mask", "remount"}:
            assert all(log.index("uncover") < log.index("click") for log in ordered[1:])
        if scenario == "remount":
            assert all("open" in log[log.index("remount") + 1:] for log in ordered[1:])
        assert [(method, path) for method, path, _ in site.calls] == [("POST", "/save")] * 2
        changed, restored = (data["alias"] for _, _, data in site.calls)
        assert changed != ORIGINAL["alias"] == restored
        assert (1, changed) in reads and reads[-1] == (2, restored)
        assert site.state == ORIGINAL
