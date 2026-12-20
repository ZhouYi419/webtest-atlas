// 只在正式宿主分派公开页面读取前，使用当前会话真实用户消息核对目标。
import { browserBinding, lastBrowserTarget, ownsAccountRef, privateCards } from './private-host.mjs'
import { standardEnvironments } from './account-command.mjs'
export const inject = ['tools', 'sessions']

const openSite = 'mcp__atlas__open_site'
const updateSite = 'mcp__atlas__update_site_address'
const ask = 'ask_user_question'
const loginSite = 'mcp__atlas__login_site'
const readDemo = 'mcp__atlas__read_demo_page'
const startTask = 'mcp__atlas__atlas_start_task'
const browserStep = 'mcp__atlas__atlas_browser_step'
const finishTask = 'mcp__atlas__atlas_finish_task'
const getRun = 'mcp__atlas__get_run'
const projectKnowledge = 'mcp__atlas__atlas_project_knowledge'
const runFormat = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/iu
const denied = '操作与本次用户提供的站点名称、地址或环境不符。请按原话选择工具和参数。'
const deniedStart = '请按当前用户给的网址或站点发起浏览器任务，只传明确指定的环境与账号。'
const choose = '请调用 ask_user_question，使用 id 为 environment 的单选题，选项标签逐一使用返回的原始环境名称。'
const chooseSite = '请调用 ask_user_question，使用 id 为 site 的单选题，选项标签逐一使用 targets 中的 label。'
const deniedLogin = 'login_site 只用于明确指定的本机预配置后台。登录用户给出或已登记的站点，请按用户原话调用 atlas_start_task。'
const unlabelled = '未指定'
const siteWords = new Intl.Segmenter('zh-CN',{granularity:'word'})

