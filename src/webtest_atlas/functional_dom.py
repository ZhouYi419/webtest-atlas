"""只在持有原页面的浏览器进程内，把表单描述绑定到重新取得的真实控件。"""

import hashlib
import json
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error

from .agent_transport import ControlDenied
from .auth_receivers import origin, private_pair
from .browser_controls import FORM_NATIVE
from .form_controls import FORM_CONTROLS, control_label
from .query_knowledge import public_text

# 只从真实控件取得当前值、候选项及限制。每次操作前以相同规则重找节点，不接受上游传选择器。
_SNAPSHOT = r"""wanted => {
    const captureNodes=true,control=null,owner=null,fields=[],choices=[];
    const shown = el => el && el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})
        && !el.closest('[inert],[aria-hidden=true]') && el.getClientRects().length;
    const text = el => (el?.innerText || '').trim().replace(/\s+/g,' ');
    const all = (root,sel) => Array.from(root.querySelectorAll(sel)).filter(shown);
""" + FORM_CONTROLS + FORM_NATIVE + r"""
    const areas=[...forms.keys()];
    const key = name => (name||'').replace(/^[ *＊：:]+|[ *＊：:]+$/gu,'').replace(/(?<=[一-鿿])\s+(?=[一-鿿])/gu,'');
    // 组件常把提交字段放在字段容器上。容器有其他输入项时不猜归属，保留原生标识并由请求层复核。
    const binding = el => {
        if (el.name || el.dataset.field || el.dataset.name) return el.name || el.dataset.field || el.dataset.name;
        const field=el.closest('[data-field],[data-prop],[prop],[data-bind]');
        if (field && !field.matches('form,[role=form]')) {
            const nested=[...field.querySelectorAll(inputs)];
            if (field===el || nested.length===1 || el.type==='radio' && nested.every(n=>n.type==='radio')) {
                const key=field.dataset.field || field.dataset.prop || field.getAttribute('prop') || field.dataset.bind;
                if (key && /^[a-z_][\w-]{0,79}$/i.test(key)) return key;
            }
        }
        return el.id || '';
    };
    // 单选组件可能只给容器保留字段标识。只有容器内全部输入正好是本组节点时才能共用。
    const controlBinding = c => {
        const el=c.nodes[0];
        if (c.type!=='radio' || el.name || el.dataset.field || el.dataset.name) return binding(el);
        const box=radioGroup(el);
        if (box?.id && /^[a-z_][\w-]{0,79}$/i.test(box.id) &&
                document.querySelectorAll('#'+CSS.escape(box.id)).length===1) {
            const children=[...box.querySelectorAll(inputs)];
            if (children.length===c.nodes.length && children.length>1 &&
                    children.every((n,i)=>n===c.nodes[i] && !n.name && !n.dataset.field && !n.dataset.name)) {
                const explicit=children.map(n=>binding(n)).filter((s,i)=>s && s!==children[i].id);
                if (explicit.length) return explicit.every(s=>s===explicit[0]) ? explicit[0] : '';
                return box.id;
            }
        }
        return binding(el);
    };
    if (wanted) {
        const found=controls.filter(c=>c.scope===wanted.scope && key(c.name)===wanted.label && c.type===wanted.type);
        if(found.length!==1)return null;
        const node=found[0].nodes[wanted.option];
        if(!node || node.name!==undefined && node.name!==wanted.name
            || controlBinding(found[0])!==wanted.binding)return null;
        return node;
    }
    const result=[];
    // 弹窗里有且仅有一个编辑表单时，接纳同一弹窗内独立布置的唯一上传项。
    // 保留控件的原始 scope，操作前仍通过原位置重新核对文件框。
    const dialogForms=dialog?.querySelectorAll('form,[role=form]')||[];
    const editor=dialogForms.length===1 ? dialogForms[0] : null;
    const outside=editor ? controls.filter(c=>c.type!=='button' && areas[c.scope]===dialog) : [];
    const externalFile=outside.length===1 && outside[0].type==='file'
        && !outside[0].nodes[0].closest('[form],[data-autosave]')
        && !editor.querySelector('input[type=file]') ? outside[0] : null;
    for(const [index,area] of areas.entries()){
        const entries=controls.filter(c=>c===externalFile ? area===editor : c.scope===index);
        if(!entries.some(c=>c.type!=='button'))continue;
        const root=area===document?(dialog||document.body):area;
        const form=area instanceof HTMLFormElement ? area : null;
        if (root.querySelector('input[type=password],input[autocomplete=one-time-code]'))continue;
        const buttonOwner=form&&dialog&&dialog.contains(form)&&dialog.querySelectorAll('form').length===1;
        if(buttonOwner) for (const c of controls) {
            if(c.type==='button'&&c.scope!==index&&dialog.contains(c.nodes[0])&&!c.nodes[0].form)entries.push(c);
        }
        const ids={},hidden={};
        // 隐藏业务主键只用于原对象比对。口令、令牌、任意隐藏值都不进入计划。
        const idName=/^(?:(?:[a-z][\w-]*)?(?:id|uuid|_key|_no)|pk|sku)$/i;
        for(const el of root.querySelectorAll('input[type=hidden][name]')){
            if(idName.test(el.name)&&!/(?:csrf|token|session|auth)/i.test(el.name))ids[el.name]=el.value;
            else if(/csrf|xsrf|requestverification/i.test(el.name))hidden[el.name]=el.value;
        }
        for(const [k,v] of Object.entries(root.dataset))if(idName.test(k)&&!/(?:csrf|token|session|auth)/i.test(k))ids[k]=v;
        const version=root.dataset.version||root.querySelector('input[type=hidden][name=version i]')?.value||'';
        const desc=[];
        for (const {nodes,...c} of entries){
            const el=nodes[0];
            const item={label:key(c.name),type:c.type,scope:c.scope,name:el.name||'',id:el.id||'',native:el.type||'',
                binding:controlBinding({type:c.type,nodes}),
                disabled:!!c.disabled,readonly:!!c.readonly,ambiguous:!!c.ambiguous,required:!!c.required,
                invalid:!!c.invalid,search:!!c.search, min:el.min||'',max:el.max||'',step:el.step||'',
                minLength:el.minLength??-1,maxLength:el.maxLength??-1,pattern:el.pattern||'',
                multiple:!!el.multiple,accept:el.accept||'',maxBytes:el.dataset.maxSize||el.dataset.maxBytes||'',
                maxWidth:el.dataset.maxWidth||'',maxHeight:el.dataset.maxHeight||'',value:c.value??''};
            if (c.type==='button'){
                item.action=el.hasAttribute('formaction')?el.formAction:'';
                item.method=el.hasAttribute('formmethod')?el.formMethod:'';
                item.hasLink=!!el.closest('a[href]');
            }else if(c.type==='radio'){
                item.choices=nodes.map(n=>({value:n.value||named(n)||text(n),disabled:flags(n).disabled}));
                item.value=nodes.filter(n=>n.checked??n.getAttribute('aria-checked')==='true').map(n=>n.value||named(n)||text(n));
            }else if(c.type==='checkbox'){
                item.value=c.selected===1;
                item.checkValue=el.value||'on';
            }else if(c.type==='select'){
                item.choices=[...el.options].map(n=>({value:n.value,disabled:n.matches(':disabled')}));
                item.value=[...el.selectedOptions].map(n=>n.value);
            }else if(c.type==='file'){
                // 优先限定在上传入口内。外置预览只能取自同一文件组或单独的文件表单，避免误用站点图标。
                const trigger=fileTriggers.get(el);
                const group=el.closest('fieldset,[role=group],label');
                const dedicated=root.matches('form,[role=form]') && root.querySelectorAll(inputs).length===1;
                const local=trigger?.contains(el) ? trigger : group|| (dedicated ? root : el);
                const images=all(local,'img').filter(n=>n.currentSrc||n.src);
                const files=all(local,'a[download][href]').filter(n=>n.download);
                // 原件不明仍展示对应上传用例，由备份检查给出无法恢复的阻塞原因。
                const unique=images.length+files.length===1 && local.querySelectorAll('input[type=file]').length===1;
                const link=unique && files[0];
                const preview=unique && images[0];
                item.value=preview?.currentSrc||preview?.src||link?.href||'';
                item.download=link?.download||'';
                item.preview=!!preview;
                item.strictType=el.hasAttribute('data-strict-type')&&el.dataset.strictType!=='false';
                item.ambiguous=!!el.files.length;
                item.width=preview?.naturalWidth||0;item.height=preview?.naturalHeight||0;
            }
            // 详情、列表行或外层摘要须明确标记相同对象和字段。仅以文本相等不能证明是关联展示。
            if(item.binding && ['text','textarea','number','date'].includes(item.type)){
                const keys=Object.keys(ids);
                const linked=all(document,'[data-field],[data-bind],output[for]').filter(n=>{
                    if(n===el||n.childElementCount||n.matches('input,textarea,select'))return false;
                    if(n.tagName==='OUTPUT'&&el.id&&n.getAttribute('for')===el.id&&document.getElementById(el.id)===el)return true;
                    if(!keys.length||(n.dataset.field||n.dataset.bind)!==item.binding)return false;
                    for(let p=n;p&&p!==document.body;p=p.parentElement){
                        if(keys.some(k=>Object.hasOwn(p.dataset,k)))return keys.every(k=>p.dataset[k]===ids[k]);
                    }
                    return false;
                });
                if(linked.length===1 && text(linked[0]).length<=4096)item.mirror=text(linked[0]);
            }
            desc.push(item);
        }
        const busy=entries.some(c=>c.nodes.some(n=>n.closest('[aria-busy=true]')))
            || (root!==document.body && all(root,'progress:not([value]),[aria-busy=true]').length>0);
        const declared=form && formSubmission(form);
        result.push({index,ids,hidden,version,busy,form:form && formValue(form,'id') ||root.getAttribute('aria-label')||'',
            action:form?.getAttribute('action')?declared.action:'',method:declared?.method||'',
            heading:text(root.querySelector('legend,h1,h2,[role=heading]')).slice(0,80),
            autosave:root.hasAttribute('data-autosave')||root.querySelector('[data-autosave]')!==null,
            controls:desc});
    }
    return result;
}"""

