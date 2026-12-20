"""从当前 DOM 核实登录和查询的操作范围。句柄只存在于持有该页面的浏览器进程。"""

import re
from unicodedata import normalize
from urllib.parse import parse_qs, unquote, urlsplit

from .agent_transport import ControlDenied


WRITE_CONTROL = re.compile(
    r"新增|新建|创建|删除|移除|保存|提交审批|发起审批|确认提交|批准|驳回|编辑|修改|停用|启用|付款|支付|登出|退出登录|"
    r"\b(?:create|delete|remove|save|edit|approve|reject|update|disable|enable|pay|purchase|logout|sign out)\b", re.I)
OTHER_ACCOUNT = re.compile(r"注册|重[设置]|改密|修改密码|找回|创建账号|sign[ -]?up|register|reset|change password|create account", re.I)
_WRITE_PATH = re.compile(r"(?:^|[/_.-])(?:create|delete|remove|save|edit|approve|reject|update|disable|enable|pay|"
                         r"purchase|logout|signout|register|signup|reset)(?:$|[/_.-])", re.I)
_READ_CONTROL = re.compile(r"查询|检索|搜索|筛选|过滤|查看|详情|返回|展开|收起|列表|下一页|上一页|清空条件|重置条件|"
                           r"\b(?:search|filter|find|view|details|next page|previous page|reset filters|read)\b", re.I)
_AUTH_ENTRY = re.compile(r"登[录陆]|验证码|同意.*协议|记住.*登|\b(?:sign in|log in|login|otp|verification code|terms)\b", re.I)
_OPEN_EDITOR = re.compile(r"^(?:编辑|修改|edit\b)", re.I)
_EDITOR_RISK = re.compile(
    r"密码|口令|权限|账号|安全|确认|提交|应用|审批|发货|发布|支付|转账|订单|立即|批量|切换|绑定|重置|"
    r"password|credential|security|permission|confirm|submit|apply|publish|transfer|payment|reset|bulk|account", re.I)


def labels(text):
    """同时检查可见名称和去除排版空白后的名称，避免空格拆散危险操作提示。"""
    plain = normalize("NFKC", text)
    return plain + "\n" + "".join(plain.split())


def write_target(url):
    """声明的表单目标、链接和最终发出的请求使用同一份写操作检查。"""
    parts = urlsplit(url)
    return bool(_WRITE_PATH.search(unquote(parts.path)) or any(
        _WRITE_PATH.fullmatch(item) for item in parse_qs(parts.query).get("action", ())))


# 识别与复选框直接关联的名称或独占一行的说明。完整文案必须只包含登录协议及同意措辞。
AGREEMENT_STATE = r"""box => {
    if (!box.isConnected || box.checked || box.getAttribute('aria-checked') === 'true') return 'skip';
    const visible = node => node && node.checkVisibility() && node.getClientRects().length;
    const labels = Array.from(box.labels || []).filter(visible);
    const names = (box.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id));
    const texts = [box.getAttribute('aria-label'), ...names.filter(Boolean).map(el => el.innerText),
                   ...labels.map(el => el.innerText), box.innerText].filter(Boolean);
    // 页面也可能将协议链接与复选框并排放在独立容器中。遇到另一选项或输入框即停止扩大范围。
    let node = box.parentElement;
    for (let depth = 0; node && depth < 4; depth++, node = node.parentElement) {
        if (node.matches('form,main,body') ||
            node.querySelectorAll('input,button,[role=button],[role=checkbox]:not(:has(input[type=checkbox]))').length !== 1) break;
        if (visible(node) && node.innerText.trim()) texts.push(node.innerText);
    }
    const text = texts.join(' ').normalize('NFKC').toLowerCase();
    const terms = /用户协议|用户服务协议|服务协议|(?:用户|服务|使用)条款|隐私(?:政策|协议|条款)|terms (?:of (?:use|service)|and conditions)|privacy policy/g;
    if (!terms.test(text)) return 'skip';
    const rest = text.replace(terms, '').replace(/登录(?:您的|你的)?(?:帐户|账户|帐号|账号)?即表示(?:您|你)?同意|(?:我|本人)?(?:已|已经)?(?:仔细)?阅读|我同意|本人同意|已同意|同意|接受|遵守|以及|并|且|和|及|与|的/g, '')
        .replace(/\b(?:i|have|read|understand|acknowledge|agree|accept|to|the|our|and)\b/g, '')
        .replace(/[\s《》【】()「」〈〉“”"'。、，,.:：*&/]+/g, '');
    if (!visible(box) && !labels.length || box.closest('[hidden],[inert]')) return 'skip';
    if (rest) return 'mixed';
    if (box.matches(':disabled,[aria-disabled=true]') || box.closest('a,button:not([type=button])')) return 'unavailable';
    return 'pending';
}"""


