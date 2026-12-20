"""从浏览器实时读取查询表单、可见行和详情。原始页面与整屏图片不离开工作进程。"""

import base64
import re

from playwright.sync_api import Error

from .browser_controls import labels
from .form_controls import FORM_CONTROLS, describe_controls
from .query_knowledge import public_text


_PRIVATE_FIELD = re.compile(
    r"姓名|昵称|生日|出生年月|出生日期|性别|身份证|证件号|住址|收货地址|银行卡|手机|电话|邮箱|密码|验证码|密钥|令牌|"
    r"\b(?:password|passcode|e-?mail|phone|mobile|full name|nickname|dob|birthday|birthdate|date of birth|gender|"
    r"address|token|cookie|authorization)\b", re.I)


# 仅提取有结构依据的字段。重名、跨表、合并单元格和虚拟列表不猜对应关系。
_QUERY_VIEW = r"""control => {
    const shown = el => el && el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})
        && !el.closest('[inert],[aria-hidden=true]') && el.getClientRects().length;
    const text = el => (el?.innerText || '').trim().replace(/\s+/g, ' ');
    const all = (root, selector) => [...root.querySelectorAll(selector)].filter(shown);
    const fields = [], choices = [], detail = [];
    const owner = control?.form || control?.closest('form');
""" + FORM_CONTROLS + r"""
    let columns = [], rows = [], partial = false, notice = '';
    const grids = all(document, 'table,[role=table],[role=grid],[role=treegrid]');
    if (grids.length === 1) {
        const grid = grids[0];
        for (const row of all(grid,'tr,[role=row]')) {
            const heads = all(row, 'th,[role=columnheader]');
            const cells = all(row, 'td,[role=cell],[role=gridcell],[role=rowheader]');
            if (heads.length === 1 && cells.length === 1) {
                detail.push([text(heads[0]),text(cells[0])]);
            } else if (heads.length && !cells.length) {
                if (columns.length) partial = true;
                columns = heads.map(text);
            } else if (cells.length === 1 && cells[0].colSpan > 1) {
                notice = text(cells[0]);
            } else if (cells.length) {
                if (rows.length >= 100 || cells.length !== columns.length) partial = true;
                else rows.push(cells.map(text));
            }
        }
        if (+grid.getAttribute('aria-rowcount') > rows.length + 1) partial = true;
    } else if (grids.length > 1) partial = true;
    for (const key of all(document,'dt')) {
        const val = key.nextElementSibling;
        if (val?.tagName === 'DD' && shown(val)) detail.push([text(key),text(val)]);
    }
    const alerts = all(document, '[role=alert]').map(text).filter(Boolean);
    const messages = all(document, '[role=status],[aria-live],output').map(text).filter(Boolean);
    if (!notice && messages.length === 1) notice = messages[0];
    return {fields,choices,controls,columns,rows,partial,notice,detail,alert:alerts[0]||'',page:text(all(document,'[aria-current=page]')[0]),
            busy:!!all(document,'[aria-busy=true]').length};
}"""


def _mask_values(text, hidden):
    """遮盖回显。极短的字母和数字只替换独立值，避免破坏可访问性角色名和公开的操作名称。"""
    for term in hidden:
        if len(term) < 3 and term.isascii() and term.isalnum():
            text = re.sub(rf"(?<![a-zA-Z0-9]){re.escape(term)}(?![a-zA-Z0-9])", "〔私密〕", text)
        else:
            text = text.replace(term, "〔私密〕")
    return text


def observe_query(page, scrub, entered, control=None, *, private=None):
    """提交前按所属表单重取查询条件。检查资料表单只公开标签和状态，原值用于同步遮盖回显。"""
    data = page.evaluate(_QUERY_VIEW) if control is None else control.evaluate(_QUERY_VIEW)
    secrets = private if private is not None else set()
    profiles = set()
    for item in data["controls"]:
        name, value = item.get("name") or "", item.get("value", "")
        sensitive = _PRIVATE_FIELD.search(labels(name)) or item["type"] in ("email", "tel")
        if sensitive and "scope" in item:
            profiles.add(item["scope"])
            secrets.update(v for v in item.get("values", []) if v)
        # 未输入的资料可能被原样回显在标题、提示或快照中。避免把已提交的筛选条件当作私密回填。
        if value.strip() and (sensitive or not data["columns"] and not item.get("search")
                              and value not in entered and len(value.strip()) > 1):
            secrets.add(value.strip())
    if profiles and not data["columns"]:
        for item in data["controls"]:
            if item.get("scope") in profiles and item["type"] == "select" and not item["search"]:
                secrets.update(v for v in item["values"] if v and v not in entered)
    hidden = sorted(secrets, key=len, reverse=True)

    def clean(value):
        """先完成脱敏再限制长度，避免切断凭据造成局部泄露。"""
        return public_text(scrub(_mask_values(value, hidden)))[:240].strip()

    def pairs(items):
        """舍弃重名字段，避免从碰巧相同的名称推断业务对应关系。"""
        result, duplicates = {}, set()
        for name, value in items[:40]:
            key = clean(name).rstrip("：:")
            if not key or key in result:
                duplicates.add(key)
            if value and _PRIVATE_FIELD.search(labels(key)):
                if not value.startswith("〔"):
                    secrets.add(value)
                result[key] = "〔私密〕"
            else:
                result[key] = clean(value)
        return {k: v for k, v in result.items() if k not in duplicates}

    fields = pairs([(k, v if not v or v in entered or k in data["choices"] else "〔未核实〕")
                    for k, v in data["fields"]])
    columns = [clean(k).rstrip("：:") for k in data["columns"]]
    partial = (data["partial"] or len(columns) > 40 or len(set(columns)) != len(columns)
               or len(data["fields"]) > 40 or len(data["detail"]) > 40)
    rows = []
    remaining = 24000
    for cells in data["rows"]:
        remaining -= sum(map(len, cells))
        if remaining < 0:
            partial = True
            break
        if any(len(v) > 240 for v in cells):
            partial = True
        rows.append(pairs(list(zip(columns, cells, strict=True))))
    return {"form_controls": describe_controls(data["controls"], clean),
            "fields": fields, "choices": [clean(v).rstrip("：:") for v in data["choices"][:40]],
            "rows": rows, "partial": partial, "columns": columns[:40], "detail": pairs(data["detail"]),
            "notice": clean(data["notice"]), "alert": clean(data["alert"]),
            "page": clean(data["page"]), "busy": data["busy"]}