# 不将认证、安全设置或高影响操作混入一个可恢复的普通编辑批次。
_RESTRICTED = re.compile(
    r"密码|口令|密钥|验证码|令牌|支付|付款|转账|充值|提现|审批|删除|注销|发布|下单|发货|退款|绑定手机|权限|"
    r"password|passcode|captcha|authorization|secret|token|otp|checkout|payment|transfer|withdraw|"
    r"publish|delete|remove|resetpassword|purchase|approve|billing|signout|logout|permission", re.I)
_SAVE = re.compile(r"^(?:(?:确认|立即)?(?:保存|提交|应用|更新)(?:修改|更改|设置|资料|变更|编辑|更动)?|确定|确认|"
                   r"save(?:changes)?|submit|apply|update|confirm|done|ok)$", re.I)
_CANCEL = re.compile(r"^(?:取消(?:编辑|修改)?|放弃(?:编辑|修改)?|关闭|cancel|discard(?:changes)?|close)$", re.I)
_SEND = re.compile(r"^(?:发送(?:消息)?|提问|send(?:message)?|ask)$", re.I)
_CROP = re.compile(r"^(?:确认裁剪|完成裁剪|裁剪|应用裁剪|crop|applycrop)$", re.I)


def restricted(value):
    """对页面真实语义和路由做同一类高影响操作过滤，排除通过排版空格拆开的名称。"""
    return bool(_RESTRICTED.search("".join(value.split())))


