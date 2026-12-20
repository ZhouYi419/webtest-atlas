"""用合成站核对上传入口、原件归属和禁止写入的边界。"""

import pytest

from examples.functional_site import ORIGINAL, PNG, FunctionSite
from test_functional_actions import page_case
from webtest_atlas.functional_browser import execute, snapshot
from webtest_atlas.functional_dom import element, forms
from webtest_atlas.functional_plan import design_cases


pytestmark = pytest.mark.browser


def _cover_form(self, name):
    """在可见图片按钮里放入隐藏选择器，另放无关图标，重进时从服务端加载当前封面。"""
    return f"""<form action="/save" method=post data-product-id="P-44">
        <label>别名<input name=alias value="合成小松鼠"></label>
        <div role=button tabindex=0 aria-label="封面">
          <img alt="当前封面" src="data:image/png;base64,{self.state['badge']}">
          <input type=file name=badge accept="image/png" style="display:none">
        </div>
        <img alt="网站图标" src="data:image/png;base64,{PNG}">
        <button>保存</button><output></output></form>"""


def test_replace_nested_cover_and_restore(monkeypatch):
    """上传按钮内的隐藏文件框可准确绑定，完成替换、独立重读和原字节恢复。"""
    monkeypatch.setattr(FunctionSite, "form", _cover_form)
    with page_case(monkeypatch, "profile") as (worker, site, spec):
        group = snapshot(worker, spec)
        assert group["controls"]["封面"]["type"] == "file"
        assert group["attachment"]["data"] == PNG
        case = next(c for c in design_cases(group, spec)["scenarios"] if c["check"] == "upload")
        result = execute(worker, spec, group, case, "0f87a922")
        assert (result["verdict"], result["recovery"]) == ("passed", "restored"), result
        assert len(site.calls) == 2 and site.state == ORIGINAL


def test_external_upload_in_single_dialog_form(monkeypatch):
    """弹窗里唯一表单与同一编辑区的外置上传项合并，重新定位仍指向真实文件框。"""
    with page_case(monkeypatch, "profile") as (worker, site, spec):
        page = worker._active()
        page.locator("main").evaluate(f"""main=>main.innerHTML=`
          <div role=dialog>
            <div role=group><img src="data:image/png;base64,{PNG}">
              <button type=button aria-controls=cover>更换封面</button>
              <input hidden id=cover type=file name=badge accept="image/png">
            </div>
            <form><label>简称<input name=alias></label><button>保存</button></form>
          </div>`""")
        group = snapshot(worker, spec)
        assert set(group["controls"]) == {"简称", "保存", "更换封面"}
        assert group["attachment"]["label"] == "更换封面"
        node = element(page, group["controls"]["更换封面"])
        assert node.get_attribute("id") == "cover"
        assert not site.calls


def test_missing_local_original_blocks_write(monkeypatch):
    """无局部原件或局部多图均须保留阻塞用例，不能用同表单的无关图标恢复。"""
    monkeypatch.setattr(FunctionSite, "form", _cover_form)
    with page_case(monkeypatch, "profile") as (worker, site, spec):
        trigger = worker._active().locator("[role=button]")
        for count in (0, 2):
            trigger.evaluate("""(box,count)=>{
              box.querySelectorAll('img').forEach(n=>n.remove());
              for(let i=0;i<count;i++)box.prepend(document.querySelector('img').cloneNode());
            }""", count)
            group = snapshot(worker, spec)
            assert "attachment" not in group
            case = next(c for c in design_cases(group, spec)["scenarios"] if c["check"] == "upload")
            result = execute(worker, spec, group, case, "0f87a922")
            assert result["verdict"] == "blocked" and "可原样恢复" in result["actual"]
            assert not site.calls and site.state == ORIGINAL


def test_unrelated_hidden_inputs_are_not_upload_targets(monkeypatch):
    """排除无操作入口、跨表单指向、重复标识和同时包裹多个文件框的入口。"""
    with page_case(monkeypatch, "profile") as (worker, site, _):
        page = worker._active()
        page.locator("main").evaluate("""main=>main.innerHTML=`
          <form><label>标题<input name=title></label>
            <input hidden type=file name=orphan aria-label=内部附件>
            <input hidden type=file name=cross id=foreign>
            <button type=button aria-controls=dup>重复</button>
            <input hidden type=file name=a id=dup><input hidden type=file name=b id=dup>
            <div role=button>多选<input hidden type=file name=c><input hidden type=file name=d></div>
          </form>
          <form><button type=button aria-controls=foreign>外部上传</button></form>`""")
        groups = forms(page)
        assert groups and all(c["type"] != "file" for g in groups for c in g["controls"].values())
        assert not site.calls