def redact_observation(observation, private):
    """同步遮盖快照、图片说明和标题中的私密回显，保留可访问的临时引用和操作名称。"""
    hidden = sorted(private, key=len, reverse=True)

    def redact(text):
        """保留本次快照的控件引用和可用业务文字。"""
        return public_text(_mask_values(text, hidden))

    snapshot = observation["snapshot"]
    if "query_view" in observation:
        # 快照保留各项名称，选中数量来自控件证据，不在选项旁暴露个人选择。
        snapshot = re.sub(r'(?m)^([ \t]*- (?:radio|checkbox)\b[^\n]*?) \[checked\]', r'\1', snapshot)
    parts = re.split(r"(\[ref=s\d+:e\d+\])", snapshot)
    parts[::2] = [redact(part) for part in parts[::2]]
    observation["snapshot"] = "".join(parts)
    observation["title"] = redact(observation["title"])
    for tab in observation["tabs"]:
        tab["title"] = redact(tab["title"])
    for image in observation.get("image_choices", []):
        image["caption"] = redact(image["caption"])


# 只截实际业务证据对应的一小块纯文字。遮盖其它节点、背景图及伪元素，避免带出邻行与页面装饰。
_SAFE_ELEMENT = r"""el => {
    const kids = [el,...el.querySelectorAll('*')];
    if (kids.some(k => !k.matches('tr,td,th,div,p,span,output,small,b,strong,em,a,dd,li,article')
        || k.shadowRoot || k.hasAttribute('style') || k.isContentEditable)) return null;
    const rect = el.getBoundingClientRect();
    if (!rect.width || !rect.height || rect.width>1500 || rect.height>260) return null;
    const path = [];
    for (let node=el;node.parentElement;node=node.parentElement)
        path.unshift(':nth-child(' + ([...node.parentElement.children].indexOf(node)+1) + ')');
    return {selector:'html > '+path.join(' > '), text:el.textContent.trim().replace(/\s+/g,' '),
            parts:kids.flatMap(k => [...k.childNodes].filter(n=>n.nodeType===3)
                .map(n=>n.textContent.trim().replace(/\s+/g,' ')).filter(Boolean))};
}"""


def evidence_image(page, scrub, allowed):
    """仅截取与本次证据逐段完全相符的行、回复或提示。页面变化或有遮盖风险时放弃截图。"""
    values = {s for s in allowed if s}
    if not values or any("〔" in s or scrub(s) != s or public_text(s) != s for s in values):
        return None
    try:
        candidates = page.locator("tr:visible,[role=row]:visible,[role=status]:visible,[role=alert]:visible,"
                                  "output:visible,dd:visible,[data-role=assistant]:visible,[role=log] article:visible")
        # 在浏览器侧筛选，限制纯文本之外的可执行内容和单次检查成本。
        matches = candidates.evaluate_all("""(nodes, allowed) => nodes.slice(0, 110).map((node,i) =>
            [...node.querySelectorAll('td,dd,span,a,[role=cell],[role=gridcell]'),node]
            .some(el => allowed.includes(el.innerText.trim())) ? i : -1).filter(i => i>=0)""", list(values))
        for index in matches[:8]:
            item = candidates.nth(index)
            check = item.evaluate(_SAFE_ELEMENT, timeout=1000)
            if (not check or not check["parts"] or set(check["parts"]) != values
                    or not re.fullmatch(r"html(?: > :nth-child\(\d+\))+", check["selector"])):
                continue
            selector = check["selector"]
            style = """* {visibility:hidden!important;background-image:none!important;box-shadow:none!important;
                text-shadow:none!important;filter:none!important;mask:none!important}
                *::before,*::after,*::marker {content:none!important}""" + selector + ", " + selector + """ * {
                visibility:visible!important;color:#111!important;background:white!important}"""
            png = item.screenshot(style=style, timeout=1800, scale="css")
            if item.evaluate(_SAFE_ELEMENT, timeout=1000) == check:
                return base64.b64encode(png).decode("ascii")
    except Error:
        # 导航和弹窗可能在截图时改变页面。调用方会在报告中注明没有安全图片。
        return None
    return None
