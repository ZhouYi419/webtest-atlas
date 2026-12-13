"""在可见网页中观察本人验证及其退出，只向浏览器任务返回是否仍在等待。"""

from .browser_controls import PANEL_METHOD

# 查同一个交互层上的真实登录方式。扫码面板可能在 iframe，方式切换仍由外层宿主提供。
_SWITCHABLE = r"""surface => {
    const ordinary = /^(?:切换(?:至|到)?|使用|改用|用)?\s*(?:(?:账[号户](?:密码)?|密码|(?:短信|手机|邮箱)?验证码)(?:登[录陆])?|(?:sign in|log in) with (?:a |an )?(?:password|code)|password(?: login)?|(?:sms|email) code)$/i;
    return Array.from(surface.querySelectorAll('button,a[href],[role=tab],[role=button],label,summary')).some(el =>
        !el.closest('[inert],[aria-hidden=true],:disabled,[aria-disabled=true]') && el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})
        && el.getClientRects().length && ((PANEL_METHOD)(el) ||
            ordinary.test((el.getAttribute('aria-label') || el.title || el.innerText || '').trim())));
}""".replace("PANEL_METHOD", PANEL_METHOD)

FRAME_DESCRIPTION = r"""el => {
    const dialog = el.closest('dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]');
    return {name: [el.title, el.getAttribute('aria-label')].join(' ').trim(), modal:!!dialog,
        switchable:(CHOICE)(dialog || el.getRootNode())};
}""".replace("CHOICE", _SWITCHABLE)

