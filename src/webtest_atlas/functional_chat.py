"""合成两轮对话。只把本次真实发送的关联响应和新增助手消息作为证据。"""

import re
from contextlib import suppress

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout

from .agent_transport import ControlDenied
from .functional_actions import act
from .functional_state import snapshot
from .query_page import evidence_image


_ANSWERS = r"""() => {
    const nodes = Array.from(document.querySelectorAll('[data-role=assistant],[data-message-author-role=assistant],'
        +'[data-author=assistant],[role=log] article,[role=log] [data-sender=bot]'));
    return nodes.filter(n=>n.checkVisibility({checkOpacity:true}) && n.getClientRects().length
        && !n.closest('[data-role=user],[data-author=user],[data-message-author-role=user]')
        && !nodes.some(other=>n!==other && n.contains(other))).map(n=>n.innerText.trim().slice(0,4096));
}"""
_SESSION = re.compile(r"(?:^|[.\-_])(?:session|conversation|thread|chat|dialogue|dialog|会话|对话)[_.-]?(?:id|uuid|no|编号|号)$", re.I)


def _thread(action):
    """按响应中明确命名的会话标识关联，多个互相矛盾的值不选取其一。"""
    identifiers = {value for req in action.get("requests", []) for key, value in req.get("identifiers", {}).items()
                   if _SESSION.search(key)}
    return next(iter(identifiers)) if len(identifiers) == 1 else None


def _answer(page, previous):
    """必须新增一条可见的助手消息。输入框、历史回答、用户消息和请求正文不能充当回答。"""
    try:
        page.wait_for_function("count=>{const answers=(" + _ANSWERS + ")();"
                               "return answers.length>count&&answers.at(-1).length>0}", arg=len(previous),
                               timeout=3500).dispose()
    except PlaywrightTimeout:
        return ""
    after = page.evaluate(_ANSWERS)
    return after[-1] if previous == after[:-1] and len(after) == len(previous) + 1 else ""


def conversation(worker, spec, case, marker, current, result, lease):
    """对同一输入框发送两次合成消息，第二次问题不含答案。没有可靠会话号时单独指出证据缺口。"""
    from .functional_browser import _issue, _store_action
    page = worker._active()
    label = case["field"]
    if current["controls"][label]["value"]:
        raise ControlDenied("消息框已有草稿，未覆盖或发送现有内容。")
    reference = "AT-" + marker
    prompts = [f"请记住测试编号 {reference}，只回答已记住。", "上一轮的测试编号是什么？只回答编号。"]
    result.update(sample=" → ".join(prompts), basis="本次两轮合成提问、独立的助手回复及对应会话标识")
    sessions = []
    answers = []
    for number, prompt in enumerate(prompts, 1):
        if number > 1:
            current = snapshot(worker, spec, previous=current)
            if current["controls"][label]["value"]:
                result.update(verdict="blocked", actual="第一轮结束后消息框未清空，未覆盖后续内容。")
                return
        previous = page.evaluate(_ANSWERS)
        if number == 1:
            result["recovery"] = "pending"
        action = act(worker, spec, current, label, "chat", prompt, lease=lease)
        action["turn"] = number
        # 空白输入框不能证明助手回复。仅在无法安全截取新回答时作为现场备用。
        fallback = action.pop("image", None)
        _store_action(result, action)
        if action["sent"]:
            result.update(recovery="residue", recovery_note=f"已发送 {number} 条合成消息，可能保留在业务会话中，未删除历史。")
            sessions.append(_thread(action))
            if sessions[-1]:
                result["sessions"] = [[key, value] for a in result["actions"] for req in a.get("requests", [])
                                      for key, value in req.get("identifiers", {}).items() if _SESSION.search(key)]
            else:
                result["identifier_note"] = "关联响应未提供唯一可安全公开的业务会话标识，未使用登录会话或运行号代替。"
        elif number == 1:
            result.update(recovery="untouched", recovery_note="未发送消息。")
        if action.get("blocked") or not action["sent"] or _issue(action):
            if fallback:
                result["photos"].append(fallback)
            result.update(verdict="blocked" if action.get("blocked") else "error",
                          actual=f"第 {number} 轮" + (action.get("blocked") or _issue(action) or "未观察到消息请求"))
            return
        answer = _answer(page, previous)
        if not answer:
            result.update(verdict="undetermined", actual=f"第 {number} 轮未能唯一识别新增的助手回复，未使用用户原话判定。")
            return
        answers.append(answer)
        # 只允许本次生成的编号或不含业务信息的短回答进入文字与截图。未知内容只报告匹配和长度。
        visible = answer in {"已记住", "找不到", "不知道", reference} and worker._text(answer) == answer
        action["answer"] = "「" + answer + "」" if visible else (
            ("回答中含本轮合成编号" if reference in answer else "未出现本轮编号") + f"（{len(answer)} 字，原文已隐藏）")
        png = None
        if visible:
            with suppress(Error):
                if png := evidence_image(page, worker._text, [answer]):
                    result["photos"].append({"caption": f"第 {number} 轮助手回复", "data": png})
        if not png and fallback:
            result["photos"].append({**fallback, "caption": f"第 {number} 轮发送现场（回复内容已隐藏）"})
        result["path"].append(f"核对第 {number} 轮新增回复")
    if all(sessions) and len(set(sessions)) != 1:
        result.update(verdict="failed", actual="两轮关联到不同的业务会话，连续对话未保持相同标识。")
    elif reference not in answers[1]:
        result.update(verdict="failed", actual="第二轮助手回复未包含第一轮的合成编号。")
    elif not all(sessions):
        result.update(verdict="undetermined", actual="第二轮正确回忆了合成编号，缺少服务端会话连续性证据。")
    else:
        result.update(verdict="passed", actual="会话标识一致，第二轮助手回复包含第一轮的合成编号。")