# 方式切换控件常通过 aria-controls 指向尚未显示的面板，不要求站点翻译特定词语。
PANEL_METHOD = """el => {
    const id = el.getAttribute('aria-controls');
    const panel = id && el.getRootNode().getElementById?.(id);
    if (!panel || el.getAttribute('role') !== 'tab' || panel.querySelector('input[autocomplete~="new-password"]')) return null;
    const password = panel.querySelectorAll('input[type=password]:not([autocomplete~="one-time-code"])').length;
    const code = !!panel.querySelector('input[autocomplete~="one-time-code"]');
    if (password === 1 && !code) return 'password';
    return code && !password ? 'verification_code' : null;
}"""


# HTML 表单的同名输入会覆盖 form.id、action、method、target 和 elements。
# 统一从原生属性访问器读取，既不把控件节点当作地址，也保留提交按钮的显式覆盖。
FORM_NATIVE = """
    const formValue = (form, key) => Reflect.get(HTMLFormElement.prototype, key, form);
    const formSubmission = (form, button) => ({
        action: button?.hasAttribute('formaction') ? button.formAction : formValue(form, 'action'),
        method: button?.hasAttribute('formmethod') ? button.formMethod : formValue(form, 'method'),
        dest: button?.hasAttribute('formtarget') ? button.formTarget : formValue(form, 'target')
    });
"""


# 无 form 的页面只取能包含这组字段的局部面板。
_SCOPE = """fields => {
    const field = fields.at(-1), form = field.form;
    const panel = el => el.closest('[role=form],[role=dialog],dialog,[role=tabpanel],section,article');
    const visible = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) && el.getClientRects().length;
    if (fields.some(el => el.form !== form || !el.isConnected || !visible(el))) return null;
    let scope = form || panel(field);
    if (!scope) {
        scope = field.parentElement;
        while (scope && scope !== document.body &&
            (!fields.every(el => scope.contains(el)) ||
             !scope.querySelector('button,input[type=submit],[role=button],[onclick]'))) scope = scope.parentElement;
    }
    if (!scope || (!form && fields.some(el => panel(el) !== panel(field) || !scope.contains(el)))) return null;
    if (!form && scope === document.body && fields.length > 1 &&
        fields.some(el => el.closest('main,aside,nav,header,footer') !== field.closest('main,aside,nav,header,footer'))) return null;
    const members = form ? [...formValue(form,'elements')] : [...scope.querySelectorAll('input')].filter(el => !el.form);
    const passwords = members.filter(el => el.type === 'password' && visible(el));
    if (passwords.length > 1 || members.some(el => el.autocomplete?.split(' ').includes('new-password') && visible(el))) return null;
    return {field, fields, form, scope};
}"""


# 不持有第二份字段值。原生自动提交也消费这次机会，后续 observe 和新的快照编号不能重新授权。
BIND_LOGIN = """(field, [fields, kind]) => {
""" + FORM_NATIVE + """
    const state = (SCOPE)(fields);
    if (!state) return null;
    const {scope, form} = state;
    const submitted = () => { state.attempted = true };
    state.kind = kind;
    state.attempted = false;
    state.types = fields.map(el => el.type);
    state.valid = () => fields.every((el, i) => el.type === state.types[i] && el.isConnected &&
        el.form === form && (form || scope.contains(el)) && el.getClientRects().length &&
        el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) && !!el.value);
    state.detach = () => form?.removeEventListener('submit', submitted, true);
    form?.addEventListener('submit', submitted, true);
    return state;
}""".replace("SCOPE", _SCOPE)


