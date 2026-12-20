"""通过真实任务入口验证同地址菜单重进、服务端回读恢复与写前保护。"""

import pytest

from examples.functional_site import ORIGINAL, SCRIPT, STYLE, functional_site
from test_functional_flow import approve, propose
from test_query_testing import running_test


# 首次点击的无障碍名称来自前置图标和菜单文案，重进时模拟图标的边界情况。
ICON_CASES = {"icon", "compact", "duplicate", "renamed", "unsafe"}


def menu_site(site, fault, monkeypatch):
    """首屏只提供头像入口。每次重载按已收到的写请求数记录真实返回的昵称，区分预检、修改回读和恢复回读。"""
    reads = []

    def html(name):
        """异步展示菜单，点击才挂载编辑区。重进时图标可缺失，但同名或已换义的入口不得猜选。"""
        replay = bool(reads)
        reads.append((len(site.calls), site.state["alias"]))
        panel = site.form(name)
        icon = '<span role="img" aria-label="user"></span> ' if fault in ICON_CASES else ""
        if replay and icon:
            icon = {"renamed": '<span role="img" aria-label="admin"></span> ',
                    "compact": icon.strip()}.get(fault, "")
        if replay and fault == "changed":
            panel = panel.replace('data-user-id="MEM-42"', 'data-user-id="MEM-43"')
        return f"""<!doctype html><html lang="zh"><meta charset=utf-8><title>工作台</title>{STYLE}
          <main><p>当前工作空间</p>
            <img alt="avatar" width="40" height="40" src="data:image/png;base64,{site.state['badge']}">
            <section></section><template>{panel}</template>
          </main><aside><progress></progress></aside>
          <script>
          const hashRoute = {int(fault == "hash")};
          const avatar = document.querySelector('img');
          if (hashRoute && location.hash) avatar.remove();
          avatar.onmouseenter = () => {{
            if ({int(replay)}) setTimeout(() => document.title = '工作台', 45000);
            if ({int(replay and fault == "missing")}) return;
            setTimeout(() => {{
              const menu = document.querySelector('section');
              menu.innerHTML = '<div role="menuitem">{icon}个人中心</div>';
              if ({int(replay and fault == 'duplicate')}) menu.append(menu.firstChild.cloneNode(true));
              if ({int(replay and fault == 'unsafe')}) menu.firstChild.title='删除账号';
              menu.firstChild.onclick = () => {{
                if (hashRoute) history.pushState(null, '', '#settings');
                menu.replaceChildren(document.querySelector('template').content.cloneNode(true));
                // 模拟控件先挂载、资料稍后返回的编辑区，不提供额外加载标识。
                if ({int(replay and fault == "delayed")}) {{
                  const alias = menu.querySelector('input[name=alias]');
                  const saved = alias.value;
                  alias.value = '';
                  setTimeout(() => alias.value = saved, 450);
                }}
                {SCRIPT.replace('$FAULT', '""')}
              }};
            }}, 100);
          }};
          </script></html>"""

    monkeypatch.setattr(site, "html", html)
    return reads


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["normal", "hash", "delayed", "changed", "missing", *sorted(ICON_CASES)])
def test_menu_reentry_before_write_and_readback(tmp_path, monkeypatch, fault):
    """核实 500 主文档回读与恢复。图标缺失仍可识别原文案，重名、含义变化、菜单消失和换对象均不写入。"""
    fields = ["昵称", "生日"] if fault == "missing" else ["昵称"]
    with functional_site("document") as site:
        reads = menu_site(site, fault, monkeypatch)
        with running_test(tmp_path, monkeypatch, site, path="/profile") as (store, run, step):
            step("hover", "avatar")
            step("click", "user 个人中心" if fault in ICON_CASES else "个人中心")
            propose(store, run, step, "个人中心", checks=["edit"], fields=fields)
            approve(store, run)
            assert not site.calls
            step("check_test")
            report = step("finish_tests")["test"]

        case = report["cases"][0]
        assert [item["field"] for item in report["cases"]] == fields
        assert reads[:2] == [(0, ORIGINAL["alias"])] * 2
        assert site.state == ORIGINAL, (case["actual"], case["recovery"], reads)
        if fault in {"changed", "missing", "duplicate", "renamed", "unsafe"}:
            assert not site.calls and (case["verdict"], case["recovery"]) == ("blocked", "untouched"), case
            reason = ("对象", "身份") if fault == "changed" else ("入口", "菜单", "控件")
            assert any(word in case["actual"] for word in reason), case["actual"]
            if fault == "duplicate":
                assert "不唯一" in case["actual"]
            if fault == "unsafe":
                assert "改变业务数据" in case["actual"]
            if fault == "missing":
                assert "未出现" in case["actual"] and "HTTP 500" in case["actual"]
                assert "未到达原地址" not in case["actual"]
                skipped = report["cases"][1]
                assert (skipped["verdict"], skipped["recovery"]) == ("blocked", "untouched")
                assert "用例 1" in skipped["actual"] and "未开始" in skipped["actual"], skipped["actual"]
            return
        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
        assert case["document_status"] == 500 and case["images"]
        assert [(method, path) for method, path, _ in site.calls] == [("POST", "/save")] * 2
        changed, restored = (data["alias"] for _, _, data in site.calls)
        assert changed != ORIGINAL["alias"] == restored
        assert (1, changed) in reads and reads[-1] == (2, restored)
