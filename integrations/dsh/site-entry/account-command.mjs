// 私有指令只输出重新组装的站点、明确方式和本机引用。原始文字不会写入 DSH 消息或草稿。
export function parseAccountCommand(value) {
  if (typeof value !== 'string' || value.length > 2000) return null
  const command = value.trim().replace(/^[\s]*(?:请帮我|请|帮我|麻烦)\s*/u,'').replace(/[。！!]+$/u,'')
  const matches = [...command.matchAll(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,63}|(?<![A-Z\d])(?:\+\d[\d -]{6,19}\d|1[3-9]\d{9})(?![A-Z\d])/giu)]
  if (matches.length !== 1) return null
  const identifier = matches[0][0]
  const cleaned = command.replace(identifier,'●')
  // 两种常用顺序均可，余下文字只接受一个明确的站名或 HTTP 网址及可选环境。
  const identity = '(?:用|使用|以)\\s*(?:手机号(?:码)?|邮箱|账号)?\\s*●\\s*(?:的)?\\s*'
  const mode = '(短信验证码|邮箱验证码|验证码|账号密码|密码)?(?:方式)?'
  const forward = cleaned.match(new RegExp('^' + identity + mode + '\\s*登[录陆]\\s*(.*)$','u'))
  const reverse = cleaned.match(new RegExp('^登[录陆]\\s*(.+?)[，,\\s]+' + identity + mode + '(?:登[录陆])?$','u'))
  if (!forward && !reverse) return null
  const method = forward ? forward[1] : reverse[2]
  const targetText = (forward ? forward[2] : reverse[1]).trim()
  const targetParts = targetText.split(/\s*[，,]\s*/u)
  let [target, environment] = targetParts
  if (targetParts.length > 2 || (environment && !/^[\p{L}\p{N}_ -]{1,35}环境$/u.test(environment))) return null
  if (/^https?:\/\//iu.test(target)) {
    try {
      const url = new URL(target)
      if (url.username || url.password || /[\s\\<>]/u.test(target)) return null
    } catch { return null }
    // 可访问地址本身会进入普通工具；含秘密的 URL 或附加口令不能伪装成公开目标。
    if (/[?&#](?:password|passwd|secret|token|key|otp|code)=/iu.test(target)) return null
  } else if (target && (!/^[\p{L}\p{N}_][\p{L}\p{N}_. -]{0,62}$/u.test(target)
      || /密码|口令|验证码|\b(?:password|passwd|secret|token|otp)\b/iu.test(target))) return null
  if (environment && /密码|口令|验证码/iu.test(environment)) return null
  const label = method?.includes('验证码') ? '验证码' : method?.includes('密码') ? '密码' : ''
  const scope = target ? '登录' + target : '登录上次站点'
  return {identifier, commandPrefix:scope + (environment ? '，' + environment : '') + (label ? '，使用' + label + '登录' : '') + '，使用本机身份引用 '}
}

// 凭据只在用户明确提交时解析；带标签但无法拆分的文字留在本机修正。
const identityLabel = '(?:登录账号|用户名|账号|帐号|账户|手机号(?:码)?|邮箱|username|account|email)'
const passwordLabel = '(?:登录密码|密码|口令|password|passwd)'
const secretLead = /(?:密码|口令|账号|帐号|账户|用户名|手机号(?:码)?|邮箱|password|passwd|username|account|email)\s*(?:[:：=]|为|是)|(?:密码|口令|用户名|password|passwd|username)\s+\S|[\w.+%-]+@[\w.-]+\.[a-z]{2,}|(?<!\d)1[3-9]\d{9}(?!\d)|(?:验证码|token|secret|otp)\s*[:：=为是]/iu
const urlToken = /https?:\/\/[^\s，。；、,;“”「」"'<>]+/giu

// 公开范围只取有明确分隔的地址。账号、口令、URL 用户信息和临时参数均不能作为草稿。
export function publicDraftScope(value) {
  const match = /(?:^|[\n，；,;])\s*(?:请(?:帮我)?|帮我)?\s*(?:(?:打开|登录|访问|登记|接入)\s*(?:网址|地址|入口|站点)?\s*|(?:入口|网址|地址)\s*[:：=]\s*)?(https?:\/\/[^\s，。；、,;“”「」"'<>]+)(?=[\s，。；、,;])/iu.exec(value)
  if (!match) return ''
  const address = publicUrl(match[1])
  if (!address || /[?#]/u.test(address)) return ''
  let scope = (match[0].slice(0,-address.length).includes('登录') ? '登录 ' : '') + address
  const following = value.slice(match.index + match[0].length)
  const environment = /^[\s，,；;]+(?:环境\s*[:：=]\s*([\p{L}\p{N}_-]{1,35})|([\p{L}\p{N}_-]{1,35}环境))(?=[\s，。；,;])/u.exec(following)
  if (environment) scope += '，环境：' + (environment[1] || environment[2])
  for (const label of [identityLabel,passwordLabel]) {
    for (const field of value.matchAll(fieldPattern(label))) {
      const privateValue = field.slice(2).find(part => part !== undefined)
      if (privateValue && scope.includes(privateValue)) return ''
    }
  }
  return scope
}

// 只允许浏览器公开指令携带独立的正常网址，含授权参数的地址由用户改为公开入口。
function publicUrl(text) {
  try {
    const url = new URL(text)
    const parameters = [...url.searchParams.keys(), ...new URLSearchParams(url.hash.includes('?') ? url.hash.split('?')[1] : url.hash.slice(1)).keys()]
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password || /[\\\s]/u.test(text)
        || parameters.some(name => /^(?:password|passwd|secret|(?:access|refresh|auth)?[_-]?token|api[_-]?key|key|otp|code|session(?:id)?|sig(?:nature)?|x-amz-(?:signature|credential))$/iu.test(name))) return null
    return text
  } catch { return null }
}

// 读取带标签的凭据值。引号允许密码包含空格与逗号，未闭合的引号会使整条指令保留在本机。
function fieldPattern(label) {
  const value = '“([^”]+)”|「([^」]+)」|"([^"]+)"|\\x27([^\\x27]+)\\x27|([^\\s，,；;。\\x22\\x27“”「」]+)'
  return new RegExp('(?:^|(?<=[\\s，,；;。]))(?:用|使用)?' + label + '(?:\\s*(?:为|是)?\\s*[:：=]\\s*|\\s*[为是]\\s*|\\s+)(' + value + ')', 'giu')
}

// 将混合指令拆成 DPAPI 密封材料和公开目标、环境、业务指令；未识别的尾句必须先由用户修正。
export function prepareComposerText(text) {
  const refuse = {reason:'请分别标明站点、账号和密码。自由业务描述可写成“任务：……”；验证码请填本机验证码卡。'}
  if (typeof text !== 'string' || !text.trim() || text.length > 12000) return refuse
  if ([...text.matchAll(urlToken)].some(match => !publicUrl(match[0]))) return refuse
  const named = parseAccountCommand(text)
  if (named) return named
  const ordinary = text.replace(/(?:账号密码|密码|验证码)(?:方式)?登[录陆]/gu,'登录')
  const suspicious = /(?:密码|口令|验证码|账号|用户名|账户|手机号|邮箱)(?=[A-Za-z\d])|(?:登录|登入|登陆)[\s\S]*?(?:密码|口令)(?![登方])|(?:账号|密码|口令|验证码|username|password|passwd|secret|token|api[_-]?key|otp)["'”\x60]?\s*[:：=]|(?:authorization\s*:\s*)?bearer\s+\S+/iu.test(ordinary)
  if (!suspicious && !secretLead.test(ordinary) && !new RegExp('(?:^|[\\s，,；;。])' + identityLabel + '\\s+\\S','iu').test(ordinary)) {
    return {command:text}
  }
  const fields = {}
  let remainder = text
  for (const [label,key] of [[identityLabel,'identifier'],[passwordLabel,'password']]) {
    const hits = [...remainder.matchAll(fieldPattern(label))]
    if (hits.length > 1) return refuse
    if (hits.length === 1) {
      const hit = hits[0]
      fields[key] = hit.slice(2).find(part => part !== undefined)
      remainder = remainder.slice(0,hit.index) + '，' + remainder.slice(hit.index+hit[0].length)
    }
  }
  if (!fields.identifier || (fields.password && fields.password.length > 2048) || secretLead.test(remainder)) return refuse
  // 用户可显式指定任意公开任务描述，整段保留中文标点，同时禁止从业务描述追加登录目标或夹带其他秘密。
  const task = /(?:^|[\s，,；;。])任务\s*[:：=]\s*([\s\S]+)$/u.exec(remainder)
  if (task) {
    if (task[1].length > 2000 || /https?:\/\/|(?:密码|口令|验证码|账号|用户名|token|secret|password|passwd|otp)["'”]?\s*[:：=为是]/iu.test(task[1])) return refuse
    remainder = remainder.slice(0,task.index)
  }
  const addresses = [...remainder.matchAll(urlToken)]
  if (addresses.length > 1 || (addresses.length && !publicUrl(addresses[0][0]))) return refuse
  if (addresses.length) {
    fields.entry_url = addresses[0][0]
    remainder = remainder.replace(fields.entry_url,'，')
  }
  const publicParts = []
  for (const fragment of remainder.split(/[，,；;。\n]+/u)) {
    const part = fragment.trim().replace(/^(?:请帮我|请|帮我)\s*/u,'')
    if (!part || /^(?:(?:用|使用|登录|登陆|接入|登记|打开|查看|访问|入口|地址|网址|站点|网站|到|的|并|[:：=])\s*)+$/u.test(part)) continue
    const environment = /^(?:环境\s*[:：=]\s*([\p{L}\p{N}_-]{1,30})|([\p{L}\p{N}_-]{1,30})环境)$/u.exec(part)
    if (environment && !fields.environment) {
      const label = environment[1] || part
      fields.environment = /^(?:测试|生产|预发|开发)$/u.test(label) ? label + '环境' : label
      continue
    }
    const site = /^(?:(?:站点|网站|站名)\s*[:：=]\s*|(?:登录|登陆)\s*)([\p{L}\p{N}_.-]{1,63})$/u.exec(part)
    if (site && !fields.site_name) { fields.site_name = site[1]; continue }
    if (/^(?:然后|再|先)?(?:了解|查询|查找|查看|核对|打开|读取|搜索|查|告诉我|给我|列出|汇总|返回|总结|展示|说明)[\p{L}\p{N}_# -]{1,100}$/u.test(part)) {
      publicParts.push(part)
      continue
    }
    return refuse
  }
  if (!fields.entry_url && !fields.site_name) return refuse
  const pieces = ['登录' + (fields.entry_url || fields.site_name)]
  if (fields.entry_url && fields.site_name) pieces.push('站点：' + fields.site_name)
  if (fields.environment) pieces.push('环境：' + fields.environment)
  if (fields.password) pieces.push('使用密码登录')
  if (task) publicParts.push('任务：' + task[1].trim())
  pieces.push(...publicParts,'使用本机身份引用 ')
  const commandPrefix = pieces.join('，')
  if ([fields.identifier,fields.password].some(value => value && commandPrefix.includes(value))) {
    return {reason:'站点或业务描述里重复出现了本次账号或密码。请从公开部分移除后再发送。'}
  }
  return {...fields,commandPrefix}
}