# 复选框可能由可见标签绘制。仅采用浏览器原生关联，排除隐藏区域、链接及其他可操作后代。
AGREEMENT_LABEL = """el => {
    if (!el.matches('input[type=checkbox]') || el.closest('[hidden],[inert],[aria-hidden=true]')) return null;
    const labels = [...(el.labels || [])].filter(label => label.control === el &&
        !label.closest('[hidden],[inert],[aria-disabled=true],[aria-hidden=true],a,button') &&
        label.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) && label.getClientRects().length &&
        !label.querySelector('button,[role=button],select,textarea'));
    if (labels.length !== 1) return null;
    const label = labels[0];
    if (!label.querySelector('a,[role=link]')) return label;
    // 协议文本中常有独立链接。只点承载复选框的可见外壳，并核实中心命中同一标签内的非链接元素。
    for (let node = el.parentElement; node && label.contains(node); node = node.parentElement) {
        if (node.closest('a,[role=link]') || node.querySelector('a,[role=link]')) break;
        const rect = node.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
        if (hit && node.contains(hit) && !hit.closest('a,[role=link]')) return node;
    }
    return null;
}"""


# 只返回判定用的结构、控件名称和声明目标。绝不以文本框的 value 充当名称。
CONTROL_INFO = """(node, [state, enter]) => {
""" + FORM_NATIVE + """
    const buttons = 'button,input[type=submit],input[type=image],input[type=button],[role=button],[onclick]';
    const visible = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) && el.getClientRects().length;
    const label = el => [el.getAttribute('aria-label'), el.innerText, el.title,
        el.matches('input[type=submit],input[type=button]') ? el.value : ''].filter(Boolean).join(' ').slice(0, 240);
    const el = node.closest('button,input,select,textarea,a[href],[role=button],[role=checkbox],[role=tab],[onclick]') || node;
    const link = el.closest('a[href]');
    const auxiliary = item => item.matches('[aria-expanded],[aria-pressed],[aria-haspopup],[role=tab],[role=switch],[role=checkbox],[role=radio],[type=reset]');
    const owner = item => item.form || item.closest('form');
    const form = owner(el);
    // 隐藏的默认提交钮也可能接收回车。不能用第一个可见按钮代替浏览器的实际默认按钮。
    const allSubmits = form ? [...el.getRootNode().querySelectorAll('button,input[type=submit],input[type=image]')]
        .filter(b => b.form === form && ['submit','image'].includes(b.type)) : [];
    const submits = allSubmits.filter(visible);
    const implicit = enter && el.matches('input:not([type=button]):not([type=submit]):not([type=checkbox]):not([type=radio])');
    const target = implicit ? allSubmits[0] : el;
    const native = !!form && (implicit || submits.includes(el));
    const {action,method,dest} = form ? formSubmission(form,target) : {action:null,method:null,dest:null};
    const search = el.closest('[role=search],search') || (form?.querySelector('input[type=search]') && form);
    let area = form || el.closest('[role=form],[data-autosave],dialog,[role=dialog]');
    // 没有 form 的编辑组件，约束到最近一组同属的可见按钮，不能由整页其他模块的按钮推断。
    if(!area && !search) {
        for(let box=el.parentElement;box && !box.matches('body,html');box=box.parentElement) {
            const peers = [...box.querySelectorAll(buttons)].filter(b=>b!==el && visible(b) && !owner(b));
            if(peers.length){area=box;break;}
            if(box.matches('main,section,article,[role=tabpanel]')) break;
        }
    }
    const editArea = !search && !!area && (area.hasAttribute('data-autosave') || el.hasAttribute('data-autosave') ||
        [...area.querySelectorAll(buttons)].some(b => visible(b) &&
          /^(?:提交|确认修改|应用|保\\s*存(?:修改|更改|设置)?|更新|发送(?:消息)?|save(?:changes)?|send|submit|apply|update)$/i.test(label(b).replace(/\\s+/g,''))));
    // select 的 innerText 包括所有选项，只有归属明确的查询表单才能单独核对其名称。
    const filterName = el.matches('select') ? [el.getAttribute('aria-label'),el.title,
        ...[...el.labels].map(label => [...label.childNodes].filter(n=>n.nodeType===3)
            .map(n=>n.textContent).join(' '))].filter(Boolean).join(' ').slice(0,240) : null;
    const resetFilter = !!form && (el.matches('input[type=reset],button[type=reset]') ||
        (link && link.href === formValue(form,'action') && formValue(form,'method') === 'get' && !link.hasAttribute('onclick')));
    const info = {origin:location.origin, href:link?.href || '', download:!!link?.hasAttribute('download'),
        filterName,resetFilter,editArea,
        editorEntry:!form && !editArea && !el.closest('[formaction],[form],[contenteditable=true],[data-autosave]') &&
            el.matches('[role=menuitem],[role=tab],button[aria-haspopup=dialog],[role=button][aria-haspopup=dialog]'),
        action:action || '', unsafeTarget:!!dest && dest !== '_self', expanded:el.hasAttribute('aria-expanded'),
        label:label(el), submitLabel:target ? label(target) : '', native, implicit, postMethod:method === "post",
        searchSubmit:!!search && (native && submits.length <= 1 ||
            el.matches(buttons) && search.querySelectorAll(buttons).length === 1),
        formLabels:submits.map(label), checkbox:el.matches('input[type=checkbox],[role=checkbox]'),
        disabled:!!el.closest('[inert],[aria-disabled=true],:disabled'), visible:visible(el),
        labelOnly:!visible(el) && !!(AGREEMENT_LABEL)(el),
        privateForm:!!form && [...formValue(form,'elements')].some(f => f.type === 'password' || f.autocomplete === 'one-time-code'),
        same:false, candidate:false, valid:false, attempted:false};
    if (!state) return info;
    const {scope, fields} = state;
    const boundary = el => el.closest('[role=form],[role=dialog],dialog,[role=tabpanel],section,article,main,aside,nav,header,footer');
    const belongs = b => state.form ? owner(b) === state.form :
        !owner(b) && scope.contains(b) && boundary(b) === boundary(state.field);
    info.same = belongs(el);
    info.issuer = el === state.issuer;
    info.attempted = state.attempted;
    if (!info.same) return info;
    info.valid = state.valid() && (SCOPE)(fields)?.scope === scope;
    info.codeStep = state.kind === 'account' && [...scope.querySelectorAll('input[autocomplete~="one-time-code"]')]
        .some(input => belongs(input) && visible(input) && !input.disabled);

    const candidates = [...scope.querySelectorAll(buttons)].filter(b => b !== state.issuer && belongs(b) && visible(b) &&
        !auxiliary(b) && !b.closest('a[href]') && !b.matches('label,input[type=checkbox]'));
    info.candidate = el !== state.issuer && !link && !auxiliary(el) && (implicit ? fields.includes(el) :
        el.matches(buttons) && (native || candidates.includes(el)));
    const available = submits.filter(b => b !== state.issuer);
    info.unique = native ? available.length === 1 : candidates.length === 1;
    info.defaultSafe = !implicit || !target || target !== state.issuer && visible(target) && !auxiliary(target) && !target.disabled;
    info.hasSubmit = available.length > 0;
    info.incomplete = !!state.form && [...formValue(state.form,'elements')].some(f => f.willValidate && !f.validity.valid);
    return info;
}""".replace("SCOPE", _SCOPE).replace("AGREEMENT_LABEL", AGREEMENT_LABEL)


