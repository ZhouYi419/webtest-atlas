// 凭据只在用户明确提交时解析；带标签但无法拆分的文字留在本机修正。
const identityLabel = '(?:登录账号|用户名|账号|帐号|账户|手机号(?:码)?|邮箱|username|account|email)'
const passwordLabel = '(?:登录密码|密码|口令|password|passwd)'
// 中文标签后紧跟字母、数字、常用符号或引号时，值的起点已明确。“账号管理”等普通中文词语仍按原话发送。
const attachedValue = /(?<=\p{Script=Han})(?=[A-Za-z0-9_@#$%&*+“「"'-])/u.source
const attachedField = new RegExp('(?:' + identityLabel + '|' + passwordLabel + '|验证码)' + attachedValue,'iu')
const privateLabel = new RegExp('(?:' + identityLabel + '|' + passwordLabel
  + '|验证码|token|secret|otp|api[_-]?key)["\\x27”\\x60]?\\s*(?:[:：=为是]|[“「"\\x27])','iu')
const spacedField = new RegExp('(?:^|[\\s，,；;。])(?:' + identityLabel + '|' + passwordLabel + ')\\s+\\S','iu')
const urlToken = /https?:\/\/[^\s，。！？；、,;“”「」"'<>]+/giu
const contact = /[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,63}|(?<![A-Z\d])(?:\+\d[\d -]{6,19}\d|1[3-9]\d{9})(?![A-Z\d])/giu

// 站名和环境可以连写，显式命名的自定义环境则始终使用原值。
export const standardEnvironments = ['生产','测试','开发','预发']

// 仅从明确标记的字段或常用部署名绑定范围；不把“登录青河测试环境”整句当成环境名。
function credentialEnvironment(text) {
  const explicit = /(?:^|[\s，,；;。])环境\s*[:：=]\s*([\p{L}\p{N}_-]{1,35})(?=$|[\s，,；;。])/u.exec(text)?.[1]
  if (explicit) return standardEnvironments.includes(explicit) ? explicit + '环境' : explicit
  const labels = standardEnvironments.map(name => name + '环境').filter(name => text.includes(name))
  return labels.length === 1 ? labels[0] : undefined
}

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
  const value = '“([^”]+)”|「([^」]+)」|"([^"]+)"|\\x27([^\\x27]+)\\x27|([^\\s，,；;。！？、\\x22\\x27“”「」]+)'
  const separator = '(?:\\s*(?:为|是)?\\s*[:：=]\\s*|\\s*[为是]\\s*|\\s+|' + attachedValue + ')'
  return new RegExp('(?:^|(?<=[\\s，,；;。！？、]))(?:用|使用)?' + label + separator + '(' + value + ')(?=$|[\\s，,；;。！？、])', 'giu')
}

// 普通消息和拆出账密后的剩余文字用同一套检查。只识别可能携带私密值的写法，不判断用户想做什么业务。
function hasPrivateInput(words) {
  return privateLabel.test(words) || spacedField.test(words) || attachedField.test(words)
    || /[\w.+%-]+@[\w.-]+\.[a-z]{2,}|(?<!\d)1[3-9]\d{9}(?!\d)|\bbearer\s+\S+/iu.test(words)
    || /(?:密码|口令|用户名|password|passwd|username)\s+\S/iu.test(words)
    || /(?:验证码|\botp|\btoken|\bsecret|\bapi[_-]?key)\s+[\w.-]+|本机身份引用\s+[\da-f-]{36}/iu.test(words)
}

// 私密值不能发给模型猜边界。未引用的值中出现连续自然语言分词时，仅在本机要求明确分隔。
const privateWords = new Intl.Segmenter('zh-CN',{granularity:'word'})
function uncertainBoundary(value) {
  const words = [...privateWords.segment(value)].filter(item => item.isWordLike)
  return words.length > 1 && words.some(({segment}) => [...segment].some(char => char.codePointAt(0) > 127))
}

// 只定位敏感值。带标签的字段和独立联系方式都按原位置替换，不移动相邻的否定、问题或任务。
function maskCredentials(text) {
  const fields = {}
  // 本机卡的“用账号 2 密码登录”是选择编号。仅在没有其他私密输入时保留原句，
  // 有口令或其他凭据就按原文解析，短数字用户名仍可用引号、冒号或“用户名”明确指定。
  const selection = /(?:^|(?<=[\s，,；;。！？、]))(?:使用|用|选择|以)账号\s*#?\s*[1-9]\d{0,2}(?=\s*(?:(?:账号密码|密码|验证码)?登[录陆]|的已(?:验证|核实)会话|[,，。；;！？]|$))/gu
  const remaining = text.replace(selection,' ')
  if (remaining !== text && !fieldPattern(passwordLabel).test(text)) {
    if (fieldPattern(identityLabel).test(remaining) || text.match(contact)) {
      return {reason:'一条消息只能带一个账号，请分开发送。'}
    }
    if (!hasPrivateInput(remaining)) return {fields,masked:text}
  }
  let masked = text
  for (const [label,key,marker] of [[identityLabel,'identifier','〔本机账号〕'],[passwordLabel,'password','〔本机密码〕']]) {
    const hits = [...masked.matchAll(fieldPattern(label))]
    if (hits.length > 1) return {reason:'一条消息只能带一组账号和密码，请分开发送。'}
    if (!hits.length) continue
    const hit = hits[0]
    const value = hit.slice(2).find(part => part !== undefined)
    if (hit[1] === value && (key === 'identifier' ? /密码|口令/u : /账号|账户|用户名/u).test(value)) {
      return {reason:'账号和密码连在一起了，请在两个字段之间留一个空格或逗号。'}
    }
    if (hit[1] === value && uncertainBoundary(value)) {
      return {reason:'无法确定账号或密码在哪里结束。请在后面的要求前留空格，或用引号包住完整的值。'}
    }
    fields[key] = value
    // “使用账号…”中的“使用”属于用户的要求，保留动词。
    const prefix = hit[0].match(/^(?:使用|用)(?!户名)/u)?.[0] ?? ''
    masked = masked.slice(0,hit.index) + prefix + marker + masked.slice(hit.index + hit[0].length)
  }
  const contacts = [...masked.matchAll(contact)]
  if (contacts.length && (fields.identifier || contacts.length > 1)) {
    return {reason:'一条消息只能带一个账号，请分开发送。'}
  }
  if (contacts.length) {
    fields.identifier = contacts[0][0]
    masked = masked.replace(fields.identifier,'〔本机账号〕')
  }
  if (hasPrivateInput(masked) || (fields.password && !fields.identifier)) {
    return {reason:'未能安全分开私密信息。可以只发站点和要求，在本机卡填写账号、密码或验证码。'}
  }
  return {fields,masked}
}

// 本机只负责隐私和凭据的使用范围。普通消息原样通过，DSH 从脱敏原句决定是否操作浏览器。
export function prepareComposerText(text) {
  if (typeof text !== 'string' || !text.trim() || text.length > 12000) return {reason:'请发送 1 至 12000 个字符。'}
  if (text.includes('〔本机账号〕') || text.includes('〔本机密码〕')) return {reason:'请不要复制本机占位符，按需在本机卡填写。'}
  const {fields,masked,reason} = maskCredentials(text)
  if (reason) return {reason}
  const addresses = [...masked.matchAll(urlToken)].map(match => match[0])
  if (addresses.some(address => !publicUrl(address) || address.includes('〔本机'))) {
    return {reason:'请使用不含账号、口令或临时密钥的站点地址。'}
  }
  if (!fields.identifier) return {command:text}
  if (addresses.length > 1) return {reason:'这组账号密码只能绑定一个登录地址，请把其他网址分开发送。'}
  if (fields.identifier.length > 256 || fields.password?.length > 2048) return {reason:'账号或密码过长，请在本机卡填写。'}
  if (Object.values(fields).some(value => masked.includes(value))) {
    return {reason:'公开部分重复出现了本次账号或密码，请移除后再发送。'}
  }
  if (addresses.length) {
    // 先对完整网址检查临时参数，再去掉成对的中文外括号。路径自身的括号不能截断。
    const address = addresses[0]
    const before = masked.slice(0,masked.indexOf(address))
    fields.entry_url = /（[^（）]*$/u.test(before) && !address.includes('（') ? address.split('）',1)[0] : address
  }
  const environment = fields.password && credentialEnvironment(masked.replace(urlToken,' '))
  if (environment) fields.environment = environment
  return {...fields, publicText:masked}
}