def forms(page):
    """返回当前表单的私有快照，限制控件数和同名歧义，保留独立表单的边界。"""
    result = []
    for group in page.evaluate(_SNAPSHOT, None):
        controls = group.pop("controls")
        if len(controls) > 100:
            continue
        items = {}
        for entry in controls:
            key = entry["label"]
            if not key or len(key) > 80:
                continue
            if key in items:
                items[key]["ambiguous"] = True
            else:
                items[key] = entry
        group.update(controls=items, url=page.url)
        result.append(group)
    return result


def wait_for_controls(page, saved, *, timeout, cleared):
    """每次独立读回均等原有输入框异步回填。主动清空的反例允许空值，开关和文件另按实际状态检查。"""
    required = [[name, item["type"], name != cleared and bool(item["value"])
                 and item["type"] not in {"checkbox", "file"} and not item["multiple"]]
                for name, item in saved["controls"].items() if item["type"] != "button"]
    page.wait_for_function("([form,required]) => (" + _SNAPSHOT + """)(null).some(g =>
        g.form===form && !g.busy && required.every(([name,type,filled])=>g.controls.some(c=>
          c.label===name && c.type===type && (!filled || (Array.isArray(c.value) ? c.value.length : c.value)))))""",
        arg=[saved["form"], required], timeout=timeout, polling=100).dispose()


def button(group, purpose, requested=""):
    """仅选唯一且无歧义的按钮，提交与上传裁剪都不能改用链接或高影响动作。"""
    pattern = {"save": _SAVE, "cancel": _CANCEL, "send": _SEND, "crop": _CROP}[purpose]
    candidates = [c for c in group["controls"].values() if c["type"] == "button" and not c["ambiguous"]
                  and not c["hasLink"] and pattern.fullmatch("".join(c["label"].split()))
                  and (not requested or c["label"] == requested)]
    return candidates[0] if len(candidates) == 1 else None