// 用同源及原始完整路径比对，保留 Vue 的 #/ 路由。路径细节交给执行器校验。
function publicAddress(text) {
  if (typeof text !== 'string' || /[\\?\s\u0000-\u001f\u007f]/u.test(text)) return
  if (/^(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*(?::\d+)?(?:[/#].*)?$/iu.test(text)) text = 'https://' + text
  const parts = /^https?:\/\/([^/#]+)(\/[^#]*)?(#\/[^#]*)?$/iu.exec(text)
  if (!parts || /[@%]/u.test(parts[1])) return
  try {
    const url = new URL(text)
    if (url.port === '0') return
    return url.origin + (parts[2] || '/') + (parts[3] || '')
  } catch {
    return
  }
}

// 保留用户给出的环境名，仅合并带“环境”后缀的常用标签。
function environmentName(text) {
  const label = text.trim()
  const short = label.replace(/环境$/u, '')
  return standardEnvironments.includes(short) ? short : label
}

// 匹配部署标签本身，内置短名称可以紧接任意语气或动作。
function deploymentLabel(prefix) {
  for (const label of standardEnvironments) if (prefix.endsWith(label)) return label
  return prefix.split(/(?:这是|属于|作为|的|是|为)/u).at(-1).trim()
}

// 先提取清楚的命名语句，再由工具提出的标签与用户原文核对。“所在环境”只是在询问结果。
function environmentAllowed(text, value) {
  if (typeof value !== 'string' || !/^[\p{L}\p{N}_ -]{1,40}$/u.test(value)) return false
  const names = new Set()
  // “这是沙箱环境”“Aweb 的压测环境”“QA 环境”均能按用户自己的名字定位。
  for (const match of text.matchAll(/([\p{L}\p{N}_-]{1,40})\s*环境/gu)) {
    const prefix = match[1]
    if (/(?:所在|当前|对应|目标|哪个|该|本次|各自|运行|所在的|对应的)$/u.test(prefix)) continue
    const label = deploymentLabel(prefix)
    if (label && !/^(?:用|看|请|到|新|在|或|和|查|名称|本|其)$/u.test(label)) names.add(environmentName(label + '环境'))
  }
  for (const match of text.matchAll(/(测试|生产|开发|预发)用的/gu)) names.add(match[1])
  for (const match of text.matchAll(/(?:两(?:个)?|所有|全部|每个)(测试|生产|开发|预发)站(?:点)?/gu)) names.add(match[1])
  for (const match of text.matchAll(/(?:^|[\s，,。；;])(测试|生产|开发|预发)(?=$|[\s，,。；;])/gu)) names.add(match[1])
  // 引号内可以有空格。显式命名优先于从普通散文中猜测，“test”本身也可能是动词。
  for (const match of text.matchAll(/环境(?:名称|名)?\s*(?:[:：=]|为|是|叫做|叫)\s*(?:[“「"']([\p{L}\p{N}_ -]{1,40})[”」"']|([\p{L}\p{N}_-]+))/gu)) {
    names.add(environmentName(match[1] ?? match[2]))
  }
  const wanted = environmentName(value)
  if (names.size) return names.size === 1 && (names.has(wanted) || names.has(wanted + '环境'))
  // 这些短名称常单独表示部署。其他名字同样可用，只要原文给出了相同文字。
  const standalone = text.match(/\b(?:QA|UAT|staging|production|prod)\b/giu) ?? []
  if (standalone.length) return standalone.every(label => label === value.trim())
  if (wanted === unlabelled) return true
  const label = value.trim()
  return new RegExp('(?:部署|环境)(?:名(?:称)?)?\\s*(?:[:：=]|为|是|叫)?\\s*' + label + '(?![A-Za-z0-9_-])', 'u').test(text)
}

// 仅从当前用户消息里抽取可访问的完整网址；环境核验时排除网址中的主机名和路径。
function messageTarget(words, parseAddress = publicAddress) {
  const urls = new Set()
  const links = /\[([^\[\]\n]*)\]\(([^\s()]+)\)|[a-z][a-z0-9+.-]*:\/\/[^\s<>"'`，。！？；、（）【】《》“”‘’]+|(?<![a-z0-9_./:@%=+-])(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*(?::\d+)?(?:[/?#@%\\][^\s<>"'`，。！？；、（）【】《》“”‘’]*)?/giu
  const description = words.replace(links, (whole, label, destination, offset) => {
    let token = destination ?? whole
    // Markdown 链接及常见包裹符号中的结束括号属于外部排版。
    if (!destination && words[offset - 1] === '(' && token.endsWith(')')) token = token.slice(0, -1)
    const address = parseAddress(token)
    const addressLabel = label && (parseAddress(label) || /:\/\/|@/u.test(label))
    if (address && (!addressLabel || parseAddress(label) === address)) urls.add(address)
    const visibleName = label && !addressLabel ? ' ' + label + ' ' : ' '
    // 保留网址的语法位置，让“把百度换成〈地址〉”能与“修改百度文章，参考〈地址〉”区分。
    return address ? visibleName + '\uFFFC ' : visibleName
  })
  return { urls, description }
}

// 纯文字仅来自当前会话的真实用户消息，表单、工具返回和页面内容都不参与授予权限。
function messageText(content) {
  return content.filter(block => block.type === 'text').map(block => block.text).join('\n')
}

// 终端预配置的单例身份仅用于用户明确提到该配置的登录请求。
function configuredLoginAllowed(words) {
  if (/https?:\/\//iu.test(words)) return false
  const request = words.trim().replace(/^(?:请帮我|请|帮我|麻烦|现在)\s*/u, '')
  const configured = '(?:本机(?:已|预先)?配置|预先配置|已在本机配置)'
  const target = '(?:的)?(?:测试)?(?:后台|站点|网站|环境|站)'
  return new RegExp('^(?:(?:重新|恢复)?登录' + configured + target + '|(?:用|使用|按)' + configured
    + '(?:' + target + '|的账号|的凭据)?(?:重新)?登录)(?:$|[。！!，,\\s])', 'u').test(request)
}

// 中文站名没有天然分词边界；紧邻汉字必须属于指令或站点限定语，防止把“百度地图”截为“百度”。
function namedIn(text, name, {read = false} = {}) {
  if (typeof name !== 'string' || !/^[\p{L}\p{N}_][\p{L}\p{N}_. -]{0,63}$/u.test(name) || name !== name.trim()) return false
  const literal = new RegExp(name.replaceAll('.', '\\.'), 'giu')
  for (const match of text.matchAll(literal)) {
    const before = text.slice(0, match.index)
    const after = text.slice(match.index + name.length)
    const start = !/[\p{L}\p{N}_-]$/u.test(before) || /(?:把|将|给|对|叫|叫做|名为|是|的|在|用|看|开|测|问|读|到|查|进|下|试|登录|登陆|站点|网站|记住|保存|绑定|修改|更新|更换|替换|了解|理解|以及|还有|和|与)$/u.test(before)
    const end = !/^[\p{L}\p{N}_-]/u.test(after) || /^(?:的|这个|这边|是|叫|叫做|地址|网址|网站|站点|入口|域名|环境|更新|修改|换|改|和|与|以及|(?:测试|生产|开发|预发)(?=$|[\s，,。；;])|(?:测试|生产|开发|预发|沙箱|压测)环境)/u.test(after)
    // 常规访问允许站名前出现任意说法，按系统分词核验起点。改址和批量授权仍要求明确限定。
    if (end && (start || read && siteWords.segment(text).containing(match.index)?.index === match.index)) return true
  }
  return false
}

// 有改址措辞时只能走配置更新；否定、假设和讨论更新方法的发言也不能发起写入。
function changeIntent(text) {
  text = text.replace(/更新(?:日志|记录|说明|时间|日期)|最近更新/gu, '')
  if (!/[改换](?:成|为|到|一下|下)|(?:更新|修改|更换|替换|变更)|[改换].{0,16}(?:地址|网址|域名|入口)|\b(?:change|update|replace)\b/iu.test(text)) return 'read'
  return /(?:不(?:要|用|必|能|想|会|应|再|打算|准备|更新|修改|替换|换|改|把|将)|无需|暂不|先不|别|如果|假如|假设|怎么|如何|是否|可以.{0,40}吗|[?？]|\b(?:if|how|don't|do not)\b)/iu.test(text) ? 'discussion' : 'update'
}

// 修改资料等页面内容不属于改址。仅核对与目标 URL 同一分句内的入口变更。
function changesEntry(description) {
  return description.split(/[，,。；;！？\n]/u).some(clause => clause.includes('\uFFFC')
    && changeIntent(clause) !== 'read' && /(?:地址|网址|域名|入口|(?:为|成)\s*\uFFFC)/u.test(clause))
}

// 确认变更对象是该站点的入口，网址仅作为素材出现在另一个请求时不能改配置。
function addressChangeFor(text, siteName) {
  return text.split(/[，,。；;\n]/u).some(clause => {
    if (!namedIn(clause, siteName)) return false
    const target = clause.replace(new RegExp(siteName.replaceAll('.', '\\.'), 'giu'), '●')
    const explicit = /(?:地址|网址|入口|域名|\b(?:address|url|domain)\b)/iu
    if (explicit.test(target)) return changeIntent(clause) === 'update' || /(?:地址|网址|入口|域名)\s*$/u.test(target)
    return /●\s*(?:的)?(?:[\p{L}\p{N}_-]{1,40}环境)?\s*(?:改|换|更新|修改|更换|替换|变更)(?:到|为|成)\s*\uFFFC/u.test(target)
      || /(?:更新|修改|更换|替换|变更|\b(?:update|change|replace)\b)\s*●\s*(?:到|为|成|to|with)\s*\uFFFC/iu.test(target)
  })
}

// 用户限定只读、匿名或不要登录时，连后续页面推荐的登录步骤也跳过。
function publicOnly(text) {
  return /(?:不要|不用|无需|别|禁止|不)\s*(?:帮我|替我|自动)?登[录陆]|只(?:看|浏览|访问)公开|只(?:需|要)?匿名(?:访问|浏览|查看)|\b(?:do not|don't|without)\s+(?:log|sign)/iu.test(text)
}

// 排除询问原理、复盘错误或明确排除某种登录方式的分句。
function discussesLogin(clause) {
  return /(?:怎么|如何|解释|举例|为什么|支持|区别|教程|是什么|不要|不用|无需|禁止|别用|别).{0,20}(?:验证码|短信|密码|登[录陆]|otp)|(?:验证码|登[录陆]).{0,12}(?:是什么|怎么|如何|为什么|有什么区别|是否支持|支持吗)|^\s*(?:如(?:果|需)|是否|假如)|\bhow\s+(?:do|to)\b/iu.test(clause)
}

// 模型先决定是否登录。只有实际申请身份权限时才核验真人消息中的凭据和方式，业务目标无需匹配句式。
function loginIssue(description, args) {
  const {login, login_method:method, account_ref:ref} = args
  if (publicOnly(description)) {
    if (login || method || ref || args.account_label || args.account_number || args.new_account) {
      return '用户只允许匿名查看，请省略登录和所有身份参数。'
    }
    return
  }
  if (ref && description.includes('〔本机密码〕')) {
    if (!login || method !== 'password') return '使用本轮本机密码时，请传 login=true、login_method="password"。'
    return
  }
  if (!login) return method == null ? undefined : deniedStart
  // 沿用人工指定登录方式的授权边界。不能把业务里的“短信通知”或上一次失败的密码用作本次授权。
  const evidence = description.split(/[，,。；;！!\n]/u).filter(clause => !discussesLogin(clause))
  const code = evidence.some(clause => /(?:验证码|短信|一次性口令|\botp\b).{0,9}(?:登[录陆]|sign in|log in)|(?:登[录陆]|(?:改|换|切换|继续|使用|采用|试试|试下|用)(?:为|到|成)?).{0,8}(?:验证码|短信登[录陆]|一次性口令|\botp\b)/iu.test(clause))
  const password = evidence.some(clause => /(?:账[号户])?密码(?:方式|的方式)?\s*(?:登[录陆]|sign in|log in)|(?:改用|换成|使用|采用|用)(?:账[号户])?密码(?=$|[\s，,。；;])/iu.test(clause))
  if (!code && !password && !evidence.some(clause => /登[录陆](?!页|入口|表单|状态|方式|流程|功能|工具|失败|成功|历史|记录|按钮|说明|方法|教程)|\b(?:log\s*in|sign\s*in)\b/iu.test(clause))) {
    return '按原话启动业务任务，请省略 login 和 login_method，保留用户指定的站点、环境和身份。'
  }
  if (method === 'password' && !password || method === 'verification_code' && !code) return deniedStart
  if (code && !password && !method) return '请保留用户指定的 login_method="verification_code"。'
  if (password && !code && method !== 'password') return '请保留用户指定的 login_method="password"。'
}

// 模型选择工具。守卫只在真人发话时提取指令，不让工具参数或网页内容替用户产生授权。
function actionRequest(words) {
  const tokens = Array.from(siteWords.segment(words.normalize('NFKC')), part => part.segment.trim()).filter(Boolean)
  const clauses = []
  let clause = ''
  for (const token of tokens) {
    // 问句、引述、假设和否定不能因后半句提到了动作而获得授权。
    if (['?', '吗', '么', '怎么', '如何', '为什么', '是否', '如果', '假如', '能否', '请问', '问',
      '“', '”', '「', '」', '"', '别', '不要', '禁止', '不用', '不必', '无需'].includes(token)) return null
    if ([',','。','!',';'].includes(token)) {
      if (clause) clauses.push(clause)
      clause = ''
    } else clause += token
  }
  if (clause) clauses.push(clause)
  // 同一条消息中的动作必须唯一。前后允许说明站点、原因和保留结果等附加要求。
  const requests = []
  for (let phrase of clauses) {
    for (const prefix of ['麻烦','请','帮我','帮忙','给我','给本站','给当前站点','现在','先']) {
      if (phrase.startsWith(prefix)) phrase = phrase.slice(prefix.length)
    }
    for (const suffix of ['吧','一下','一次','一遍']) {
      if (phrase.endsWith(suffix)) phrase = phrase.slice(0,-suffix.length)
    }
    if (['继续','继续等','继续等待','接着等','接着等待'].includes(phrase)) requests.push('continue_render')
    if (['取消等待','结束等待','停止等待'].includes(phrase)) requests.push('cancel_render')
    // 限定发码对象和次数，不能把“重新获取订单”或收费说明转成发码权限。
    const verb = ['重新获取','重新发送','再发送','再获取','重发','再发','再取'].find(v=>phrase.startsWith(v))
    if (verb) {
      let object = phrase.slice(verb.length)
      for (const count of ['一下','一次','一个','一条','一遍']) {
        if (object.startsWith(count)) object = object.slice(count.length)
      }
      if (['验证码','短信验证码','邮箱验证码','短信'].includes(object) || !object && verb === '重发') requests.push('resend_code')
    }
    if (['记住','记下','更正','纠正'].some(v=>phrase.startsWith(v)) ||
        ['更新','记录'].some(v=>phrase.startsWith(v)) && ['规则','预期','知识'].some(n=>phrase.includes(n))) {
      requests.push('remember_expectation')
    }
  }
  return requests.length === 1 ? requests[0] : null
}

// DSH 选择操作。这里只核对真人原话中有没有对应的操作授权，不限定称呼、语序或整句格式。
// 有明确编号时必须只指向这一次运行，不能把其他会话或多个编号降级为最近一次任务。
function explorationIntent(words) {
  const segments = [...siteWords.segment(words)]
  const tokens = segments.map(item => item.segment)
  if (tokens.some(token => ['？','?','“','”','「','」','"','怎么','如何','为什么','是否','如果','假设','吗'].includes(token))) return null
  const ids = []
  for (const {index} of segments) {
    const id = words.slice(index,index+36)
    if (runFormat.test(id)) ids.push(id)
  }
  // 畸形编号和网址里的连字符都不能当作当前运行的隐式授权。
  if (ids.length > 1 || words.replace(ids[0] ?? '', '').includes('-')) return null
  const commands = new Set()
  let denied = false
  for (const token of tokens) {
    if (['，',',','。','；',';','\n'].includes(token)) denied = false
    if (['别','不','不要','不用','不必','无需','禁止'].includes(token)) denied = true
    const stop = ['停','停止','结束','暂停','取消'].includes(token)
    const resume = ['继续','接着','恢复'].includes(token)
    if (stop || resume) {
      if (denied) return null
      commands.add(stop ? 'stop_exploration' : 'resume_exploration')
    }
  }
  if (commands.size !== 1) return null
  const [action] = commands
  const named = tokens.some(token => ['任务','探索','学习','测试'].includes(token))
  if (!named && !ids.length && action !== 'stop_exploration') return null
  if (!named && !ids.length && !['停','先停','停一下','先停一下','停止'].includes(words.trim())) return null
  return {action,run:ids[0]}
}

// 用户只要测试方案时，任何能开启浏览器的工具都不能把计划变成实际访问。
function planOnly(words) {
  // “不要打开详情”只收窄场景，不能因此阻断用户要求的列表查询。
  if (/(?:不要|不用|不必|先不|暂不|别|无需)(?:实际|真的|直接|立即|开始)?(?:执行|操作|测试|访问|打开|运行|跑)(?:页面|站点|网站|浏览器|测试)?(?=$|[\s。，,；;！!])/u.test(words)) return true
  const plan = /(?:只|仅|先)(?:需要|要|想|用|让|给我|帮我)?(?:看|说|列|出|做|写|给|规划|整理|准备|设计|制定|生成).{0,12}(?:用例|计划|方案)|(?:只|仅)(?:需要|要)?(?:测试|执行)?(?:用例|计划|方案)/u
  return plan.test(words) && !/(?:然后|接着|再|随即|并|之后)(?:马上|直接|立即|开始)?(?:执行|测试|运行|跑)/u.test(words)
}

// 补判和查历史只能使用原记录。明确要求重新实测时，仍走正常的目标与身份授权。
function evidenceRequest(words) {
  const recheck = /补判|补充判定|追加判定|(?:重新|再次)判定/u.test(words)
  const noVisit = /(?:不|别|无需|禁止)(?:要|用|必)?(?:再|重新|再次|实际)?(?:访问|打开|刷新|查询页面|执行测试|运行测试|复测|重测)(?:网站|站点|目标站|页面|原页面|浏览器)?(?=$|[\s，。；！!,;])/u.test(words)
  const repeat = /(?:再测|重测|复测|重跑|重新(?:查|测试|查询|访问|运行|执行)|再(?:查|执行|运行)一[遍次])/u.test(words)
  // 站点自身也可能提供“历史订单”“运行日志”，只限制针对 Atlas 运行和测试证据的回查。
  const history = /(?:回查|查看|查询|查阅|只查|仅查|只看|仅看).{0,10}(?:运行(?:号|编号|记录|结果|详情|\s*[\da-f-]{36})|测试(?:历史|记录|结果)|上次测试|历史运行|历史(?=$|[\s，。；！!,;]))/iu.test(words)
  const existing = /(?:根据|依据|基于|只用|仅用)(?:原有|现有|已有|当时|之前|原来)的?(?:证据|结果|记录|运行)/u.test(words)
  return {recheck, local:noVisit || !repeat && (recheck || history || existing)}
}

const testWords = new Intl.Segmenter('zh-CN',{granularity:'word'})

// 分清“分别提交”和“别提交”。禁止上传时只有另外明确要求的非文件修改可以申请本机授权。
function testRestriction(words) {
  words = words.replace(/(?:不要|不能|不要再|别|不应|不想|并非|不)(?:只读|只(?:检查|测试?|核对|验证|看)(?:页面)?(?:回显|展示|显示))/gu, '')
  if (/(?:^|[^不非])只读|(?:只|仅)(?:检查|测试?|核对|验证|看)(?:页面)?(?:回显|展示|显示)|\bread[ -]?only\b/iu.test(words)) return 'readonly'
  const segments = testWords.segment(words)
  let noUpload = false
  for (const match of words.matchAll(/(不要|不能|禁止|不得|不允许|别|不)\s*(?:实际|真的|分别|做(?:任何)?|进行(?:任何)?|点击?|按下?)?\s*[“「【"']?\s*(写入|提交|修改|编辑|更改|保存|上传|改动)/gu)) {
    if (match[1] === '别' && /^(?:分别|类别|性别|级别|识别|区别|个别|特别)$/u.test(segments.containing(match.index).segment)) continue
    if (match[2] !== '上传') return 'readonly'
    noUpload = true
  }
  if (noUpload) {
    // “提交登录”和“查看保存按钮”都没有要求更改业务数据。
    const edits = [...words.matchAll(/(?:修改|编辑|更改|改动)\s*(?!按钮|控件|入口)([^，。；;！？\n]+)/gu)]
    return edits.length ? {edits:edits.map(match => match[1])} : 'readonly'
  }
  return null
}

// 功能执行器的默认、校验和取消计划也可能选中文件。禁上传时只接受明确收窄的普通字段操作。
function excludesFiles(plan, limit) {
  return !plan?.conversation && Array.isArray(plan?.fields) && plan.fields.length > 0
    && plan.fields.every(field => typeof field === 'string' && field.trim() && limit.edits.some(text => text.includes(field)))
    && Array.isArray(plan.checks) && plan.checks.length > 0
    && plan.checks.every(check => ['edit','display','linkage'].includes(check))
}

const recheckHelp = '请先 get_run 查看原运行 test.cases 中的结果 step，再一次调用 atlas_project_knowledge，传 action=remember_expectation、rule、原句 expectation、原模块与操作及 recheck_step=该 step。无需开启浏览器。'

// 续办只作用于本对话仍在运行的测试。陈述预期本身不授权继续访问站点。
function adjustsTest(grant, run) {
  const {words,target,exploration} = grant
  if (target.urls.size || planOnly(words) || !continuesLogin(target.description)
      || /(?:停止|取消|暂停|别|不要|不用|无需|不再|禁止|如果|怎么|如何|能否|是否|吗|[?？]|切换|另一|登录|环境|账号)/u.test(words)) return false
  if (exploration) return exploration.run === run && exploration.action === 'resume_exploration'
  if (words.replace(run,'').match(/[\da-f-]{36}/iu)) return false
  return /(?:补充|增加|加上|加测|调整|追加|修改|去掉|跳过|只测|接着测|继续测).{0,30}(?:场景|条件|筛选|查询|计划|用例|测试|重置|翻页|详情)|^(?:请|这次|本次)?(?:只测|仅测|加测|跳过).{1,40}$/u.test(words.trim())
}

// 同一条消息中的同一规则只授权一次，键顺序和引用时多取的句号不构成另一条规则。
function expectationKey(args) {
  const {kind,field,when={}} = args.rule ?? {}
  const conditions = Object.keys(when).sort().map(name=>[name,when[name]])
  return JSON.stringify([args.run_id,kind,field ?? '',conditions])
}

// 只允许真人陈述给出的规则。旧版自由文字仍需显式要求，结构化条件和值必须能回指原话。
function knowledgeIntent(grant, args) {
  if (args.action !== 'remember_expectation') return true
  const target = messageTarget(grant.words,taskAddress).description
  const quote = args.expectation
  if (typeof quote !== 'string' || !quote.trim() || !target.includes(quote)
      || typeof args.operation !== 'string' || !args.operation.trim()) return false
  if (!args.rule) return grant.request === args.action && !grant.remembered?.size && target.includes(args.operation)
  const {kind, field, expected, when = {}} = args.rule
  if (!when || Array.isArray(when) || typeof when !== 'object' || [field,expected,...Object.values(when)].some(v =>
      v != null && (typeof v !== 'string' || !quote.includes(v)))) return false
  if (/(?:页面|网页|站点|模型|助手|示例)(?:上|里|中|的)?(?:写着|文字|原文|内容|说|提示|推断|猜测)/u.test(target)) return false
  const onlyHere = /(?:仅|只)(?:限)?(?:本次|这次|这一回)|(?:这次|本次)(?:有效|临时|用完)|(?:不要|不用|别)(?:保存|记住|记录)|不(?:要)?长期/u.test(target)
  if (onlyHere && !args.temporary || args.temporary && args.replace_revision != null) return false
  if (/[?？]|是否|怎么|如何|为什么|能否|可否|请问|假设|假如|举例|例如|比如|如果|吗[。！!，,\s]*$|并非|并不|不应该|不应当|无需|禁止/u.test(target)) return false
  if (!args.temporary && /(?:别|不必|不要|不用|不想|不要再).{0,6}(?:记|存|更新|更正)/u.test(target)) return false
  const revision = /更正|纠正|之前说错|改成|改为|修正/u.test(target)
  if (args.replace_revision != null && !revision) return false
  if (grant.request !== args.action && !revision && !/(?:必须|应当|应该|应为|应是|应显示|应返回|应查|预期|规定|要求|确定不存在|已确认不存在|只能|一律)/u.test(quote)) return false
  if (kind === 'empty' && !/(?:查不到|不存在|为空|无结果|无记录|没有|零条|0条|查空)/u.test(quote)) return false
  if (kind === 'found' && (!/(?:查到|查出|命中|存在|有结果|有记录|找到|有数据)/u.test(quote)
      || /(?:不存在|查不到|无结果|无记录|查空)/u.test(quote))) return false
  if (kind === 'required' && !/(?:必填|不为空|非空|不能为空|必须.{0,8}(?:有|显示|填写|返回))/u.test(quote)) return false
  if (kind === 'equals' && (!field || !expected || field === expected)) return false
  if (kind === 'exact' && !/(?:精确|完全|一致|相等|准确)/u.test(quote)) return false
  if (kind === 'contains' && !/(?:包含|模糊)/u.test(quote)) return false
  if (['min_length','max_length','minimum','maximum','max_bytes'].includes(kind)) {
    if (!field || !expected) return false
    if (kind.startsWith('min') ? !/(?:最少|最小|至少|不低于|不能少于|下限|不得小于)/u.test(quote)
      : !/(?:最多|最大|至多|不超过|不能超过|上限|不得大于)/u.test(quote)) return false
    if (kind.endsWith('_length') && !/(?:长度|字|位|字符)/u.test(quote)) return false
    if (kind === 'max_bytes' && !/(?:字节|bytes)/iu.test(quote)) return false
  }
  return !grant.remembered?.has(expectationKey(args))
}

// 只从改址判断中去掉切换认证方式的措辞，保留同一句里真正的站点地址修改。
function loginModeDescription(text) {
  return text.replace(/(?:切换|更换|替换|换|修改|改)(?:个|一下)?\s*(?:登[录陆]方式)?\s*(?:为|成|到|用)?\s*(?:短信|邮箱|邮件)?(?:验证码|密码|账号密码|一次性口令|otp)(?:方式)?/giu, ' 使用登录方式 ')
}

// 同站续办只检查会改变目标的语义位置；附带的失败原因、查询操作和口语表达不限制登录。
function continuesLogin(description, previousName) {
  const words = (previousName && namedIn(description,previousName) ? description.replaceAll(previousName,'本站') : description)
    .replace(/(?:这(?:个|家)?|本|原(?:来(?:的)?)?|该|当前(?:的)?|上次(?:的)?|刚才(?:的)?)(?:站点|网站|站|平台|后台|系统|页面)/gu, '本站')
  if (/(?:另(?:一)?(?:个|家)?|其他|别的|下(?:一)?(?:个|家)?|新(?:的)?)(?:站|网站|平台|后台|系统|域名|网址)/u.test(words)) return false
  const scope = loginModeDescription(words)
  // “换到乙站”“给小鹿用验证码”“登录百度”分别携带独立目标，须由本轮明确指定。
  if (/(?:切换|换|改)(?:到|去)\s*(?!本站)[\p{L}\p{N}]/u.test(scope)
      || /(?:给|到|去|在|访问|打开|进入)\s*(?!本站)(?:[\p{L}\p{N}_.-]+?)(?:站点|网站|平台|系统|后台|站)(?=[\s，,。；;！!？?]|用|使|试|改|换|登|$)/u.test(scope)
      || /(?:给|去|在)\s*(?!本站)[\p{L}\p{N}_.-]+?\s*(?:上用|上使用|使用|采用|用)(?:短信|邮箱|验证码|密码)/u.test(scope)) return false
  return !/登[录陆](?:一下|下)?\s*(?!本站|呢|吧|吗|行不行|可以|好不好|看看|后|并|再|然后|就|一[下次]|试试|方式|模式|流程|成功|失败|出错|错了)(?:[\p{L}\p{N}_.-]+)(?=[\s，,。；;！!？?]|$)/u.test(scope)
}

// “本机已保存的原账号”只说明身份来源。仅在剩余内容也是泛称时交给本机卡，不截短真实岗位名。
function genericAccount(label) {
  const rest = label.replace(/^(?:本机|本地)上?的?/u,'').replace(/^(?:已(?:经)?保存|保存|已有|已存)的?/u,'')
  return /^(?:(?:新|另一|其他|上次|本次|当前|指定|这个|该|之前|同一|原来|原|默认|一个|此)(?:的|个)?)?(?:账[号户]|身份)$/u.test(rest)
}

// 明确点名时保留原始称呼。长数字或邮箱属于本机私有输入，不能作为普通账号标签分派。
function accountLabel(words) {
  const literal = words.match(/(?:账号|身份)\s*[“「"]([^”」"]{1,40})[”」"]/u)
    ?? words.match(/(?:使用|用|选择|以)\s*[“「"]([^”」"]{1,38}(?:账[号户]|身份))[”」"](?=的|来|去|重|登[录陆]|查|看|在|\s|[,，。；;]|$)/u)
  if (literal) return literal[1]
  // “用某账号在某站”从指令分句开头识别，避免把否定或假设当成身份选择。
  const before = words.match(/(?:使用|用|选择|以|换成|切换到)\s*([\p{L}\p{N}_-]{1,32}?(?:账[号户]|身份))(?=的|来|去|重|登[录陆]|查|看|\s|[,，。；;]|$)/u)
    ?? words.match(/(?:^|[，,。；;！!？?\n])\s*(?:请(?:帮我)?|帮我|麻烦)?\s*(?:使用|用|选择|以)\s*([\p{L}\p{N}_-]{1,32}?(?:账[号户]|身份))在/u)
  if (before && !genericAccount(before[1])) return before[1]
  return words.match(/(?:使用|用|以)\s*(?:账号|身份)\s+([\p{L}\p{N}_.-]{1,40})(?=\s+|[,，。；;]|$)/u)?.[1] ?? null
}

// 同一规则用于普通别名校验和重试提示，完整联系方式由消息框转换为本机身份引用。
function isPublicAccountLabel(label) {
  return typeof label === 'string' && /^[\p{L}\p{N}_. -]{1,40}$/u.test(label) && !/\d{7}/u.test(label)
}

// 同一条消息的稳定编号用于校验与纠错，不能把数字当成同名的账号别名。
function accountNumbers(words) {
  return [...words.matchAll(/(?:账号|身份)\s*#?\s*([0-9]+)/gu)].map(match => Number(match[1]))
}

// 多账号操作采用同一条真人消息里的新账号、稳定编号或清楚点名的安全别名。
function requestedAccount(words, args) {
  const numbers = accountNumbers(words)
  const wantsNew = !numbers.length && /(?:新增|添加|另|其他|新|更换|切换|换)(?:一个|一组|个|一)?(?:账[号户]|身份)/u.test(words)
  if (Boolean(args.new_account) !== wantsNew) return false
  if (numbers.length) return args.account_label == null && numbers.every(number => number > 0 && number === args.account_number)
  if (args.account_number != null) return false
  const wanted = wantsNew ? null : accountLabel(words)
  if (wanted) return isPublicAccountLabel(wanted) && args.account_label === wanted
  if (args.account_label == null) return true
  // “用原账号登录”也符合下方独立称呼的句式，不能让模型把泛称重新指定为别名。
  if (!isPublicAccountLabel(args.account_label) || genericAccount(args.account_label)) return false
  // 用户的自定义称呼也可独立成词，如“用华东运营登录”；数字和邮箱使用私有引用。
  const literal = args.account_label.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')
  return new RegExp('(?:用|以|选择|账号|身份)\\s*[“「"]?' + literal + '[”」"]?\\s*(?:的|来|去|重新)?(?:密码|验证码|账号密码)?登[录陆]', 'u').test(words)
}

// 从当前指令构造允许分派的操作；按名称读取时绝不让模型补网址。
function authorizedSite(grant, name, args) {
  const target = grant.target
  const intent = changeIntent(target.description)
  const siteName = args.site_name ?? null
  const url = args.url == null ? null : publicAddress(args.url)
  if (args.url != null && !url) return false
  if (siteName !== null && !namedIn(target.description, siteName, {read:name === openSite})) return false
  if (name === updateSite && (intent !== 'update' || !siteName || !url || target.urls.size !== 1)) return false
  if (name === updateSite && !addressChangeFor(target.description, siteName)) return false
  if (name === openSite && changesEntry(target.description)) return false
  if (url ? !target.urls.has(url) : target.urls.size || !siteName) return false
  const label = args.environment ?? unlabelled
  const description = siteName ? target.description.replace(new RegExp(siteName.replaceAll('.', '\\.'), 'giu'), ' ') : target.description
  // “未指定”本身也可能是已保存的环境；用户没有指定时必须省略，交由存储层判断是否需要追问。
  if (siteName && args.environment === unlabelled && !description.includes(unlabelled)) return false
  // 上一条真人指令明确使用的同名环境，可以在紧邻的指令中沿用；新消息中明确的环境优先。
  if (grant.prior && (siteName && grant.prior.siteName === siteName)
      && !description.includes(unlabelled) && environmentAllowed(description, unlabelled)
      && args.environment != null && environmentName(grant.prior.environment) === environmentName(label)) return true
  return environmentAllowed(description, label)
}

// 真实浏览器可使用带查询或片段的完整地址，用户信息和非网页协议不能成为入口。
function taskAddress(value) {
  if (typeof value !== 'string' || /[\\\s\u0000-\u001f\u007f]/u.test(value)) return
  if (/^(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*(?::\d+)?(?:[/?#].*)?$/iu.test(value)) value = 'https://' + value
  try {
    const url = new URL(value)
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) return url.href
  } catch { /* 不是本次消息中的有效站点入口。 */ }
}

// 只有真人点名的并列站点，或明确指向该环境全部/两站的动作，才能申请多站执行。
function batchRequest(description, args) {
  if (!args.environment || args.url || args.site_name || args.previous_run_id || args.account_ref || args.deployment_id) return false
  const clauses = description.split(/[，,。；;！!？?\n]/u)
  const index = clauses.findIndex(part => /(?:都|分别|逐站|各自|逐个|所有|全部|每个)/u.test(part)
    && /(?:查|看|读|打开|访问|检索|核对|检查|测)/u.test(part)
    && !/(?:不(?:要|用|必)|别|禁止|如果|假如|是否|怎么|如何|排除|除外)/u.test(part))
  if (index < 0 || !environmentAllowed(description,args.environment)) return false
  // “A 和 B 的测试环境，都查一下”将目标和动作拆成相邻分句，两句仍共同限定这次操作。
  const action = clauses[index]
  const clause = index && /^\s*(?:(?:请|也|先)\s*)?(?:都|分别|逐站|各自|逐个)/u.test(action)
    ? clauses[index - 1] + ' ' + action : action
  if (/(?:不要|不用|不必|别|排除|除外|如果|假如)/u.test(clause)) return false
  if (args.site_names != null) {
    return Array.isArray(args.site_names) && args.site_names.length >= 2
      && new Set(args.site_names.map(name => typeof name === 'string' && name.toLowerCase())).size === args.site_names.length
      && args.site_names.every(name => namedIn(clause,name) && !clauses.some(part =>
        /(?:不要|不用|别查|别看|排除|除外|跳过)/u.test(part) && namedIn(part,name)))
  }
  // 无站名的量词须直接修饰站点或环境，避免把“甲乙两站”放大为全库所有测试站。
  const generic = clause.trim().replace(/^(?:(?:请|帮我|麻烦|先|再|把|将|查看|查询|检查|打开|看看|访问|查下|看下)\s*)+/u,'')
  const env = environmentName(args.environment)
  const explicitScope = new RegExp('^(?:(?:两(?:个|个已登记的)?|所有|全部|每个|各个)(?:(?:已登记的)?(?:站点|网站|站)的?\\s*' + env
    + '(?:环境)?|' + env + '(?:环境|站点|站))|' + env + '(?:环境)?的?(?:两(?:个)?|所有|全部|每个)(?:站点|网站|站))','u')
  return explicitScope.test(generic) && !/(?:只|仅|排除|除外|除了|不要|别查|跳过)/u.test(description)
}

// 环境来自当前消息，已有站点只能由本对话原任务提供。
function refersToEnvironment(description, environment) {
  return Boolean(environment && environmentAllowed(description, environment))
}

// “看测试环境的交接记录”里环境限定的是查询对象；“看交接系统的测试环境”则明确点了站名。
function environmentQueryObject(description, environment, site) {
  if (!site || !refersToEnvironment(description,environment)) return false
  const lead = description.trim().split(/[，,。；;！!？?\n]/u)[0]
  const short = environmentName(environment)
  const prefix = [short + '环境', environment, short].find(label => lead.includes(label))
  if (!prefix) return false
  const tail = lead.slice(lead.indexOf(prefix) + prefix.length).trim()
  if (!/^(?:中|里|下|内)?的/u.test(tail) || !namedIn(tail,site)) return false
  // “测试环境的站点 X”“测试环境的 X 网站”等保留真人指明的站名。
  const position = tail.toLowerCase().indexOf(site.toLowerCase())
  return !/(?:站点|网站|站名|域名|站点名|系统名|平台名)\s*(?:是|为|叫|名为|叫做)?\s*[「“"]?$/u.test(tail.slice(0,position))
    && !/^[」”"]?\s*(?:这个|这家|这一)?(?:站点|网站|平台|系统)/u.test(tail.slice(position + site.length))
    && !/(?:网站|站点|平台|系统)$/u.test(site)
}

// 只用真人明确的目标或本对话已绑定的目标启动；登录不能借用全库中唯一的查询方法。
function taskStartIssue(grant, args, currentTarget) {
  const target = messageTarget(grant.words, taskAddress)
  const { site_name:site, login = false } = args
  const url = args.url == null ? null : taskAddress(args.url)
  const previous = args.previous_run_id
  const named = site && namedIn(target.description,site,{read:true})
  let prior = grant.prior
  if (args.url != null && !url) return deniedStart
  if (!requestedAccount(target.description,args)) {
    const numbers = accountNumbers(target.description)
    if (numbers.length) {
      if (args.account_number == null && !args.new_account && numbers[0] > 0 && numbers[0] < 1000
          && numbers.every(number => number === numbers[0])) {
        return '用户已指定本机账号编号，请保留站点和环境，传 account_number=' + numbers[0] + '，省略 account_label。'
      }
      return deniedStart
    }
    const label = accountLabel(target.description)
    if (args.account_label == null && args.account_number == null && !args.new_account && isPublicAccountLabel(label)) {
      return '用户已指定本次身份。请保留原话的站点和环境，传 account_label=' + JSON.stringify(label) + '。'
    }
    return deniedStart
  }
  if (changesEntry(target.description)) return deniedStart
  const issue = loginIssue(target.description,args)
  if (issue) return issue
  if (grant.batchRetry && !args.all_sites) return grant.targetCorrection
  if (args.all_sites || args.site_names != null) {
    if (target.urls.size || !batchRequest(target.description,args)) return grant.targetCorrection ?? deniedStart
    if (!args.all_sites) return '请保留原清单 site_names，补上 all_sites=true 取得多个部署。'
    return
  }
  if (args.deployment_id != null) return deniedStart
  if (!target.urls.size && named && environmentQueryObject(target.description,args.environment,site)) {
    const saved = prior?.siteName ?? currentTarget()?.site_name
    if (!saved || saved.toLowerCase() !== site.toLowerCase()) {
      const fields = saved ? {site_name:saved,environment:args.environment} : {environment:args.environment}
      grant.targetCorrection = '原话中环境之后的是要查看的业务内容。请立即重试 atlas_start_task，目标参数用 '
        + JSON.stringify(fields) + '，保留原操作和身份参数。无需询问网址；若返回 ambiguous_site，立即展示 id=site 的站点卡。'
      return grant.targetCorrection
    }
  }
  if (!target.urls.size && !named && refersToEnvironment(target.description,args.environment)) {
    if (/(?:不要|不用|不必|禁止|别|如果|如何|怎么|为什么)\s*(?:再|直接|匿名)?(?:看|查|访问|打开|读|进|登录)/u.test(target.description)) return deniedStart
    const savedName = prior?.siteName ?? currentTarget()?.site_name
    if (previous || url || (site && site !== savedName)) return deniedStart
    if (savedName && !site) return '请沿用本次对话中已明确的站点，传 site_name=' + JSON.stringify(savedName) + ' 和用户指定的 environment。'
    return
  }
  if (target.urls.size || named) {
    if (previous != null || target.urls.size && !target.urls.has(url) || !target.urls.size && url || site && !named) return deniedStart
  } else if (login || previous != null) {
    const saved = currentTarget()
    if (!saved || !runFormat.test(saved.run_id)) return '当前对话没有已绑定的登录站点，请询问用户站名或网址。'
    if (!continuesLogin(target.description,saved.site_name)) return '请只使用本次用户指明的站名或网址启动任务。'
    // 带临时参数的入口只按运行号恢复，不在提示或普通工具参数中重现。
    prior = {url:publicAddress(saved.entry_url),siteName:saved.site_name,environment:saved.environment}
    if (args.environment && prior.environment && environmentName(args.environment) !== environmentName(prior.environment)) {
      return '沿用原运行时请保留该部署的环境；要换部署，请按用户指定的站点和环境另开任务。'
    }
    if (previous != null) {
      if (previous !== saved.run_id || url || site) return deniedStart
    } else if (url ? url !== prior.url || site && site !== prior.siteName : !site || site !== prior.siteName) {
      return '请用 atlas_start_task 沿用本次对话已绑定的目标，传 previous_run_id="' + saved.run_id
        + '"，省略 url、site_name 和 environment，保留原业务和身份参数。'
    }
  } else {
    if (previous != null || site || url || args.environment) return deniedStart
    if (!target.description.trim() || args.mode === 'explore') return deniedStart
  }
  // “测试 <网址> 的查询”中首词是动作；保留用户明确给出的“测试环境”等部署限定。
  const scope = args.mode === 'test' ? target.description.replace(/^(\s*(?:请|帮我|请帮我)?)测试\s+(?=\uFFFC)/u,'$1') : target.description
  const description = site ? scope.replace(site,' ') : scope
  const label = args.environment ?? unlabelled
  if (args.environment === unlabelled && !description.includes(unlabelled)) return deniedStart
  if (!environmentAllowed(description,label) && !(prior?.environment && (previous || site && site === prior.siteName || url && url === prior.url)
      && args.environment && environmentAllowed(description,unlabelled) && environmentName(prior.environment) === environmentName(label))) {
    const labels = standardEnvironments.filter(value => description.includes(value + '环境') && environmentAllowed(description,value))
    if (labels.length === 1) return '请保留原入口和业务要求，传 environment="' + labels[0] + '环境"。站名只填在 site_name，不要并入环境名。'
    return deniedStart
  }
}

// 环境卡仅展示该次工具返回的环境候选，拒绝在普通问答中混入私密字段。
function matchesQuestion(pending, questions) {
  if (!pending || pending.answered || pending.asking || !Array.isArray(questions) || questions.length !== 1) return false
  const [question] = questions
  if (question?.id !== pending.questionId || question.multi_select || !Array.isArray(question.options)) return false
  // 普通问答卡会进入对话和模型请求，只在本机凭据卡收集账号和口令。
  const visibleCopy = [question.question, question.header, ...question.options.map(option => option?.description)].join(' ')
  if (/(?:账[号户]|帐[号户]|帐号|用户名|密码|口令|凭据|验证码|密钥|\b(?:password|passwd|credential|username|token|secret|otp|account)s?\b)/iu.test(visibleCopy)) return false
  const options = new Set(question.options.map(option => option?.label))
  return question.options.length === pending.labels.length && pending.labels.every(label => options.has(label))
}

// 宿主按可信的待选来源确认 header；客户端据此区分选站、已有环境及首次命名环境。
function questionHeader(pending) {
  if (pending.questionId === 'site') return 'Atlas 站点'
  return pending.allowCustom ? 'Atlas 首次环境' : 'Atlas 环境'
}

// 真人可在紧接着的消息里直接回复唯一候选环境；普通新任务不会继承待选操作。
function replyChoice(words, pending) {
  const reply = words.trim().replace(/^(?:我选(?:择)?|选(?:择)?|用|就用)\s*/u, '').replace(/[。！!]$/u, '').trim()
  if (pending.questionId === 'site') {
    const matches = pending.targets.filter(target => target.label === reply || target.site_name?.toLowerCase() === reply.toLowerCase())
    return matches.length === 1 ? matches[0].label : undefined
  }
  return pending.labels.find(label => environmentName(reply) === environmentName(label))
}

// 所有重放都保留发起时的登录、身份及环境；本轮真人选择只改变目标部署。
function sameStartOptions(original, call) {
  return environmentName(original.environment ?? '') === environmentName(call.environment ?? '')
    && original.login === call.login && original.method === call.method
    && original.newAccount === call.newAccount && original.accountNumber === call.accountNumber
    && original.accountLabel === call.accountLabel && original.accountRef === call.accountRef
    && sameExplorationOptions(original, call)
}

// 候选卡和多站执行沿用原目标及预算，每个部署仍开启自己的运行。
function sameExplorationOptions(original, call) {
  return original.mode === call.mode && original.goal === call.goal && original.maxSteps === call.maxSteps
    && original.maxSeconds === call.maxSeconds && original.resumeRun === call.resumeRun
}

// 通过已授权分派的 callId 识别后端结构化结果，与网页标题、助手文本及其他工具输出隔离。
function siteResult(state, event) {
  const message = event.data.message
  const call = state.grant?.calls.get(message?.toolCallId)
  if (!call) return
  state.grant.calls.delete(message.toolCallId)
  const pending = state.pending
  if (call.name === ask) {
    if (!pending || call.pending !== pending) return
    pending.asking = false
  }
  if (event.data.error !== undefined || message.isError) return
  const text = message.content?.find(part => part.type === 'text')?.text
  let result
  try { result = JSON.parse(text) } catch { return }
  if (!result || typeof result !== 'object') return
  if (pending?.used && [startTask,browserStep].includes(call.name)) delete state.pending
  if (call.name === ask) {
    const answer = result.answers?.find(item => item.id === pending.questionId)
    if (!answer) return
    pending.answered = true
    delete pending.problem
    if (answer?.selected?.length === 1 && !answer.custom && pending.labels.includes(answer.selected[0])) {
      pending.selected = answer.selected[0]
    } else if (pending.allowCustom && !answer.selected?.length && typeof answer.custom === 'string'
        && /^[\p{L}\p{N}_ -]{1,40}$/u.test(answer.custom.trim())) {
      pending.selected = answer.custom.trim()
    } else if (answer.custom || answer.selected?.length) {
      // 有输入却未匹配，与主动跳过分开处理；原操作保留到收到有效选择为止。
      pending.answered = false
      pending.problem = pending.allowCustom ? '环境名称请使用 1 至 40 个文字、数字、空格、下划线或连字符。' : '请从原卡片的候选项中选择。'
    }
    return
  }
  if (call.name === startTask && ['site_targets','ambiguous_site'].includes(result.status)) {
    const targets = result.targets
    if (!Array.isArray(targets) || targets.some(item => !item || !runFormat.test(item.deployment_id)
        || typeof item.label !== 'string' || !item.label || typeof item.environment !== 'string'
        || (call.environment && environmentName(call.environment) !== environmentName(item.environment))
        || (call.names && !call.names.some(name => name.toLowerCase() === item.site_name?.toLowerCase())))) return
    if (new Set(targets.map(item => item.label)).size !== targets.length
        || new Set(targets.map(item => item.deployment_id)).size !== targets.length) return
    if (call.allSites && result.status === 'site_targets') {
      if (!call.names && /(?:两|2)个?(?:站点|网站|站|(?:测试|生产|开发|预发)(?:环境|站点|站))/u.test(state.grant.words) && targets.length !== 2) {
        state.batchProblem = '登记的候选数量与“两站”不符，请让用户明确站名后再逐站办理。'
        return
      }
      state.batch = {...call, targets:new Map(targets.map(item => [item.deployment_id,item]))}
    } else if (!call.allSites && result.status === 'ambiguous_site' && targets.length > 1) {
      // 只给环境的错误调用可能把点名的多站任务误带进单选。用真实候选和原话核对，仍须重新申请多站清单。
      const grant = state.grant
      const description = grant.target.description
      const names = targets.map(item => item.site_name).filter(site => namedIn(description, site))
      const scope = {environment:call.environment, all_sites:true}
      if (names.length) scope.site_names = names
      if (!call.siteName && !call.url && !call.previous && !call.accountRef && batchRequest(description,scope)) {
        grant.batchRetry = {...call, names}
        grant.targetCorrection = '用户要求多站，单选会丢失目标。请重新调用 atlas_start_task，保留原操作，目标参数用 '
          + JSON.stringify(scope) + '，原话中另有点名的未登记站也应列入 site_names。'
        return
      }
      state.pending = {...call, questionId:'site', labels:targets.map(item => item.label), targets, answered:false, asking:false}
    }
    return
  }
  const sameName = call.siteName && typeof result.site_name === 'string' && result.site_name.toLowerCase() === call.siteName.toLowerCase()
  // 按名选环境时绑定原站点及给定地址；只给网址的登录请求只需补首次缺失的环境。
  const calledUrl = call.url
  const parseAddress = call.name === startTask ? taskAddress : publicAddress
  const sameUrl = calledUrl && typeof result.url === 'string' && parseAddress(result.url) === calledUrl
  const needsEnvironment = [startTask, browserStep].includes(call.name) && result.status === 'needs_environment'
  // 运行库可只返回候选环境；真实工具调用已绑定运行及字段，带参数的入口也不会因摘要化而失去卡片。
  const fromBrowser = call.name === startTask || call.name === browserStep && call.runId === state.grant.run
  const namedTarget = sameName && (!result.url || !calledUrl || sameUrl)
  const addressOnly = !call.siteName && !result.site_name && sameUrl
  if ((result.status === 'ambiguous' && (namedTarget || fromBrowser) || needsEnvironment && (namedTarget || addressOnly || fromBrowser))
      && Array.isArray(result.environments) && result.environments.length > 1
      && result.environments.every(label => typeof label === 'string' && /^[\p{L}\p{N}_ -]{1,40}$/u.test(label))) {
    state.pending = { ...call, questionId:'environment', labels:result.environments, allowCustom:needsEnvironment, answered:false, asking:false }
    return
  }
  if (call.name === browserStep || call.name === finishTask) return
  const environment = result.deployment?.environment ?? result.environment
  if (typeof environment === 'string' && (!call.environment || environmentName(environment) === environmentName(call.environment))
      && (result.run_id || result.status === 'updated')) {
    state.last = { siteName: call.siteName ?? call.chosenSite ?? result.site_name ?? null, url:call.url, environment }
  }
}

// 只按当前会话真实消息授权和登记报告。宿主归档或销毁会话时撤销该会话的执行权。
export function apply(ctx, {checkBinding = browserBinding, lookupTarget = lastBrowserTarget, checkAccountRef = ownsAccountRef, input} = {}) {
  const bindCard = privateCards(ctx,input)
  const sessions = new WeakMap()
  const opening = new Map()
  const closing = new Map()
  // 迟到的启动结果可能在第一次查库之后才绑定。用原时间补查，等待两次清理都完成再解除归档。
  function stopBrowsers(id,cutoff,late = false) {
    const previous = closing.get(id)
    if (!late && previous?.archived) return
    const pending = bindCard.dispose(id,cutoff,late).catch(() => {
      console.warn('Atlas 未能确认此会话的浏览器已全部停止，请核实运行记录。')
    })
    const task = Promise.all([previous?.task,pending]).finally(() => {
      if (closing.get(id)?.task === task) closing.delete(id)
    })
    closing.set(id,{task,archived:!late || previous?.archived})
  }
  // 即使本轮已经结束，仍保留宿主已放行且尚未返回的启动调用。销毁和归档重合时只认首次截止时间。
  function stopSession(id,session) {
    if (session) sessions.delete(session)
    const cutoff = Date.now()
    for (const start of opening.values()) {
      if (start.session.id === id && (!session || start.session === session)) start.disposedAt ??= cutoff
    }
    stopBrowsers(id,cutoff)
  }
  ctx.on('session/disposed', session => stopSession(session.id,session))
  // 此事件只在工作区完成归档写入后触发。写队列中先登记，解除归档才等待同一会话的停止通知。
  ctx.on('workspace/session-archived', ({sessionId}) => stopSession(sessionId,ctx.sessions.get(sessionId)))
  ctx.on('workspace/session-unarchiving', ({sessionId}) => closing.get(sessionId)?.task)
  ctx.on('dispose', () => Promise.allSettled([...closing.values()].map(item=>item.task)))
  // DSH 在写入会话消息前发布最终回执。只有原执行标识、会话和调用全部一致时才绑定，迟到回执只做清理。
  ctx.on('tools/result', (execution,result) => {
    const start = opening.get(execution.token)
    if (!start || execution.name !== startTask || start.session !== execution.agent?.session
        || start.callId !== execution.callId) return
    opening.delete(execution.token)
    if (result.isError !== false) return
    let record
    try { record = JSON.parse(result.content?.find(part=>part.type === 'text')?.text) }
    catch { return }
    if (!runFormat.test(record?.run_id) || !['running','waiting'].includes(record.status)
        || !checkBinding('bind_browser',start.session.id,record.run_id)) return
    if (start.disposedAt !== undefined) stopBrowsers(start.session.id,start.disposedAt,true)
    else start.call.boundRun = record.run_id
  })
  ctx.on('session/event', (session, event) => {
    const state = sessions.get(session) ?? {}
    sessions.set(session, state)
    if (event.type === 'turn/start' || event.type === 'turn/end') {
      if (event.type === 'turn/start') state.turn = event.seq
      delete state.grant
      return
    }
    if (event.type === 'tool/result') {
      const message = event.data.message
      const call = state.grant?.calls.get(message?.toolCallId)
      if (call?.name === getRun && !message.isError && event.data.error === undefined) {
        let record
        try { record = JSON.parse(message.content?.find(part => part.type === 'text')?.text) }
        catch { return }
        if (record?.run_id === call.runId && record.test?.report_text && record.finished_at) {
          bindCard.report(session.id, state.turn, record.run_id)
        }
        return
      }
      if (call?.name === projectKnowledge) {
        // 请求在途时禁止并发重复写。只有明确未保存的回执才释放这条原话，允许修正参数。
        state.grant.calls.delete(message.toolCallId)
        let result
        try { result = JSON.parse(message.content?.find(part=>part.type==='text')?.text) }
        catch { return }
        if (['needs_attention','blocked','not_found'].includes(result?.status)) {
          state.grant.remembered.delete(call.ruleKey)
        }
        return
      }
      const batchStart = message?.toolCallId && call?.id && state.batch?.starting === message.toolCallId
      if (batchStart) {
        delete state.batch.starting
        state.batch.targets.delete(call.id)
      }
      if (call && [startTask,browserStep,finishTask].includes(call.name) && !message.isError && event.data.error === undefined) {
        let record
        try { record = JSON.parse(message.content?.find(part => part.type === 'text')?.text) } catch { /* 缺少结构化运行结果。 */ }
        if (record && runFormat.test(record.run_id) && (call.name === startTask || record.run_id === call.runId)) {
          if (call.name === startTask && ['running','waiting'].includes(record.status)) {
            if (call.boundRun !== record.run_id) return
            if (call.resumeRun) void bindCard.close(session.id, call.resumeRun)
            if (state.run !== record.run_id) {
              delete state.renderRun
              delete state.renderReplies
            }
            state.grant.run = record.run_id
            state.run = record.run_id
            state.testing = call.mode === 'test'
            state.testRestriction = state.testing && testRestriction(state.grant.words)
            state.restoreRun = state.testing && state.grant.words.match(/(?:恢复来源运行号|restore_run_id)\s*[=：:]?\s*([a-f0-9-]{36})/u)?.[1]
            delete state.lastTest
            if (batchStart) state.batch.activeRun = record.run_id
            if (call.anonymous) {
              state.publicRuns ??= new Set()
              state.publicRuns.add(record.run_id)
            }
          }
          if (state.grant.run === record.run_id && record.needs_account_input === true) bindCard(session.id, record.run_id)
          if (state.run === record.run_id && ['running','waiting'].includes(record.status)) {
            if (record.waiting_for_render === true) state.renderRun = record.run_id
            else if (record.observation) delete state.renderRun
          }
          if (state.run === record.run_id && (call.name === browserStep || call.name === finishTask)) {
            if (call.name === browserStep && record.recovery === 'stop_retry') state.grant.pauseRun = record.run_id
            state.waitingForCode = record.needs_verification_code === true && record.needs_account_input === true
            state.waitingForUser = record.needs_human_verification === true && !state.renderRun
            // 仅原运行的真实工具回执能转交卡片中点下的重发授权。页面观察中的文字不能授权重发。
            if (record.status === 'running' && record.code_resend_requested === true) {
              state.grant.resendRun = record.run_id
            }
          }
          const closed = ['read','authenticated','blocked','error'].includes(record.status)
          if (closed) void bindCard.close(session.id, record.run_id)
          if (closed && state.run === record.run_id && record.test?.report_text) {
            bindCard.report(session.id, state.turn, record.run_id)
          }
          if (state.run === record.run_id && closed) {
            if (state.testing && record.test) state.lastTest = record.run_id
            state.publicRuns?.delete(record.run_id)
            delete state.run
            delete state.testing
            delete state.waitingForUser
            delete state.waitingForCode
            delete state.renderRun
            delete state.renderReplies
            delete state.grant.run
          }
        }
      }
      return siteResult(state, event)
    }
    if (event.type !== 'user/message' || event.data.source.kind !== 'user') return
    delete state.grant
    const { source, content } = event.data
    if (typeof source.rpcId !== 'string' || !source.rpcId || source.principal !== undefined) {
      delete state.pending
      delete state.last
      delete state.batch
      return
    }
    const words = messageText(content)
    const target = messageTarget(words)
    const reply = state.pending && !state.pending.answered && replyChoice(words, state.pending)
    if (reply) {
      state.pending.selected = reply
      state.pending.answered = true
    } else {
      delete state.pending
    }
    state.grant = { words, target, calls:new Map(), prior:state.last, request:actionRequest(words), evidence:evidenceRequest(words) }
    const exploration = explorationIntent(words)
    if (exploration) {
      const run = exploration.run ?? (exploration.action === 'stop_exploration' || state.testing ? state.run : null) ?? lookupTarget(session.id)?.run_id
      if (runFormat.test(run) && checkBinding('owns_browser',session.id,run)) {
        state.grant.exploration = {...exploration, run}
      }
    }
    // 卡片回执和刷新后的明确续办以数据库中绑定的会话为准；聊天里出现另一个运行号不会授予操作权。
    const resume = /^继续浏览器任务\s+([\da-f-]{36})$/iu.exec(words.trim())
    const resumeOwned = resume && runFormat.test(resume[1]) && checkBinding('owns_browser',session.id,resume[1])
    delete state.batchProblem
    // 只把真人独立发出的选择用于已经暂停的原运行；问句、页面文字和暂停前的指令均不授予操作权。
    const choice = !target.urls.size && ['continue_render','cancel_render'].includes(state.grant.request) && !words.includes('-')
    if ((choice || resumeOwned) && !state.run) {
      const saved = lookupTarget(session.id)
      if (saved?.waiting_for_render === true && runFormat.test(saved.run_id) && (!resume || resume[1] === saved.run_id)
          && checkBinding('owns_browser',session.id,saved.run_id)) {
        state.run = state.renderRun = saved.run_id
        // 宿主重建时只恢复库中已绑定的任务。公开读取未记录更细的授权范围，按匿名处理。
        if (saved.run_kind !== 'login') {
          state.publicRuns ??= new Set()
          state.publicRuns.add(saved.run_id)
        }
      }
    }
    const renderReply = (choice || resumeOwned) && state.run && (!resume || resume[1] === state.run)
    const freshRenderReply = renderReply && !state.renderReplies?.has(source.rpcId)
    if (renderReply) {
      state.renderReplies ??= new Set()
      state.renderReplies.add(source.rpcId)
    }
    if (freshRenderReply && state.renderRun === state.run) {
      state.grant.renderAction = resumeOwned ? 'continue_render' : state.grant.request
      state.grant.run = state.run
    } else if (resumeOwned) {
      state.grant.run = state.run = resume[1]
    } else if (state.run && state.testing && adjustsTest(state.grant,state.run)
        && checkBinding('owns_browser',session.id,state.run)) {
      state.grant.run = state.run
    } else if (state.run && state.waitingForCode && !target.urls.size && state.grant.request === 'resend_code') {
      state.grant.run = state.grant.resendRun = state.run
    } else if (state.run && (reply && state.pending?.runId === state.run || state.waitingForUser && !target.urls.size
      && !/(?:暂停|停止|取消|不要继续|别继续|查询运行|查看运行|另一个任务)/u.test(words))) {
      state.grant.run = state.run
    }
    if (!state.grant.run || state.grant.run !== state.batch?.activeRun) delete state.batch
    delete state.last
  })

  // DSH 的单调守卫位于所有可扩展预执行策略之后，其拒绝结果不会再进入 MCP 转发。
  ctx.tools.guard(execution => {
    const { name, arguments: args } = execution
    if (![startTask,browserStep,finishTask,getRun,projectKnowledge,openSite,updateSite,loginSite,readDemo,ask].includes(name)) return
    const session = execution.agent?.session
    const state = sessions.get(session)
    const grant = state?.grant
    if (name === getRun) {
      // 回查仍走原有只读工具。只有本人点名或原对话验证过的运行，才可把对应现场图挂到这一轮。
      if (grant && execution.callId && runFormat.test(args?.run_id)
          && (grant.words.includes(args.run_id) || state.lastTest === args.run_id || grant.run === args.run_id)) {
        grant.calls.set(execution.callId,{name,runId:args.run_id})
      }
      return
    }
    if (!grant) return name === loginSite ? deniedLogin : denied
    if ([startTask,openSite,loginSite,readDemo,browserStep,finishTask].includes(name)
        && !(name === browserStep && ['stop_tests','stop_exploration'].includes(args?.action))) {
      if (grant.evidence.local) return grant.evidence.recheck ? recheckHelp : '用户要求依据已有证据，请用 get_run 回查，不能访问页面。'
      if (planOnly(grant.words)) return '用户只要求规划，请直接在对话中给出测试计划。'
    }
    if (name === readDemo) return
    if (name === loginSite) {
      return configuredLoginAllowed(grant.words) && !grant.target.urls.size ? undefined : deniedLogin
    }
    if (name === projectKnowledge) {
      if (grant.evidence.recheck && (args?.action === 'remember_expectation' || args?.recheck_step != null)
          && (args?.action !== 'remember_expectation' || !args.rule || !Number.isSafeInteger(args.recheck_step) || args.recheck_step < 1)) {
        return recheckHelp
      }
      if (!args || !runFormat.test(args.run_id) || !knowledgeIntent(grant,args)) return denied
      const currentTest = (args.rule || grant.evidence.recheck) && (state.testing && state.run === args.run_id || state.lastTest === args.run_id)
        && !grant.target.urls.size && continuesLogin(grant.target.description)
        && !/环境|切换|另一个|其他运行|其他任务|账号|[\da-f-]{36}/iu.test(grant.words)
        && checkBinding('owns_browser',session.id,args.run_id)
      const bound = grant.run === args.run_id || grant.words.includes(args.run_id) || currentTest
      const saved = !bound && lookupTarget(session.id)
      if (bound || (saved?.run_id === args.run_id && checkBinding('owns_browser',session.id,args.run_id)
          && (!grant.target.urls.size || grant.target.urls.has(publicAddress(saved.entry_url)))
          && (/(?:这个|当前|刚才|上次|本站)/u.test(grant.words) || (saved.site_name && namedIn(grant.target.description,saved.site_name))
              || /^(?:请|帮我)?\s*(?:查看|看|导出)\s*(?:已学|已保存的|项目)?知识[。！!]?$/u.test(grant.words.trim())))) {
        if (args.action === 'remember_expectation') {
          grant.remembered ??= new Set()
          const ruleKey = expectationKey(args)
          grant.remembered.add(ruleKey)
          if (execution.callId) grant.calls.set(execution.callId,{name,ruleKey})
        }
        return
      }
      return '请使用当前会话已确认的目标运行，或使用用户明确提供的运行号查看知识。'
    }
    const pending = state.pending
    const chooseMessage = pending ? `${pending.questionId === 'site' ? chooseSite : choose} header 必须为“${questionHeader(pending)}”。` : choose
    if (name === ask) {
      if (!pending) return grant.targetCorrection ?? '本次工具没有返回待选环境。请先按用户指定的目标调用 atlas_start_task；如果已经取得运行号，继续原任务。'
      if (!matchesQuestion(pending, args?.questions) || args.questions[0].header !== questionHeader(pending)) {
        return chooseMessage + ' 题干只询问目标，选项可仅填 label。'
      }
      pending.asking = true
      grant.calls.set(execution.callId, { name, pending })
      return
    }
    if (!args || (args.environment != null && typeof args.environment !== 'string')) return denied
    const browserAction = name === browserStep || name === finishTask
    const address = name === startTask ? taskAddress : publicAddress
    const call = {name,siteName:args.site_name ?? null,url:args.url == null ? null : address(args.url),
      environment:args.environment ?? null,newAccount:args.new_account ?? false,accountNumber:args.account_number,accountLabel:args.account_label,
      accountRef:args.account_ref,anonymous:pending?.anonymous ?? publicOnly(grant.target.description),
      login:args.login ?? false,method:args.login_method,previous:args.previous_run_id,
      allSites:args.all_sites ?? false,names:args.site_names,id:args.deployment_id,
      mode:args.mode ?? 'task',goal:args.goal ?? null,maxSteps:args.max_steps ?? null,maxSeconds:args.max_seconds ?? null,
      resumeRun:args.resume_run_id ?? null,
      runId:args.run_id,action:args.action,username:args.username_ref,password:args.password_ref}
    if (browserAction) {
      if (args.action === 'plan_function') {
        if ((state.restoreRun || args.functional?.restore_run_id) && state.restoreRun !== args.functional?.restore_run_id) {
          return '恢复原值只能使用用户明确指定的恢复来源运行号，传 functional.restore_run_id，不能改为普通测试。'
        }
        const limits = [state.testRestriction,testRestriction(grant.words)]
        if (limits.includes('readonly')) {
          return '用户明确限定只读，请按当前页面用 plan_tests 核对展示或查询，并注明未做修改。'
        }
        if (limits.some(limit => limit?.edits && !excludesFiles(args.functional,limit))) {
          return '用户禁止上传。请仅选用户明确要求的非文件字段 fields，修改回读用 checks=["edit"]，不能开启对话或文件操作。'
        }
      }
      const stopping = name === browserStep && ['stop_exploration','stop_tests'].includes(args.action)
      if (stopping ? grant.exploration?.action !== 'stop_exploration' || grant.exploration.run !== args.run_id
                   : !runFormat.test(args.run_id) || grant.run !== args.run_id) {
        return stopping ? '停止探索或测试需用户在本对话明确提出。' : '此浏览器任务未在当前对话发起或续办。查询历史请使用 get_run。'
      }
      if (name === browserStep && ['continue_render','cancel_render'].includes(args.action)) {
        if (grant.renderAction !== args.action || state.renderRun !== args.run_id) return '页面暂停后，请依据用户新回复的“继续等待”或“结束等待”操作。'
        delete grant.renderAction
      }
      if (grant.pauseRun === args.run_id && name === browserStep && !['observe','checkpoint','finish_exploration','stop_exploration','stop_tests','check_test','finish_tests'].includes(args.action)) {
        return '相同操作已被执行端重复拒绝。本轮请停止自动操作并说明原因，保留原运行，不要重开或索取身份。'
      }
      if (state.publicRuns?.has(args.run_id) && ['choose_login','credentials','retry_credentials','correct_account','submit_login','request_code','send_code','resend_code'].includes(args.action)) return '用户只要求匿名浏览，此任务跳过账号输入。'
      if (args.action === 'resend_code') {
        if (grant.resent || grant.resendRun !== args.run_id) return '需要用户在本机卡选择重新获取，或在对话明确要求重发。'
        grant.resent = true
      }
      if (name === browserStep && ['choose_login','credentials','retry_credentials','correct_account'].includes(args.action) && !pending && args.environment != null) {
        return '先沿用任务的环境调用，无需自行指定环境。缺少时会展示环境卡。'
      }
    }
    if (name === startTask) {
      // 一次性身份已由启动动作消费，重复启动应指回原运行，不能要求重新发送密码。
      if (!pending && grant.run) return `本次任务已经打开，请用 atlas_browser_step 继续当前运行 ${grant.run}，不要重发身份或换模式。`
      // 环境卡回执可以重试同一引用；首次启动必须在此会话的真人指令中点名本机生成的引用。
      const expected = pending ? pending.accountRef : publicOnly(grant.target.description) ? null
        : grant.words.match(/本机身份引用\s+([0-9a-f-]{36})(?![\da-f-])/iu)?.[1]
      if ((args.account_ref ?? null) !== (expected ?? null)) return '请只传当前消息中的 account_ref，本机按该引用确定身份。'
      if (expected && (!runFormat.test(expected) || args.account_label != null || args.account_number != null || args.new_account || !checkAccountRef(session.id,expected))) {
        return '本机身份引用已失效或不属于当前对话，请在当前消息框重新发送登录指令。'
      }
    }
    if (pending) {
      if (!pending.selected) {
        if (pending.answered) return '已跳过选择，本次操作已停止。'
        return (pending.problem ?? '') + chooseMessage
      }
      const picked = pending.questionId === 'site' && pending.targets.find(item => item.label === pending.selected)
      if (pending.name !== name || pending.siteName !== call.siteName || pending.url !== call.url
          || pending.newAccount !== call.newAccount || pending.accountNumber !== call.accountNumber || pending.accountLabel !== call.accountLabel || pending.login !== call.login
          || pending.method !== call.method || pending.previous !== call.previous
          || pending.runId !== call.runId || pending.action !== call.action || pending.username !== call.username || pending.password !== call.password
          || !sameExplorationOptions(pending,call)
          || (args.url != null && !call.url) || pending.used || call.allSites || call.names != null
          || (picked ? call.id !== picked.deployment_id || !sameStartOptions(pending,call)
                     : call.id !== pending.id || call.environment !== pending.selected)) return denied
      if (picked) call.chosenSite = picked.site_name
      pending.used = true
    } else if (name === startTask) {
      if (state.batchProblem) return state.batchProblem
      if (state.batch) {
        const picked = state.batch.targets.get(call.id)
        if (!picked || !sameStartOptions(state.batch,call) || call.allSites || call.names != null || call.siteName
            || args.url != null || call.previous != null || state.batch.starting) {
          return '请按原清单逐站使用 deployment_id 和原 environment 启动，先完成当前目标；每个目标只启动一次。'
        }
        call.chosenSite = picked.site_name
        call.anonymous = state.batch.anonymous
        state.batch.starting = execution.callId
      } else {
        const retry = grant.batchRetry
        if (retry && (!sameStartOptions(retry,call) || !call.allSites || retry.names.some(site =>
          !Array.isArray(call.names) || !call.names.some(value => typeof value === 'string' && value.toLowerCase() === site.toLowerCase())))) {
          return grant.targetCorrection
        }
        const resuming = grant.exploration?.action === 'resume_exploration' && grant.exploration.run === call.resumeRun
          && call.mode === 'explore' && !call.url && !call.siteName && !call.environment && !call.previous && !call.id
          && !call.allSites && call.names == null && !call.newAccount && call.accountNumber == null && call.accountLabel == null && !call.accountRef
        if (call.resumeRun != null && !resuming) return '续查仅传 mode=explore 和本对话原探索的 resume_run_id，部署和登录方式由原记录确定。'
        const problem = resuming ? undefined : taskStartIssue(grant,args,() => {
          if (!Object.hasOwn(grant,'lastBrowser')) grant.lastBrowser = lookupTarget(session.id)
          return grant.lastBrowser
        })
        if (problem) return problem
        delete grant.batchRetry
        delete grant.targetCorrection
      }
    } else if (!browserAction) {
      if (name === openSite && grant.words.includes('本机身份引用 ')) return '带身份的任务请使用 atlas_start_task。'
      const label = name === openSite ? accountLabel(messageTarget(grant.words,taskAddress).description) : null
      if (isPublicAccountLabel(label)) return '用户已指定本次身份，请使用 atlas_start_task，传 account_label='
        + JSON.stringify(label) + '，并省略 login 和 login_method。'
      if (!authorizedSite(grant, name, args)) return denied
      const sameTarget = grant.prior && (call.siteName ? grant.prior.siteName === call.siteName : call.url === grant.prior.url)
      if (sameTarget && grant.prior.environment !== unlabelled && !call.environment && (name === updateSite || !call.url)) {
        return '上轮已明确该站点的环境。请立即使用相同工具和参数重试，并填写 environment='
          + JSON.stringify(grant.prior.environment) + '。'
      }
    }
    if (execution.callId) {
      grant.calls.set(execution.callId, call)
      if (name === startTask && typeof execution.token === 'symbol') {
        opening.set(execution.token,{session,callId:execution.callId,call})
      }
    }
  })
  ctx.provide('atlasPublicInputGuard', {})
}
