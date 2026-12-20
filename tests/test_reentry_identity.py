"""重进时主文档仍在加载，核实局部资料缓存与完整身份不能相互替代。"""

from contextlib import ExitStack
from time import sleep

import pytest

import test_record_editor as editor
from test_landing import website
from webtest_atlas import functional_state
from webtest_atlas.agent_browser import _Session
from webtest_atlas.functional_browser import execute
from webtest_atlas.functional_plan import FunctionalSpec, design_cases
from webtest_atlas.functional_state import snapshot


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["cache", "missing", "account", "credential", "cookie", "object",
                                    "missing-final", "missing-idle", "late-fill"])
def test_loading_record_is_not_an_identity_decision(monkeypatch, fault):
    """500 文档的脚本跨段到达。相同身份的缓存更新可恢复，身份或记录切换后禁止覆盖。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(functional_state, "_PANEL_SECONDS", 1)
    documents = []

    def delayed_website(routes):
        """只改动合成编辑器第一次保存后的直接重进，图片及 API 保留原夹具行为。"""
        if "/editor" not in routes:
            return website(routes)
        normal = routes["/editor"]

        def delayed_script():
            """按场景延后挂载或回填，让缓存和服务端回读都由真实站点脚本完成。"""
            sleep(2.45 if fault == "late-fill" else 1.35)
            return 200, {"Content-Type": "application/javascript"}, ""

        def document():
            """恢复前在回填过程中制造短暂空缓存、换人、凭据变化或服务端记录切换。"""
            documents.append(len(calls))
            if len(documents) != 2:
                return normal
            if fault == "missing-idle":
                # 没有脚本或原资料请求在途时，缺失的身份不能用于发起下一次 GET。
                return 500, {}, "<script>localStorage.removeItem('auth-info')</script>"
            if fault == "late-fill":
                # 表单已显示，负责发起回填的脚本两段后才到。整个过程不能再次请求文档。
                html = normal[2].replace(" hidden>", ">").replace(
                    "<script>", '<script src="/late.js"></script><script>', 1)
                return 500, {}, html
            value = calls[0][1]["dueDate"]
            first = {
                "cache": f"data.profile.dueDate='{value}'",
                "missing": "localStorage.removeItem('auth-info')",
                "account": "data.profile.id=765",
                "credential": "data.credential='different'",
                "cookie": "document.cookie='member=other;path=/'",
                "object": "",
                "missing-final": "localStorage.removeItem('auth-info')",
            }[fault]
            prefix = f"""<script>
                const data=JSON.parse(localStorage.getItem('auth-info'));
                {first};
                if (localStorage.getItem('auth-info')) localStorage.setItem('auth-info', JSON.stringify(data));
            </script><script src="/late.js"></script>"""
            body = normal[2]
            if fault in {"object", "missing-final"}:
                # 让服务端对象变化与本地身份变化彼此独立，同时检查脚本完成后仍未恢复登录缓存。
                body = body.replace("if (fault.startsWith('cache'))", "if (false)")
            return 500, {}, prefix + body

        return website({"/editor": document, "/late.js": delayed_script})

    monkeypatch.setattr(editor, "website", delayed_website)
    with editor.record_editor("cache") as (source, _, original, state, calls, reads), ExitStack() as stack:
        worker = _Session(stack)
        worker.start(source + "/editor", testing=True)
        worker._active().locator("form").wait_for(state="visible")
        spec = FunctionalSpec(module="轮播管理", fields=["到期日期"], checks=["edit"]).model_dump()
        before = snapshot(worker, spec)
        case, = design_cases(before, spec)["scenarios"]
        if fault == "object":
            state["id"] = 82
        result = execute(worker, spec, before, case, "aabc1122")
        assert calls and calls[0][1]["dueDate"] != original["dueDate"]
        if fault in {"cache", "missing", "late-fill"}:
            assert result["verdict"] == "passed" and result["recovery"] == "restored", result["actual"]
            assert "操作后等原页面完成加载和字段回填，未重复导航" in result["path"]
            assert documents == [0, 1, 1, 2] and reads[1]["dueDate"] == calls[0][1]["dueDate"]
            assert len(calls) == 2 and state == original
        else:
            assert len(calls) == 1 and documents == [0, 1]
            assert result["recovery"] == "pending" and result["verdict"] == "error"
            expected = "对象" if fault == "object" else "身份"
            assert expected in result["actual"], result["actual"]
            if fault in {"cookie", "missing-idle"}:
                assert len(reads) == 1
