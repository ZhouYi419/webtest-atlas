// 本机隔离文档不向父页面发送身份数据。仅回传原运行编号与卡片高度。
const params = new URLSearchParams(location.hash.slice(1))
const session = params.get('session'), run = params.get('run')
const field = id => document.getElementById(id)
const form = document.querySelector('form'), select = field('account'), output = document.querySelector('output')
const methodButtons = [...document.querySelectorAll('[data-method]')]
const names = {password:'密码登录',verification_code:'验证码登录'}
let card, method, quick = false, sending = false
new ResizeObserver(() => {
  const height = Math.ceil(document.querySelector('main').getBoundingClientRect().height) + 8
  parent.postMessage({type:'atlas-detail-size',run,height},location.origin)
}).observe(document.querySelector('main'))

// 仅向已认证的同源本机端点提交需要的字段。重复回执沿用同一张卡的编号。
async function request(action, fields = {}) {
  const response = await fetch('/atlas-private/input',{method:'POST',cache:'no-store',
    headers:{'content-type':'application/json'},body:JSON.stringify({action,session,run,...fields})})
  if (!response.ok) throw new Error()
  return response.json()
}

// 账号称呼可直接点名，实际登录标识只在本机卡内显示。
function accountText(item) {
  return item.alias ? item.alias + ' · ' + item.label : '账号 ' + item.number + ' · ' + item.label
}

// 从卡片给出的候选构造选择框；已点名的身份固定，同名消歧仅展示匹配结果。
function loadAccounts() {
  select.replaceChildren()
  if (!card.selected && card.accounts.length) {
    const prompt = new Option('请选择账号','choose')
    prompt.disabled = true
    select.add(prompt)
  }
  for (const item of card.accounts) select.add(new Option(accountText(item),item.id))
  if (!card.restricted_accounts && !card.selected) select.add(new Option('使用新账号',''))
  select.value = card.selected ?? (card.new_account ? '' : card.restricted_accounts ? 'choose' : card.recommended ?? (card.accounts.length ? 'choose' : ''))
}

// 每次切换只显示当前方式、身份仍缺的字段；明确方式时不能借“沿用”跳过实际验证。
function render() {
  if (card.purpose === 'verification_code') {
    const expired = card.code_error === 'expired'
    field('code-field').hidden = expired
    field('code').required = !expired
    field('code').setAttribute('aria-invalid',String(card.code_error === 'invalid'))
    field('note').textContent = expired ? '站点提示验证码已过期。' : card.code_error === 'invalid' ? '站点提示验证码不正确，请重新输入。' : ''
    field('login-submit').hidden = expired
    field('login-submit').disabled = sending || expired || !field('code').value.trim()
    field('login-submit').textContent = '提交并登录'
    field('resend-code').hidden = !card.can_resend
    return
  }
  const selected = card.accounts.find(item => item.id === select.value)
  const fresh = select.value === ''
  const chooseMethod = !quick && !card.fixed_method && card.methods.length > 1
  const chooseAccount = !quick && !card.selected && !card.new_account && card.accounts.length > 0
  field('methods').hidden = !chooseMethod
  for (const button of methodButtons) {
    button.hidden = !card.methods.includes(button.dataset.method)
    button.setAttribute('aria-pressed',String(method === button.dataset.method))
  }
  field('choices').hidden = !chooseAccount
  const showSummary = quick || card.selected || (!chooseMethod && method)
  const summary = field('summary')
  summary.hidden = !showSummary
  const showIdentity = selected && (card.selected || quick)
  summary.querySelector('strong').textContent = [
    showIdentity && (selected.alias || '账号 ' + selected.number),
    (!chooseMethod || quick) && names[method],
  ].filter(Boolean).join(' · ')
  summary.querySelector('span').textContent = [quick && '上次登录成功',showIdentity && selected.label].filter(Boolean).join(' · ')
  const askName = !quick && Boolean(method || card.identifier_step) && fresh
  const askPassword = !quick && method === 'password' && (fresh || (selected && (card.need_password || !selected.has_password)))
  field('name').hidden = !askName
  field('secret').hidden = !askPassword
  field('alias-field').hidden = !askName || Boolean(card.requested_label)
  field('username').required = askName
  field('password').required = Boolean(askPassword)
  field('name-label').textContent = method === 'verification_code' ? '手机号或邮箱' : '账号'
  field('password-label').textContent = card.retry_password ? '重新输入密码' : '密码'
  const note = card.retry_password ? '站点拒绝了上次的密码，请为当前账号重新填写。'
    : card.confirm_origin ? '登录页面已切换，请确认允许在上方地址使用所选身份。'
    : card.unavailable_method ? '当前页面没有显示' + (names[card.unavailable_method] || '指定方式') + '，可改用下列方式。' : ''
  field('note').textContent = note
  field('change-choice').hidden = !quick
  field('login-submit').textContent = quick ? '沿用并登录' : card.unavailable_method && method ? '改用' + names[method]
    : card.confirm_origin ? '确认此登录页面' : card.identifier_step ? '继续'
    : method === 'verification_code' ? '获取验证码' : '继续登录'
  field('login-submit').disabled = sending || (!method && !card.identifier_step) || select.value === 'choose'
}

