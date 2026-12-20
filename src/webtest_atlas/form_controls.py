"""统一识别展示和功能测试的表单控件。仅在本机执行器保留回填值及原生节点关联。"""

import re
from datetime import date


# 和查询区共用一次 DOM 观察。原字段值只在浏览器工作进程里用于核对格式和遮盖回显。
FORM_CONTROLS = r"""
    const controls = [], groups = new Map();
    const inputs = 'input,select,textarea,[role=textbox],[role=radio],[role=checkbox],[role=switch],[contenteditable=true]';
    const elements = Array.from(document.querySelectorAll(inputs+',button,[role=button]'));
    const forms = new Map();
    // 仅在本次观察中关联同一资料表单的下拉项，不能遮盖相邻查询表单里的筛选条件。
    const scopeOf = el => {
        const form=el.form || el.closest('form,[role=form],[role=search],search,[role=dialog],dialog') || document;
        if (!forms.has(form)) forms.set(form,forms.size);
        return forms.get(form);
    };
    // 只有功能执行器需要原节点。对话观察不会返回可操作句柄或原始表单值。
    const collect = (descriptor, ...nodes) => {
        if (typeof captureNodes !== 'undefined' && captureNodes) {
            descriptor.nodes=nodes;
            descriptor.scope=scopeOf(nodes[0]);
        }
        controls.push(descriptor);
    };
    // 引用名和外置标签都可能包裹控件，避免把输入值、选项或操作按钮拼进字段名。
    const labelText = node => {
        if (!node) return '';
        const copy = node.cloneNode(true);
        copy.querySelectorAll(inputs+',button,[role=button],[hidden],[aria-hidden=true]').forEach(n=>n.remove());
        return copy.textContent.trim().replace(/\s+/g,' ');
    };
    // 仅使用实际关联的标签，不能从标签所在表单的全部文字推断控件归属。
    const named = el => {
        const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
        return ids.map(id=>labelText(document.getElementById(id))).filter(Boolean).join(' ')
            || el.getAttribute('aria-label') || labelText(el.labels?.[0]);
    };
    // 兼容把标题和控件放在相邻容器的组件，遇到另一个业务字段时停止向上寻找。
    const adjacent = el => {
        for (let box=el, depth=0; box?.parentElement && depth<5; box=box.parentElement, depth++) {
            if (box.matches('form,body,main,[role=form],dialog,[role=dialog]')) break;
            const prev = box.previousElementSibling;
            if (shown(prev) && prev.matches('label,span,div,p,dt,th,strong') && !prev.htmlFor
                && !prev.querySelector(inputs+',button,a,[role=button]')) {
                const title = prev.innerText.trim();
                if (title.length<=60 && !title.includes('\n') && /\p{L}/u.test(title)) return title;
            }
            if (all(box.parentElement,inputs).some(n=>!box.contains(n))) break;
        }
        return '';
    };
    // 约束来自控件声明和当前状态。读取 validity 不触发校验事件，也不点击或提交。
    const flags = el => ({
        disabled:el.matches(':disabled') || !!el.closest('[aria-disabled=true]'),
        readonly:!!el.readOnly || el.matches('[aria-readonly=true]'),
        required:!!el.required || el.matches('[aria-required=true]'),
        invalid:el.matches('[aria-invalid=true]') || !!(el.willValidate && !el.validity.valid)
    });
    // 有些组件用脚本控制互斥，不声明 name 或 radiogroup。仅在独立容器里合并纯单选项。
    const radioGroup = el => {
        const group=el.closest('[role=radiogroup],fieldset,[role=group]');
        if (group || el.name) return group;
        for (let box=el.parentElement, depth=0; box && depth<5; box=box.parentElement, depth++) {
            if (box.matches('form,main,body,dialog,[role=dialog]')) break;
            if (box.querySelector('input:not([type=radio],[type=hidden]),textarea,select,button,[role=checkbox]')) break;
            if (box.querySelectorAll('input[type=radio],[role=radio]').length>1) return box;
        }
    };
    const dialog = all(document,'dialog[open],[role=dialog],[role=alertdialog]').at(-1);
    // 隐藏文件框必须有明确的可见入口。只接受原生标签、同区唯一指向或只包裹该文件框的按钮。
    const fileTriggers=new Map(), uploadButtons=new Set();
    const uploadScope=el=>el.form || el.closest('form,[role=form],[role=dialog],dialog,[role=alertdialog]');
    for (const file of elements) {
        if (file.type!=='file' || file.closest('[inert]') || file.parentElement.closest('[hidden],[aria-hidden=true]')) continue;
        const labels=Array.from(file.labels||[]).filter(shown);
        let trigger=labels.length===1 ? labels[0] : null;
        if (!labels.length) {
            const button='button[type=button],[role=button]:not(button)';
            // 部分组件只给图片容器声明键盘焦点，不给文件框本身留出可见面积。
            const box=file.parentElement.closest(button+',div[tabindex="0"],span[tabindex="0"]');
            if (shown(box) && (box.matches(button)||all(box,'img').length===1)
                && box.querySelectorAll(inputs+',button,[role=button]').length===1) {
                trigger=box;
            } else if (file.id && document.querySelectorAll('#'+CSS.escape(file.id)).length===1) {
                const refs=all(document,button).filter(n=>n.getAttribute('aria-controls')===file.id);
                if (refs.length===1) trigger=refs[0];
            }
        }
        if (!trigger || uploadScope(trigger)!==uploadScope(file) || (dialog && !dialog.contains(trigger))) continue;
        fileTriggers.set(file,trigger);
        uploadButtons.add(trigger);
    }
    for (const el of elements) {
        if (uploadButtons.has(el)) continue;
        if (owner && el.form !== owner) continue;
        const role = el.getAttribute('role');
        const native = el.matches('input,select,textarea,button');
        if (!native && el.querySelector(inputs+',button')) continue;
        const radio = el.type==='radio' || role==='radio';
        const check = el.type==='checkbox' || role==='checkbox' || role==='switch';
        const proxy = (radio || check) && el.closest('label,[role=radio],[role=checkbox]');
        const fileTrigger=fileTriggers.get(el);
        if (!shown(el) && !fileTrigger && !(proxy && shown(proxy) && !el.closest('[hidden],[inert]'))) continue;
        if (el.closest('form')?.querySelector('input[type=password]') ||
            el.matches('[autocomplete*=password],[autocomplete=username],[autocomplete=one-time-code]')) continue;
        const label = named(el);
        // 保持原来的查询条件名和表单归属规则，不能把一个页面的预填资料当作本次输入。
        if (['text','search','number','date','datetime-local','range','select-one','textarea'].includes(el.type)) {
            const key = el.getAttribute('aria-label') || labelText(el.labels?.[0]) || label || el.placeholder || el.name;
            if (key && el.tagName==='SELECT') {
                const opt=el.selectedOptions[0];
                fields.push([key, opt?.value ? text(opt) : '']);
                choices.push(key);
            } else if (key) fields.push([key,el.value]);
        }
        if (control || (dialog && !dialog.contains(el))) continue;
        if (!radio && !check && el.matches('button,[role=button],input:is([type=button],[type=submit],[type=reset])')) {
            const name = label || text(el) || el.value;
            if (name) collect({name,type:'button',disabled:flags(el).disabled},el);
            continue;
        }
        if (radio) {
            // 单选项名称是各自的选项，整组标题来自 legend、组标签或同名控件的局部标题。
            const group=radioGroup(el);
            const root=group || el.form || document;
            if (!group && !el.name) continue;
            if (!groups.has(root)) groups.set(root,new Map());
            const map=groups.get(root), key=el.name || '';
            if (!map.has(key)) map.set(key,[]);
            map.get(key).push(el);
            continue;
        }
        const name=label || adjacent(el) || el.placeholder;
        const state=flags(el);
        const scope=scopeOf(el);
        const search=!!(el.closest('[role=search],search') || el.form?.querySelector('input[type=search]'));
        if (check) {
            const checked=el.checked ?? (el.getAttribute('aria-checked')==='true');
            collect({name,type:'checkbox',...state,options:1,selected:+checked,filled:checked,
                ambiguous:!!el.indeterminate || (typeof el.checked!=='boolean' && !el.matches('[aria-checked=true],[aria-checked=false]'))},el);
        } else if (el.type==='file') {
            const title=fileTrigger && (named(fileTrigger)||labelText(fileTrigger)||fileTrigger.querySelector('img')?.alt);
            if (fileTrigger && flags(fileTrigger).disabled) state.disabled=true;
            collect({name:label||title||name||el.name,type:'file',...state,filled:!!el.files.length},el);
        } else if (el.tagName==='SELECT') {
            const active=[...el.selectedOptions].filter(o=>o.value!=='');
            collect({name,type:'select',scope,search,...state,filled:!!active.length,selected:active.length,
                options:[...el.options].filter(o=>o.value!=='').length,values:active.map(text)},el);
        } else if (role==='textbox' || el.isContentEditable || ['text','search','email','tel','number','date','datetime-local','textarea'].includes(el.type)) {
            // 展示、规划、定位和重读共用这里的语义类型。只对文本输入推断日期，避免把“生日祝福”当日期。
            const heading=(name || '').replace(/(?<=[一-鿿])\s+(?=[一-鿿])/gu,'').replace(/[ *＊：:]+$/gu,'');
            const calendar=el.matches('[type=date],[type=datetime-local]') || (el.type || 'text')==='text' && (
                el.matches('[autocomplete=bday]')
                || !!el.closest('[class*=datepicker i],[class*=date-picker i],[class*=date-editor i]')
                || /日期|yyyy[-/.年]mm/i.test(el.placeholder || '')
                || /(?:日期|生日|出生年月日|\b(?:date|dob|birthday|birthdate|date of birth))\s*(?:[（(][^（）()]{1,24}[）)])?$/iu.test(heading));
            const value=el.value ?? text(el);
            collect({name,type:calendar?'date':(el.type || 'text'),scope,search,...state,filled:!!value.trim(),value},el);
        }
    }
    for (const [root,map] of groups) for (const list of map.values()) {
        const grouped=root!==document && !root.matches('form');
        let box=list[0];
        while (box.parentElement && !list.every(el=>box.contains(el))) box=box.parentElement;
        const title=grouped && (named(root) || labelText(root.querySelector(':scope > legend')));
        const local=box!==root && (grouped || !box.querySelector('input:not([type=radio]),textarea,select'));
        const name=title || (local && adjacent(box)) || (grouped && adjacent(root))
            || adjacent(list[0].closest('label') || list[0]);
        const state=grouped ? flags(root) : {};
        const selected=list.filter(el=>el.checked ?? (el.getAttribute('aria-checked')==='true')).length;
        const states=list.map(flags);
        collect({name,type:'radio',scope:scopeOf(list[0]),filled:selected>0,options:list.length,selected,
            disabled:!!state.disabled || states.every(s=>s.disabled), readonly:!!state.readonly || states.every(s=>s.readonly),
            required:!!state.required || states.some(s=>s.required),invalid:!!state.invalid || states.some(s=>s.invalid),
            ambiguous:list.some(el=>!el.matches('input,[aria-checked=true],[aria-checked=false]'))},...list);
    }
"""