# 同一个判定函数用于自动发现和核对模型指出的区域。页面文字和图像内容留在原文档内。
_CHECK_REGION = r"""(scope, frame, nominated = false) => {
    const frameName = frame.name;
    const shown = el => el && !el.closest('[inert],[aria-hidden=true],pre,code,template') &&
        el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        Array.from(el.getClientRects()).some(rect => rect.width > 0 && rect.height > 0);
    if (!shown(scope)) return false;
    const context = /(?:人机|安全|行为|登录|登陆|身份|滑块|滑动|图形|图片|点选|拼图)(?:验证|校验|核验|检查)|(?:human|security|identity|slider|puzzle|image) (?:verification|check|challenge|captcha)|\bcaptcha\b/i;
    const dedicated = /^(?:(?:人机|安全|行为|身份|滑块|滑动|登录|点选|拼图|图形)验证|(?:human|security|identity|slider|puzzle) (?:verification|check)|captcha)$/i.test(document.title.trim());
    const namedBy = el => [el.getAttribute('aria-label'), el.title, ...(el.getAttribute('aria-labelledby') || '')
        .split(/\s+/).filter(Boolean).map(id => el.getRootNode().getElementById?.(id)).filter(shown).map(node => node.innerText)].filter(Boolean).join(' ');
    const completed = /^(?:(?:已)?(?:校验|验证|认证|核验|确认)(?:已)?(?:成功|通过|完成)|(?:二维码|验证请求)(?:已)?(?:过期|失效)(?:[，,。].*)?|(?:verification|security check|identity check) (?:succeeded|complete[d]?|passed))[.!！。 ]*$/i;
    const ask = /^(?:请(?:您|先|本人|按|使用|用|通过|在|完成|选择|打开|点击|将|把|核对|确认|进行|认证|验证)?|按住|拖动|滑动|依次|选择|选出|点击|向[左右]|等待|正在等待|please\b|select\b|click\b|drag\b|slide\b|press\b|tap\b|scan\b|confirm\b|approve\b|use\b|open\b|verify\b|waiting\b)/i;
    const human = /^(?:我(?:是人类|不是(?:一个)?机器人)|(?:i(?:'m| am) (?:a human|not a robot)|verify (?:that )?you(?:'re| are) human))[.!！。 ]*$/i;
    const slider = /^(?:请(?:先)?(?:按住)?|按住)?(?:向[左右]|往[左右])?(?:拖动|拖拽|移动|滑动|拖移|将|把|按住).{0,28}(?:滑块|滑动条|拼图).{0,24}(?:校验|验证|拼图|拼合)|^(?:请(?:先)?)?(?:(?:完成|通过)(?:下方|本次)?(?:滑块|拼图)|向右滑动(?:以|进行|完成)?)验证|^(?:please )?(?:drag|slide|move)\b.{0,65}\b(?:verify|verification|puzzle)\b/i;
    const confirmDevice = /(?:请|等待|正在等待).{0,24}(?:手机|设备|认证器|验证器|安全密钥|通行密钥).{0,24}(?:批准|授权|确认|核验|验证|登录请求)|(?:请|等待).{0,18}(?:批准|确认).{0,16}(?:登录请求|身份验证请求)|(?:approve|confirm).{0,40}(?:on|using) (?:your |the )?(?:phone|device|authenticator)|(?:waiting for|check your).{0,35}(?:device approval|sign.in approval|approval on)/i;
    const scan = /(?:请|使用|用|打开).{0,20}(?:扫描|扫一扫|扫码).{0,18}(?:二维码|确认登录|登录|验证)|(?:扫描|扫码).{0,16}(?:确认登录|验证身份)|scan (?:this|the|your) qr code.{0,25}(?:sign in|log in|verify)|scan (?:this|the) qr code with/i;
    const controls = 'canvas,svg,img,[role=img],[role=slider],input[type=range],[draggable=true],input:not([type=hidden]),button,[role=button],[role=checkbox]';
    const available = sel => Array.from(scope.querySelectorAll(sel)).some(el => shown(el) && !el.matches(':disabled,[aria-disabled=true]'));
    const label = namedBy(scope);
    const region = 'dialog,[role=dialog],[role=alertdialog],form,fieldset,section,article,aside,[role=group],[role=region],[role=tabpanel],main';
    const headline = Array.from(scope.querySelectorAll('h1,h2,h3,legend,[role=heading]')).filter(el =>
        shown(el) && (!el.closest(region) || el.closest(region) === scope || el.parentElement === scope)).map(el => el.innerText).join(' ');
    const frameContext = context.test(frameName);
    const localContext = context.test(label + ' ' + headline) || /captcha/i.test(scope.id + ' ' + scope.className);
    const hasContext = localContext || dedicated || frameContext;
    const text = scope.innerText || '';
    // 图形输入字段常只有 placeholder，同一局部区域的验证码图案可说明用途。
    const graphicField = scope.querySelector('input') && available('img,canvas,[role=img]') && Array.from(scope.querySelectorAll('input')).some(el =>
        shown(el) && !el.disabled && !el.readOnly && /图形验证码|图片验证码|图像验证码|image captcha/i.test([el.placeholder,namedBy(el)].join(' ')));
    // 快速排除无验证线索的大量业务容器；仅有客服帮助或登录方式入口不会构成正在等待。
    if (!hasContext && !graphicField && ![slider, confirmDevice, scan, human].some(pattern =>
            [label, ...text.split(/\r?\n/)].some(line => pattern.test(line.trim())))) return false;
    const method = 'button,a,[role=tab],[role=button],option,[role=option]';
    const lines = [scope.matches(method) ? '' : label.trim()];
    const walker = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
        const node = walker.currentNode, el = node.parentElement;
        if (shown(el) && !el.closest('script,style,noscript') && !el.closest(method)) {
            const line = node.textContent.trim();
            if (line) lines.push(line);
        }
    }
    if (lines.some(line => completed.test(line))) return false;
    if (graphicField) return true;
    // 未选的认证方式、业务按钮和静态帮助不能因含“扫码登录”等短词而暂停原任务。
    if (lines.some(line => slider.test(line) || confirmDevice.test(line) && !scan.test(line))) return true;
    if (lines.some(line => human.test(line)) && available('input[type=checkbox]:not(:checked),[role=checkbox]:not([aria-checked=true])')) return true;
    if (lines.some(line => scan.test(line)) && available('img,canvas,svg,[role=img]') &&
        (hasContext || /登录|登陆|验证|sign.in|log.in|verify/i.test(lines.join(' ') + ' ' + document.title))) {
        // 默认展开二维码的登录页仍可切到密码或短信；独立强制弹层只看层内可选方式。
        const modal = scope.closest('dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]');
        const switchable = !modal && frame.switchable || (CHOICE)(modal || scope.getRootNode());
        return !switchable || nominated && !frame.otherMethodSelected;
    }
    if (!hasContext) return false;
    // 未知验证方式只要求“正在让人执行”且有局部验证语义，完全不依赖图片题材或供应商名称。
    const sms = /(?:短信|手机|邮箱|邮件)(?:验证码|动态码)|(?:sms|e-?mail|one.time) code|(?:输入|填写|发送|获取|收取).{0,10}(?:验证码|手机号|手机号码|邮箱|密码|账号)|验证码.{0,10}(?:手机|邮箱|短信)/i;
    if (lines.some(line => ask.test(line) && !sms.test(line)) &&
        (nominated || available(controls) || scope.matches('dialog,[role=dialog],[role=alertdialog],[role=status],[aria-modal=true]'))) return true;
    // 明确标为验证的内嵌页有时只绘制交互画面；只观察是否显示，绝不读取其中像素。
    return frameContext && scope === document.body && available('canvas,[draggable=true],[role=slider],input[type=range]') &&
        (/(?:滑块|滑动|拼图|点选|图形|图片)|(?:slider|puzzle|image|captcha)/i.test(frameName));
}""".replace("CHOICE", _SWITCHABLE)

