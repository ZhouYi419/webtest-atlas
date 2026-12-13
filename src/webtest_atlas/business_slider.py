"""按业务目标值操作网页上的标准数值滑块，核对实际控件读数。"""

import math
from time import monotonic

from .agent_transport import BrowserTaskError

SLIDER_UNAVAILABLE = "当前控件没有可操作并核实数值的业务滑块。"

# 从控件标准属性取得值和方向；原生控件的步长及上下界由同配置的离线副本校验。
_SLIDER = """(el, target) => {
    const native = el.matches('input[type=range]');
    if (!native && el.getAttribute('role') !== 'slider') return null;
    const number = (text, fallback) =>
        text == null || !text.trim() || !Number.isFinite(Number(text)) ? fallback : Number(text);
    const min = number(el.getAttribute(native ? 'min' : 'aria-valuemin'), 0);
    const max = number(el.getAttribute(native ? 'max' : 'aria-valuemax'), 100);
    const value = native ? el.valueAsNumber : number(el.getAttribute('aria-valuenow'), null);
    const style = getComputedStyle(el);
    const vertical = native ? style.writingMode.startsWith('vertical') : el.getAttribute('aria-orientation') === 'vertical';
    const reverse = vertical ? !native || style.direction === 'rtl' : style.direction === 'rtl';
    let valid = value != null && min <= value && value <= max && min <= target && target <= max;
    if (valid && native) {
        const probe = el.cloneNode();
        probe.value = String(target);
        valid = probe.valueAsNumber === target && !probe.validity.stepMismatch;
    }
    const along = node => vertical ? node.clientHeight : node.clientWidth;
    const across = node => vertical ? node.clientWidth : node.clientHeight;
    // ARIA 有时在单独的把手上。只使用专属轨道，不把含其他操作控件的外层面板当成轨道。
    const parent = el.parentElement;
    const thumb = !native && along(el) < 2 * across(el);
    const parentTrack = thumb && parent && !parent.matches('html,body,form,main') &&
        along(parent) > 2 * along(el) && along(parent) > 2 * across(parent) &&
        Array.from(parent.querySelectorAll('[role=slider],a[href],input,button,select,textarea,[tabindex]'))
            .every(control => control === el || el.contains(control));
    const track = parentTrack ? parent : el;
    return {value, min, max, valid, vertical, reverse, native, parentTrack: !!parentTrack,
        canDrag: !thumb || !!parentTrack, width: track.clientWidth, height: track.clientHeight,
        disabled: el.matches(':disabled') || !!el.closest('[inert],[aria-hidden=true],[aria-disabled=true],[aria-readonly=true]') ||
            !el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})};
}"""

_VALUE = """el => {
    if (el.matches('input[type=range]')) return el.valueAsNumber;
    const raw = el.getAttribute('aria-valuenow');
    return el.getAttribute('role') === 'slider' && raw?.trim() && Number.isFinite(Number(raw)) ? Number(raw) : null;
}"""


def _position(slider, value):
    """将用户指定的数值换算为当前业务滑块轨道内的位置，按控件实际方向计算。"""
    fraction = (value - slider["min"]) / (slider["max"] - slider["min"])
    if slider["reverse"]:
        fraction = 1 - fraction
    width, height = slider["width"], slider["height"]
    return {"x": width / 2 if slider["vertical"] else fraction * (width - 1),
            "y": fraction * (height - 1) if slider["vertical"] else height / 2}


def _read_after_input(control, target, timeout):
    """给站点异步更新数值留出时间；到期后返回控件仍然呈现的实际读数。"""
    deadline = monotonic() + timeout
    current = control.evaluate(_VALUE)
    while current is not None and current != target and monotonic() < deadline:
        control.page.wait_for_timeout(40)
        current = control.evaluate(_VALUE)
    return current


def set_slider(control, value):
    """通过浏览器的键盘或指针设置当前引用指向的数值滑块，成功时返回实测值。"""
    try:
        target = float(value)
    except (TypeError, ValueError, OverflowError):
        raise BrowserTaskError("请提供业务滑块的目标数值。") from None
    if not math.isfinite(target):
        raise BrowserTaskError("请提供有限的业务滑块目标数值。")
    slider = control.evaluate(_SLIDER, target)
    if not slider or slider["value"] is None or not control.is_visible() or slider["disabled"]:
        raise BrowserTaskError(SLIDER_UNAVAILABLE)
    if not slider["valid"]:
        raise BrowserTaskError("目标值不符合当前滑块的范围或步长。")
    current = slider["value"]
    if current == target:
        return current
    control.scroll_into_view_if_needed(timeout=3000)
    if slider["native"] and target in (slider["min"], slider["max"]):
        control.press("Home" if target == slider["min"] else "End", timeout=3000)
    elif slider["canDrag"]:
        track = control.locator("..") if slider["parentTrack"] else control
        # 把手独立时从其中心出发，否则按轨道的当前读数定位。目标始终落在同一条轨道内。
        source = None if slider["parentTrack"] else _position(slider, current)
        control.drag_to(track, source_position=source, target_position=_position(slider, target), steps=8, timeout=3000)
    current = _read_after_input(control, target, .35)
    # 像素舍入、原生把手宽度或仅键盘控件可能留下差值。用真实按键微调，每次核实进展。
    deadline = monotonic() + 2
    while current is not None and current != target and monotonic() < deadline:
        previous = current
        positive = target > previous
        if slider["vertical"]:
            key = "ArrowUp" if positive == slider["reverse"] else "ArrowDown"
        else:
            key = "ArrowRight" if positive != slider["reverse"] else "ArrowLeft"
        control.press(key, timeout=2000)
        current = control.evaluate(_VALUE)
        if current == previous:
            current = _read_after_input(control, target, .2)
        if current is None or abs(current - target) >= abs(previous - target):
            break
    if current != target:
        actual = "未知" if current is None else str(current)
        raise BrowserTaskError(f"未能将业务滑块调至目标值；当前实际读数为 {actual}，请重新观察页面。")
    return current
