"""把业务图注绑定到图中唯一可操作的图片，点击前再次核对实际元素。"""

from playwright.sync_api import Error

from .agent_transport import BrowserTaskError


# 只借用页面公开的图注和控件关系，既不读取图像内容，也不读取图片地址。
_IMAGE = r"""(figure, name) => {
    const visible = el => !el.closest('[hidden],[inert],[aria-hidden=true]') &&
        el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        Array.from(el.getClientRects()).some(box => box.width && box.height);
    const normalize = text => (text || '').trim().replace(/\s+/g, ' ');
    const captions = Array.from(figure.children).filter(el => el.matches('figcaption') && visible(el));
    if (captions.length !== 1 || normalize(captions[0].innerText) !== normalize(name)) return null;
    const images = Array.from(figure.querySelectorAll('img,input[type=image]')).filter(el =>
        visible(el) && el.closest('figure') === figure && !el.closest('figcaption'));
    if (images.length !== 1) return null;
    const image = images[0];
    if (image.closest(':disabled,[aria-disabled=true]')) return null;
    const imageName = normalize(image.getAttribute('aria-label') || image.alt);
    if (imageName && imageName !== normalize(name)) return null;
    // 仅绑定图片或包裹它的交互区域；工具栏等兄弟按钮有各自独立的引用。
    let actionable = false;
    for (let el = image; el; el = el.parentElement) {
        const control = el.matches('a[href],button,input[type=image],label,[role=button],[role=radio],[role=option],[role=checkbox]');
        if (control && el !== figure) {
            const labels = (el.getAttribute('aria-labelledby') || '').trim().split(/\s+/).filter(Boolean)
                .map(id => el.getRootNode().getElementById(id)?.textContent).join(' ');
            const ownName = normalize(labels || el.getAttribute('aria-label') || el.innerText || el.getAttribute('title'));
            if (ownName && ownName !== normalize(name)) return null;
        }
        if (control ||
            typeof el.onclick === 'function' || el.hasAttribute('tabindex') || getComputedStyle(el).cursor === 'pointer') {
            actionable = true;
        }
        if (el === figure) break;
    }
    return actionable ? image : null;
}"""


def bind_captioned_image(figure, name):
    """只固定当前图注可唯一确定的可操作图片，页面先重绘时留待下次观察。"""
    try:
        handle = figure.evaluate_handle(_IMAGE, name, timeout=400)
    except Error:
        if not figure.count():
            return None
        raise
    image = handle.as_element()
    if image is None:
        handle.dispose()
    return image


def current_captioned_image(figure, name, original):
    """核实图注、图片和所属控件仍然有效，防止点击懒加载后替换的图片。"""
    current = bind_captioned_image(figure, name)
    if current is not None:
        try:
            if current.evaluate("(el, original) => el === original", original):
                return original
        finally:
            current.dispose()
    raise BrowserTaskError("图注或对应图片已经改变，请重新观察页面后选择。")