def _date_layout(value):
    """解析年月日布局及可选时间，供日历校验和合成输入一致使用。"""
    value = re.sub(r"^(\d{4})年(\d{1,2})月(\d{1,2})日", r"\1-\2-\3", value.strip())
    return re.fullmatch(r"(\d{4})([-/.])(\d{1,2})\2(\d{1,2})(?:([ T])\d{2}:\d{2}(:\d{2})?)?", value)


def date_sample(day, template):
    """只沿用回填日期的分隔符和位宽，年月日与可选时间均使用合成值。"""
    layout = _date_layout(template)
    if not layout:
        return day.isoformat()
    month = str(day.month).zfill(len(layout[3]))
    number = str(day.day).zfill(len(layout[4]))
    if "年" in template:
        text = f"{day.year:04}年{month}月{number}日"
    else:
        text = layout[2].join([f"{day.year:04}", month, number])
    if layout[5]:
        text += layout[5] + ("12:00:00" if layout[6] else "12:00")
    return text


def _date_valid(value):
    """仅按可辨识的年月日格式校验实际日历日期，空值和格式不明确时不猜测。"""
    match = _date_layout(value)
    if not match:
        return None
    try:
        date(*map(int, match.group(1, 3, 4)))
    except ValueError:
        return False
    return True


def control_label(value):
    """将控件的全角标点和排版空白统一成计划、实时重读及回查都可用的标签。"""
    return re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", value.strip(" *＊：:"))


def display_type(kind):
    """展示仅承诺输入框可见。原生邮件、电话等类型仍供执行器生成合适的样本。"""
    return "text" if kind in ("tel", "email", "search") else kind


def describe_controls(items, clean):
    """只输出已脱敏的标签与状态。重复名称不能靠 DOM 顺序选定，留给执行端报告歧义。"""
    result = {}
    for item in items:
        name = control_label(clean(item.get("name") or ""))
        if not name or "〔" in name or len(name) > 80:
            continue
        if name in result:
            result[name]["ambiguous"] = True
            continue
        if len(result) >= 60:
            continue
        status = {key: item[key] for key in ("type", "disabled", "readonly", "required", "invalid",
                                             "filled", "options", "selected") if key in item}
        status["ambiguous"] = item.get("ambiguous", False)
        status["type"] = display_type(item["type"])
        if item["type"] == "date" and "value" in item:
            status["date_valid"] = _date_valid(item["value"])
        result[name] = status
    return result
