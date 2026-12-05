"""通过真实浏览器引用验证业务图注所指图片、陈旧引用与选择结果。"""

from contextlib import ExitStack

import pytest

from test_agent_browser import ref
from test_landing import website
from webtest_atlas.agent_browser import BrowserTaskError, _Session


@pytest.mark.browser
@pytest.mark.parametrize("wrapped", [False, True])
def test_caption_click_selects_actual_picture_and_result(monkeypatch, wrapped):
    """图注和图片相距较远时，点击无名称图片或包裹它的匿名按钮，站点只收到指定选择。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    image = "<img alt='' width=46 height=30>"
    def choice(label, path):
        """生成一张普通选项图，站点仅对真实鼠标点击返回相应选择结果。"""
        click = f"""onclick="if(event.isTrusted) location.assign('/result/{path}')" """
        target = f"<button {click}>{image}</button>" if wrapped else image.replace("alt", click + "alt")
        return f"<figure>{target}<figcaption>{label}</figcaption></figure>"

    html = "<style>figcaption{padding-top:120px}</style>" + choice("Back", "back") + choice("Front", "front")
    with website({"/": (200, {}, html), "/result/front": (200, {}, "<h1>Confirmed front</h1>")}) as (url, visits), ExitStack() as resources:
        worker = _Session(resources)
        before = worker.start(url)
        assert before["image_choices"] == [{"caption": label, "ref": ref(before, label)} for label in ("Back", "Front")]
        result = worker.action("click", ref(before, "Front"))
        assert "Confirmed front" in result["snapshot"] and result["performed"]["name"] == "Front"
        assert visits.count(("GET", "/result/front")) == 1 and ("GET", "/result/back") not in visits


@pytest.mark.browser
def test_unrelated_ambiguous_disabled_and_changed_images(monkeypatch):
    """同图注多图、纯展示图和禁用控件不映射；页面替换后旧引用不能点击新图片。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    html = """<style>img{width:40px;height:30px}</style>
    <figure><img alt='' onclick='take()'><img alt='' onclick='take()'><figcaption>Two</figcaption></figure>
    <figure><img alt=''><button onclick='take()'>Delete</button><figcaption>Static</figcaption></figure>
    <figure><button aria-label='Delete' onclick='take()'><img alt=''></button><figcaption>Receipt</figcaption></figure>
    <figure><button disabled><img alt=''></button><figcaption>Disabled</figcaption></figure>
    <figure><img id=picture alt='' onclick='take()'><img hidden alt=''><figcaption>First</figcaption></figure>
    <output id=r>Not selected</output><script>function take(){r.textContent='Selected'}</script>"""
    with website({"/": (200, {}, html)}) as (url, _), ExitStack() as resources:
        worker = _Session(resources)
        before = worker.start(url)
        assert before["image_choices"] == [{"caption": "First", "ref": ref(before, "First")}]
        worker._active().evaluate("picture.replaceWith(picture.cloneNode(true))")
        with pytest.raises(BrowserTaskError, match="图注或对应图片已经改变"):
            worker.action("click", ref(before, "First"))
        after = worker.observe()
        assert "Not selected" in after["snapshot"]
        with pytest.raises(BrowserTaskError, match="重新观察"):
            worker.action("click", ref(before, "First"))
        assert "Selected" in worker.action("click", ref(after, "First"))["snapshot"]