// 获取本机待办的当前版本；卡片显示的目标来自该运行实际观察到的登录页面。
async function load() {
  card = await request('card')
  if (card.status !== 'input') {
    output.textContent = '此任务已更新。可在对话按运行 ID 查看结果。'
    return
  }
  // 同一运行可以从账号卡切到验证码卡。换卡时清空上一张的所有私有输入及必填状态。
  form.reset()
  for (const id of ['username','password','code']) field(id).required = false
  for (const id of ['methods','choices','summary','name','secret','alias-field','code-field','change-choice','resend-code']) field(id).hidden = true
  field('skip').disabled = false
  field('login-submit').hidden = false
  if (card.purpose === 'verification_code') {
    field('target').textContent = [card.site_name,card.environment,card.url,card.account_label].filter(Boolean).join(' · ')
    field('title').textContent = card.code_error === 'expired' ? '验证码已过期' : '输入登录验证码'
    render()
    const focus = card.code_error === 'expired' ? (card.can_resend ? 'resend-code' : 'skip') : 'code'
    field(focus).focus()
    return
  }
  field('title').textContent = card.site_name ? '登录' + card.site_name : '登录站点'
  field('target').textContent = card.environment + ' · ' + card.url
  loadAccounts()
  const recommended = card.accounts.find(item => item.id === card.recommended)
  quick = Boolean(!card.selected && !card.explicit_method && !card.new_account && !card.restricted_accounts &&
    !card.unavailable_method && recommended && card.methods.includes(recommended.last_method))
  method = card.fixed_method ?? (quick ? recommended.last_method : card.methods.length === 1 ? card.methods[0] : null)
  field('username').value = card.requested_username || ''
  field('alias').value = card.requested_label || ''
  field('password').value = ''
  field('skip').disabled = false
  render()
}

// 本机卡回执只向父窗口发布运行号；丢失确认时以同一 card_id 再取结果。
async function submit(action) {
  if (sending || !card?.card_id) return
  const data = {card_id:card.card_id}
  if (action === 'submit' && card.purpose === 'verification_code') {
    if (card.code_error === 'expired' || !form.reportValidity()) return
    data.code = field('code').value.trim()
  } else if (action === 'submit') {
    if ((!method && !card.identifier_step) || select.value === 'choose' || !form.reportValidity()) return
    if (method) data.method = method
    data.reuse = quick
    if (select.value) data.account = select.value
    else {
      data.username = field('username').value
      if (field('alias').value.trim()) data.alias = field('alias').value.trim()
    }
    if (field('password').required) data.password = field('password').value
  }
  sending = true
  for (const control of form.elements) control.disabled = true
  parent.postMessage({type:'atlas-input-busy',run,busy:true},location.origin)
  output.textContent = '正在处理…'
  try {
    const result = await request(action,data)
    if (!result.run_id) {
      if (result.status === 'stale_card') await load()
      output.textContent = result.reason || '本机接收失败，请重试。'
      return
    }
    field('username').value = field('password').value = field('alias').value = field('code').value = ''
    if (result.needs_account_input) {
      await load()
      output.textContent = result.reason || ''
      return
    }
    card = null
    output.textContent = result.reason || '已处理'
    parent.postMessage({type:'atlas-detail-complete',run,resumeBrowser:result.resume_browser === true},location.origin)
  } catch {
    output.textContent = '本机连接中断，请重试。'
  } finally {
    sending = false
    for (const control of form.elements) control.disabled = card?.status !== 'input'
    if (card?.status === 'input') render()
    parent.postMessage({type:'atlas-input-busy',run,busy:false},location.origin)
  }
}

// 更换方式时密码始终清空；当前卡内的账号输入可沿用。
for (const button of methodButtons) button.onclick = () => {
  method = button.dataset.method
  field('password').value = ''
  render()
}
field('change-choice').onclick = () => {
  quick = false
  render()
  const first = form.querySelector('#methods:not([hidden]) button:not([hidden]), #choices:not([hidden]) select')
  first?.focus()
}
select.onchange = () => {
  field('username').value = field('password').value = field('alias').value = ''
  render()
}
form.onsubmit = event => { event.preventDefault(); submit('submit') }
field('code').oninput = () => render()
field('resend-code').onclick = () => submit('resend')
field('skip').onclick = () => submit('skip')
load().catch(() => { output.textContent = '无法读取本机登录任务，请刷新对话重试。' })
