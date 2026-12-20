"""通过回环合成站验证修改与恢复的请求完成信号，区分迟到的回执和未传完的响应。"""

from threading import Event

import pytest

from examples.functional_site import ORIGINAL, Handler
from test_functional_actions import page_case
from webtest_atlas import functional_actions
from webtest_atlas.action_evidence import field_image
from webtest_atlas.functional_browser import execute, snapshot
from webtest_atlas.functional_plan import design_cases


@pytest.mark.browser
@pytest.mark.parametrize("pending", [True, False], ids=["pending-font", "ready-font"])
def test_pending_font_keeps_isolated_control_picture(monkeypatch, pending):
    """字体就绪和加载中两种情况下均隔离原生输入框，拒绝描边、阴影、选区与伪元素泄露资料。"""
    with page_case(monkeypatch, "profile") as (worker, site, spec):
        page = worker._active()
        held_fonts = []

        def pending_font(route):
            """只挂起测试页主动加载的同源字体，不请求外部服务。"""
            held_fonts.append(route)

        font = ""
        if pending:
            page.route("**/pending.woff", pending_font)
            font = """<style>@font-face{font-family:Slow;src:url('/pending.woff')}
                p{font-family:Slow}</style>"""
        page.set_content(font + """<style>p,input{transition:visibility 1s, color 1s}</style>
            <p>private</p><label for=title data-private=hidden>名称</label>
            <input id=title value=first>""", wait_until="domcontentloaded")
        page.wait_for_function("pending => (document.fonts.status==='loading')===pending", arg=pending)
        node = page.query_selector("#title")
        first = field_image(page, node, "名称")
        assert bool(held_fonts) == pending and first
        # 保持相同的焦点和边框状态，仅改变应被遮盖的值。
        node.evaluate("el => el.value = 'different'")
        assert field_image(page, page.locator("#title"), "名称") == first
        assert field_image(page, node, "名称", "different") not in (None, first)
        node.select_text()
        assert field_image(page, node, "名称") is None
        assert node.evaluate("el=>el.selectionStart===0 && el.selectionEnd===el.value.length")
        node.evaluate("el=>{el.setSelectionRange(0,0);el.blur()}")
        rule = page.add_style_tag(content="label::after{content:attr(data-private)!important}")
        reasons = []
        assert field_image(page, node, "名称", diagnostics=reasons) is None
        assert reasons == ["遮罩未通过可见性检查"]
        rule.evaluate("el=>el.remove()")
        for prop in ("-webkit-text-stroke:1px black", "text-shadow:1px 1px red"):
            node.evaluate("(el,css)=>el.style.cssText=css+'!important;-webkit-text-security:none!important'", prop)
            assert field_image(page, node, "名称") is None
        node.evaluate("el=>el.removeAttribute('style')")
        assert field_image(page, node, "名称") == first
        page.evaluate("""() => {
            const neighbor = document.createElement('span');
            neighbor.textContent = 'private';
            neighbor.style.cssText = 'visibility:visible!important;position:absolute;margin-left:-10px';
            document.body.append(neighbor);
        }""")
        assert field_image(page, node, "名称") is None
        page.evaluate("document.querySelector('span').remove()")
        node.evaluate("el=>el.style.setProperty('-webkit-text-fill-color','red','important')")
        assert field_image(page, node, "名称") is None
        assert page.evaluate("getComputedStyle(document.querySelector('p')).visibility==='visible'")
        for route in held_fonts:
            route.abort()


@pytest.mark.browser
@pytest.mark.parametrize("unfinished", [False, True], ids=["slow-receipt", "unfinished-body"])
def test_restore_waits_for_its_own_receipt(monkeypatch, unfinished):
    """同一昵称只修改、恢复各一次。即使原值已经入库，也不能用回读替代恢复 POST 的完整回执。"""
    reads = []
    released = Event()
    if unfinished:
        monkeypatch.setattr(functional_actions, "_SUBMIT_WAIT_SECONDS", 1)

    class RestoreHandler(Handler):
        """沿用示例站的真实写入和版本处理，仅在第二次提交落库后控制回执。"""

        def response(self, status, body, mime):
            """正常场景延迟超过旧的两段等待总和。异常场景只给出 200 响应头和首字节。"""
            if self.command == "POST" and self.path == "/save" and len(self.server.calls) == 2:
                if unfinished:
                    self.send_response(status)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(body.encode())))
                    self.end_headers()
                    self.wfile.write(body.encode()[:1])
                    self.wfile.flush()
                    self.server.release.wait(20)
                    return
                if self.server.release.wait(10.5):
                    return
                released.set()
            super().response(status, body, mime)

        def do_GET(self):
            """用服务端实际返回的昵称和响应放行顺序核对每次独立重进。"""
            if self.path == "/profile":
                reads.append((len(self.server.calls), self.server.state["alias"], released.is_set()))
            super().do_GET()

    with page_case(monkeypatch, "profile", fields=["昵称"], checks=["edit"]) as (worker, site, spec):
        site.RequestHandlerClass = RestoreHandler
        before = snapshot(worker, spec)
        case, = design_cases(before, spec)["scenarios"]
        result = execute(worker, spec, before, case, "0f87a922", capture=True)
        photos = result.pop("photos")
        assert [(method, path) for method, path, _ in site.calls] == [("POST", "/save")] * 2
        changed, original = (data["alias"] for _, _, data in site.calls)
        assert changed != ORIGINAL["alias"] == original and site.state == ORIGINAL
        assert (1, changed, False) in reads
        assert result["verdict"] == "passed", result
        edit, restore = result["actions"]
        assert edit["sent"] and not edit["pending"] and edit["requests"][0]["status"] == 200
        assert restore["phase"] == "恢复" and restore["sent"]
        receipt, = restore["requests"]
        assert receipt["method"] == "POST"
        if unfinished:
            assert restore["pending"] and "status" not in receipt, result
            assert receipt["state"] == "结果待核实"
            assert result["recovery"] == "pending" and "重进已读到原值" in result["recovery_note"]
            return
        assert not restore["pending"] and receipt["status"] == 200, result
        assert receipt["identifiers"]["data.recordId"] == "OBJ-25"
        assert result["recovery"] == "restored" and reads[-1] == (2, original, True), result
        assert len(photos) == 2 and all(photo["data"].startswith("iVBORw0KGgo") for photo in photos)