def inspect_group(worker, spec):
    """按用户范围和真实字段选择唯一编辑区域。保留未公开原值以供恢复，不能根据模型猜测对象。"""
    page = worker._active()
    if (page != worker.observed_page or worker.tab_recovery or worker.unfinished_action
            or worker._human_verification(page) or origin(page.url) != origin(worker.entry_url)):
        raise ControlDenied("测试页面变化、跨来源或仍在处理中，请回到原站点重新核实。")
    requested = set(spec["fields"])
    candidates = []
    for group in forms(page):
        items = group["controls"]
        if requested and not requested.issubset(items):
            continue
        if spec.get("submit") and spec["submit"] not in items:
            continue
        if not any(c["type"] != "button" and not c["search"] for c in items.values()):
            continue
        candidates.append(group)
    if len(candidates) != 1:
        raise ControlDenied("未定位到唯一业务表单，请用 fields 指定当前编辑区的可见字段标签，或保留未覆盖项。")
    group = candidates[0]
    purpose = "send" if spec["conversation"] else "save"
    submit = button(group, purpose, spec.get("submit", ""))
    target = (submit and submit["action"]) or group["action"]
    if submit and submit["method"]:
        group["method"] = submit["method"]
    # 这里仅识别可进一步核对的异源候选。完整地址、接口主键与本机卡须在写入前分别核实。
    external = target and origin(target) != origin(page.url)
    if restricted(urlsplit(target).path) or external and (
            spec["conversation"] or not submit or group["method"] != "post"
            or not private_pair(origin(page.url), origin(target))
            or any(c["type"] == "file" for c in group["controls"].values())):
        raise ControlDenied("提交地址超出当前站点或包含高影响操作，未尝试输入。")
    # 标记有密码、不可绑定字段或过大原件的场景。恢复材料绝不截断后继续写。
    for label, c in group["controls"].items():
        if c["type"] == "button" and restricted(label) and (not submit or c != submit):
            continue
        if (public_text(worker._text(label)) != label or control_label(label) != label
                or restricted(label) or restricted(c["binding"]) or restricted(c["name"]) or restricted(c["id"])
                or len(str(c["value"])) > 2_000_000):
            raise ControlDenied("页面包含敏感或不可安全备份的字段，保留只读检查。")
    group.update(tab=worker.tab, target=target, submit=submit["label"] if submit else "")
    return group


def element(page, item, option=0):
    """操作前按组、标签、类型和原生名称核对同一控件，绝不把过期序号指向另一元素。"""
    node = page.evaluate_handle(_SNAPSHOT, {**{k: item[k] for k in ("label", "scope", "type", "name", "binding")},
                                            "option": option})
    if node.as_element() is None:
        node.dispose()
        raise ControlDenied("当前控件已变化，未操作替代控件。")
    return node.as_element()


def same_object(first, current):
    """校验对象和提交目标，版本改动另由恢复步骤处理。"""
    return all(first.get(k) == current.get(k) for k in ("tab", "url", "ids", "form", "target", "method", "submit"))


def identity(page, group=None, *, navigating=False, compare_cache=None, storage_parts=None):
    """比对页面及数据接口身份。原文档续等时可收集逐项指纹，只在本次重进内核对已出现的存储项。"""
    def digest(pairs):
        """排序后计算指纹，保持同一窗口内的只读比对，不保留凭据原值。"""
        return hashlib.sha256(json.dumps(sorted(map(tuple, pairs))).encode()).hexdigest()

    try:
        # 前端与数据服务可以使用不同域名，Cookie 也可能只对接口路径生效。
        urls = {page.url}
        if group:
            urls.update(url for url in (group.get("target"), group.get("record", {}).get("url")) if url)
        parts = [(r["name"], r["domain"], r["path"], r["value"]) for r in page.context.cookies(list(urls))
                 if not re.search(r"xsrf|csrf|nonce|^_ga", r["name"], re.I)]
        result = {"cookies": digest(parts)}
        if navigating:
            return result
        entries = page.evaluate(r"""() => [localStorage,sessionStorage].flatMap((storage,index)=>
          Object.keys(storage).filter(s=>/auth|credential|access.?token|login|account|user.?id/i.test(s))
            .map(k=>[index,k,storage.getItem(k)]))""")
        result["storage"] = digest(entries)
        if storage_parts is not None:
            storage_parts.update(digest([entry]) for entry in entries)
        if compare_cache:
            compare_cache(entries)
            result["compared"] = digest(entries)
        return result
    except Error as exc:
        raise ControlDenied("页面身份状态无法核实，未操作该对象。") from exc


def read_again(worker, spec, baseline):
    """重新识别同一对象，并用原来已核实的页面与接口范围检查身份。"""
    try:
        group = inspect_group(worker, spec)
    except Error as exc:
        raise ControlDenied("当前页面未就绪或对象已切换，请核实原记录。") from exc
    if not same_object(baseline, group):
        raise ControlDenied("原业务对象、页面或接收方已变化，未向新对象提交。")
    if "identity" in baseline and identity(worker._active(), baseline) != baseline["identity"]:
        raise ControlDenied("输入期间登录身份已变化，未对新身份继续操作。")
    return group