# HTML、开放的 Shadow DOM 和独立验证框共用同一证据规则。
FIND_VERIFICATION = r"""frame => {
    const check = CHECK;
    const selectors = 'dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true],form,[role=alert],[role=status],[role=group],[role=region],[role=tabpanel],fieldset,section,main,[class*=captcha i],[id*=captcha i],[class*=verify i],[class*=verification i],[aria-label],[aria-labelledby]';
    const roots = [document];
    for (const root of roots) {
        const scopes = new Set(root.querySelectorAll(selectors));
        for (const el of root.querySelectorAll('h1,h2,h3,[role=heading],[role=slider],input[type=range]'))
            if (el.parentElement && el.parentElement !== document.body) scopes.add(el.parentElement);
        if (root === document) {
            // 许多设备确认页直接在 body 下呈现提示和二维码，没有命名对话框或表单。
            if (frame.name.trim() || /^(?:(?:人机|安全|行为|身份|滑块|滑动|登录|点选|拼图|图形)验证|(?:human|security|identity|slider|puzzle) (?:verification|check)|captcha)$/i.test(document.title.trim())
                || document.body?.querySelector(':scope > p,:scope > h1,:scope > h2') && !document.querySelector('article,aside')) scopes.add(document.body);
        }
        for (const scope of scopes) if (scope && check(scope, frame)) return true;
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot && el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) roots.push(el.shadowRoot);
    }
    return false;
}""".replace("CHECK", _CHECK_REGION)

# 每次仅核对模型点名的真实元素。绑定短提示，避免把整个页面或长期存在的业务按钮当作恢复条件。
BIND_VERIFICATION = r"""(el, [frame, expected]) => {
    const check = CHECK;
    if (el.matches('html,body,form,main,input,button,a,[role=button],[role=tab],textarea,select')) return null;
    const prompt = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('alt') || '').trim();
    if (!el.isConnected || el.closest('[inert],[aria-hidden=true],pre,code') || !prompt || prompt.length > 280 ||
        expected && prompt !== expected || !el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) || !el.getClientRects().length) return null;
    if (!/请|本人|确认|验证|核验|设备|认证器|安全密钥|please|verify|approval|confirm|authenticat/i.test(prompt)) return null;
    for (let scope = el; scope && !scope.matches('body,html'); scope = scope.parentElement) {
        if ((scope.innerText || '').length > 1200) break;
        if (check(scope, frame, true)) return prompt;
        if (scope.matches('form,dialog,main,[role=dialog]')) break;
    }
    return null;
}""".replace("CHECK", _CHECK_REGION)