def unsafe_login_label(text):
    """原生表单和对话执行端都拒绝把写操作、注册和密码重置当成登录。"""
    return bool(WRITE_CONTROL.search(text) or OTHER_ACCOUNT.search(text))


def check_write(info, name, *, via_label=False, test_entry=False):
    """检查实际控件与声明目标。测试模式可展开表单外的编辑菜单或弹窗，仍不给它提交权限。"""
    text = labels("\n".join((name, info["label"], info["submitLabel"])))
    read_form = (not info.get("privateForm") and info.get("formLabels")
                 and all(_READ_CONTROL.search(labels(s)) and not unsafe_login_label(labels(s)) for s in info["formLabels"]))
    if read_form and info.get("filterName") is not None:
        text = labels(name + "\n" + info["filterName"])
    # 清空查询条件不等于重置身份。不能用“查看”等字眼覆盖注册、改密的信号。
    account_text = text.casefold().replace("reset filters", "").replace("resetfilters", "").replace("重置条件", "")
    if (read_form and info.get("resetFilter") and name.strip().casefold() in ("重置", "reset")
            and all(label.strip().casefold() in ("", "重置", "reset") for label in (info["label"], info["submitLabel"]))):
        account_text = ""
    if (test_entry and info.get("editorEntry") and not info["same"] and _OPEN_EDITOR.match(name.strip())
            and not _EDITOR_RISK.search(text) and not _AUTH_ENTRY.search(text)):
        # 只去掉入口名称开头的“编辑”。实际标签的保存、删除等附加语义及目标仍会被拒绝。
        text = "\n".join(_OPEN_EDITOR.sub("", normalize("NFKC", part).strip())
                         for part in (name, info["label"], info["submitLabel"]))
        text = labels(text)
    if (WRITE_CONTROL.search(text) or OTHER_ACCOUNT.search(account_text) or info["download"]
            or write_target(info["href"]) or write_target(info["action"])):
        raise ControlDenied("已跳过可能改变业务数据的控件。请选择本次登录、导航或只读查询的实际入口。")
    if info["disabled"] or (not info["visible"] and not via_label):
        raise ControlDenied("当前控件不可操作，请先核对页面要求和最新观察。")
    return text


def check_submit(info, explicit):
    """模型选择登录意图，真实绑定、提交目标和次数只能由执行端判定。"""
    if not info["same"] or not info["valid"] or not info["candidate"]:
        raise ControlDenied("提交控件与本次填写的登录区域不一致，或字段已变化。请在原运行观察当前表单。")
    if info["attempted"]:
        raise ControlDenied("本次身份已尝试提交登录，请先观察结果。站点明确拒绝后才可更正身份或验证码。")
    if not info["defaultSafe"] or info["unsafeTarget"] or (info["hasSubmit"] and not info["native"]):
        raise ControlDenied("该控件不是当前表单可核实的提交入口，请保留原页。")
    if not info["unique"] and (not explicit or info["implicit"]):
        raise ControlDenied("提交入口不唯一。确认实际登录按钮后在原运行用 submit_login 指明它，不要按回车。")
    if info["incomplete"]:
        raise ControlDenied("登录表单仍有未满足的必填项，请核对字段和必需的协议勾选。")


def auth_entry(text):
    """入口名称仅能辅助识别登录导航，不能授权表单提交。"""
    return bool(_AUTH_ENTRY.search(text))


def read_access(info, text, action, role, value):
    """进入编辑区只能导航，不借查询授权发 POST。编辑区输入和选择仍要由授权后的执行器处理。"""
    if info["privateForm"] and info["native"]:
        raise ControlDenied("尚不能核实该登录表单与本机身份的关联，请在原运行确认登录方式与字段。")
    if info.get("editArea") and not info["privateForm"] and not info["same"] and (
            action in {"fill", "select", "set_slider", "press"} or role in {"radio", "checkbox", "switch", "option"}):
        raise ControlDenied("业务编辑区输入或切换可能直接保存。请在功能测试中先用 plan_function 核对本机授权。")
    if action == "press" and value not in {"Enter", "Space"}:
        return False
    if (info.get("editorEntry") or action in {"hover", "fill", "select", "set_slider"}
            or role in {"tab", "menuitem", "combobox", "option", "slider", "figure"} or info["expanded"]):
        return False
    if info["searchSubmit"] or _READ_CONTROL.search(text) or (
            info["implicit"] and info["formLabels"] and all(_READ_CONTROL.search(labels(s)) for s in info["formLabels"])):
        return True
    # 展开和切换可由脚本实现。通过写操作检查后仅允许页面交互，不给未知按钮发放 POST 权限。
    if not info["native"] and (auth_entry(text) or not info["same"] and role in {"button", "link"}):
        return False
    raise ControlDenied("尚不能核实该控件仅用于浏览、查询或本次登录。请保留现场，核对其他入口。")
