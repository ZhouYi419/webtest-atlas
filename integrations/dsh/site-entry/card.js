// 本机隔离文档不向父页面发送身份数据。仅回传原运行编号与卡片高度。
const params = new URLSearchParams(location.hash.slice(1))
const session = params.get('session'), run = params.get('run')
// 取出卡内控件，字段始终留在本机文档。
const field = id => document.getElementById(id)
const form = document.querySelector('form'), select = field('account'), output = document.querySelector('output')
const methodOptions = [...document.querySelectorAll('[data-method]')]
const names = {password:'密码登录',verification_code:'验证码登录'}
let card, method, quick = false, sending = false
let expiryTimer
// 功能授权卡按内容测量，较矮的屏幕在卡内滚动，保留固定标题和操作区。
const sizeObserver = new ResizeObserver(() => {
  const testing = card?.purpose === 'test_changes'
  const body = document.querySelector('.card-body')
  const extra = testing ? Math.max(0,body.scrollHeight-body.clientHeight) : 0
  const height = Math.ceil(document.querySelector('main').getBoundingClientRect().height) + extra + 8
  parent.postMessage({type:'atlas-detail-size',run,height,testing},location.origin)
})
sizeObserver.observe(document.querySelector('main'))
sizeObserver.observe(field('test-scope'))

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

// 当前登录地址、环境及验证码所属身份仅显示在本机卡内。
function showTarget(values) {
  for (const [name,value] of Object.entries(values)) {
    const element = field('target-' + name)
    element.textContent = value || ''
    element.hidden = !value
  }
  field('target').hidden = !Object.values(values).some(Boolean)
}

// 字段旁说明显示站点实际返回的错误或需要用户确认的原因。
function showNote(text, tone = 'info') {
  const note = field('note')
  note.dataset.tone = tone
  note.textContent = text
}

// 请求失败、正在处理和本机回执在同一处显示，并由读屏软件播报。
function showStatus(text, tone = 'info') {
  output.dataset.tone = tone
  output.textContent = text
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
  if (card.purpose === 'receiver' || card.purpose === 'test_changes') {
    field('once-receiver').disabled = sending
    field('remember-receiver').disabled = sending
    return
  }
  if (card.purpose === 'verification_code') {
    const expired = card.code_error === 'expired'
    const invalid = card.code_error === 'invalid'
    const resend = field('resend-code'), cancel = field('skip')
    field('code-field').hidden = expired
    field('code').required = !expired
    field('code').setAttribute('aria-invalid',String(invalid))
    showNote(expired ? '站点提示验证码已过期。' : invalid ? '站点提示验证码不正确，请重新输入。' : '', 'error')
    field('login-submit').hidden = expired
    field('login-submit').disabled = sending || expired || !field('code').value.trim()
    field('login-submit').textContent = '提交并登录'
    resend.hidden = !card.can_resend
    resend.className = expired ? 'primary' : 'link-button'
    // 过期时重发成为主操作，键盘顺序与按钮的显示位置一致。
    if (expired && resend.previousElementSibling !== cancel) cancel.after(resend)
    if (!expired && resend.nextElementSibling !== cancel) cancel.before(resend)
    return
  }
  const selected = card.accounts.find(item => item.id === select.value)
  const fresh = select.value === ''
  const chooseMethod = !quick && !card.fixed_method && card.methods.length > 1
  const chooseAccount = !quick && !card.selected && !card.new_account && card.accounts.length > 0
  field('methods').hidden = !chooseMethod
  for (const option of methodOptions) {
    option.closest('label').hidden = !card.methods.includes(option.dataset.method)
    option.checked = method === option.dataset.method
  }
  field('choices').hidden = !chooseAccount
  const showSummary = quick || card.selected || (!chooseMethod && method)
  const summary = field('summary')
  summary.hidden = !showSummary
  const showIdentity = selected && (card.selected || quick) && !card.edit_identifier
  summary.querySelector('strong').textContent = [
    showIdentity && (selected.alias || '账号 ' + selected.number),
    (!chooseMethod || quick) && names[method],
  ].filter(Boolean).join(' · ')
  summary.querySelector('small').textContent = showIdentity ? selected.label : ''
  summary.querySelector('.option-icon').hidden = !showIdentity
  summary.querySelector('.reuse-status').hidden = !quick
  const askName = !quick && Boolean(method || card.identifier_step) && (fresh || card.edit_identifier)
  const askPassword = !quick && method === 'password' && (fresh || (selected && (card.need_password || !selected.has_password)))
  field('name').hidden = !askName
  field('secret').hidden = !askPassword
  field('alias-field').hidden = !askName || Boolean(card.requested_label) || card.edit_identifier
  field('username').required = askName
  field('password').required = Boolean(askPassword)
  field('name-label').textContent = method === 'verification_code' ? '手机号或邮箱' : '账号'
  field('password-label').textContent = card.retry_password ? '重新输入密码' : '密码'
  field('password').setAttribute('aria-invalid',String(Boolean(card.retry_password)))
  field('username').setAttribute('aria-invalid',String(Boolean(card.identifier_error)))
  const note = card.identifier_error ? '请核对站点提示并更正账号。更换账号需重新确认凭据。'
    : card.retry_password ? '登录未通过，请核对本次登录信息。'
    : card.confirm_origin ? '登录页面已切换，请确认允许在上方地址使用所选身份。'
    : card.unavailable_method ? '当前页面没有显示' + (names[card.unavailable_method] || '指定方式') + '，可改用下列方式。' : ''
  showNote(note,card.retry_password || card.identifier_error ? 'error' : card.confirm_origin ? 'warning' : 'info')
  field('change-choice').hidden = !quick
  field('login-submit').textContent = quick ? '沿用并登录' : card.unavailable_method && method ? '改用' + names[method]
    : card.confirm_origin ? '确认此登录页面' : card.identifier_step ? '继续'
    : method === 'verification_code' ? '获取验证码' : '继续登录'
  field('login-submit').disabled = sending || (!method && !card.identifier_step) || select.value === 'choose'
}

// 接收方只从本机运行的真实请求取得。卡片没有可修改站点或者用途的字段。
function receiverCard() {
  const issue = card.use === 'issue'
  showTarget({site:card.site_name,environment:card.environment,host:'',account:issue ? '发送验证码' : names[card.method] || '登录'})
  field('emblem').dataset.icon = 'receiver'
  field('title').textContent = issue ? '允许这个地址发送验证码吗？' : '允许向这个地址提交登录信息吗？'
  field('receiver-source').textContent = card.source
  field('receiver-target').textContent = card.target
  field('receiver-impact').textContent = issue
    ? '将向接收方提交手机号或邮箱，请求发送验证码。'
    : '将向接收方提交' + (card.method === 'verification_code' ? '登录账号和验证码' : '登录账号和密码') + '。请先确认这是该站点使用的登录服务。'
  field('receiver-note').textContent = '选择「记住并允许」后，本机在此环境使用该地址' + (issue ? '发码' : '登录') + '时不再询问。'
  field('skip').textContent = '拒绝'
  field('remember-receiver').textContent = '记住并允许'
  field('once-receiver').textContent = '仅允许本次'
  if (card.changed) showNote('接收方已变更，之前的授权不适用于这个地址。','warning')
  field('skip').focus()
}


// 只展示当前运行真实识别的业务对象。站点文案经 textContent 输出，不能修改授权字段。
function testCard() {
  document.querySelector('main').classList.add('scope-card')
  showTarget({site:card.site_name, environment:card.environment, host:new URL(card.source).host, account:card.account_label})
  field('emblem').dataset.icon = 'receiver'
  field('title').textContent = card.production ? '允许本次修改生产数据吗？' :
    card.conversation ? '允许发送测试消息吗？' : '允许修改测试数据吗？'
  field('test-object').textContent = card.module + ' · ' + card.target
  field('test-action').textContent = card.restore_run_id
    ? '仅恢复「' + card.fields.join('、') + '」并重新核对。来源运行 ' + card.restore_run_id
    : card.conversation
    ? '在「' + card.fields.join('、') + '」发送两轮合成消息，核对同一会话中的回复。'
    : '测试' + card.fields.join('、') + '。' + (card.automatic ? '更改时会自动保存。' : '提交后重读，输入或失焦也可能保存。') +
      (card.upload ? '选择文件时可能立即上传。' : '')
  field('test-count').textContent = card.depth + '测试 · 查看 ' + card.count + ' 项操作'
  field('test-operations').replaceChildren(...card.operations.map(name => {
    const li = document.createElement('li')
    li.textContent = name
    return li
  }))
  field('test-receiver').textContent = card.receiver + (card.explicit_target ? '' : '（仅限同源且字段匹配的请求）')
  field('test-recovery').textContent = card.restore_run_id
    ? '已核对原账号、记录和上次测试样本。发现其他修改就停止。'
    : card.conversation
    ? '测试消息可能留在业务会话中，不会自动删除历史。'
    : '逐项还原并复查，发现其他修改就停止。' + (card.upload ? '服务器可能留存临时文件。' : '')
  field('test-note').textContent = card.remember ? '仅同站、同环境、同账号、同对象和操作可复用。' : ''
  field('skip').textContent = '仅只读'
  field('remember-receiver').hidden = !card.remember || card.production
  field('remember-receiver').textContent = '记住并允许'
  field('once-receiver').textContent = '仅允许本次'
  const warnings = []
  if (card.production) warnings.push('生产数据将短时改变，其他用户可能看到变化。仅授权本次。')
  if (card.prior) warnings.push('同一对象上次有待核实的变更。请先核对当前数据，本次不会沿用旧授权。')
  if (warnings.length) showNote(warnings.join(''),'warning')
  field('skip').focus({preventScroll:true})
}

// 使用服务端给出的实际截止时间。后台标签可能暂停计时，提交时还要再次检查。
function expire(reason) {
  clearTimeout(expiryTimer)
  if (card?.purpose === 'test_changes') {
    card.expired = true
    const budget = Date.now() >= Date.parse(card.deadline_at)
    field('remember-receiver').hidden = true
    field('once-receiver').hidden = budget
    field('once-receiver').textContent = '重新核对'
    field('skip').textContent = budget ? '查看已执行项' : '仅只读'
    field('title').textContent = '原授权请求已失效'
    showNote('')
    showStatus(reason || '本轮测试已到期，未放行写入。','warning')
    return
  }
  if (card?.purpose === 'receiver') {
    card.expired = true
    field('remember-receiver').hidden = true
    field('once-receiver').textContent = '重新检查页面'
    field('skip').textContent = '结束本次'
    field('receiver-impact').textContent = ''
    field('receiver-note').textContent = ''
    field('title').textContent = '原请求已失效'
    showStatus(reason || '原请求未放行，不会自动重发。','warning')
    return
  }
  card = null
  form.reset()
  for (const id of ['methods','choices','summary','name','secret','alias-field','code-field','actions']) field(id).hidden = true
  showNote('')
  showStatus(reason || '探索时间已到，未接收输入。可在对话中继续探索，已有发现会保留。','warning')
}

// 获取当前待办，业务授权和认证共用操作区，不共用私有字段。
async function load() {
  clearTimeout(expiryTimer)
  card = await request('card')
  // 同一运行可以从账号卡切到验证码卡，换卡时清空上一张的私有输入与状态。
  form.reset()
  for (const id of ['username','password','code']) field(id).required = false
  for (const id of ['methods','choices','summary','name','secret','alias-field','code-field','change-choice','resend-code']) field(id).hidden = true
  showNote('')
  if (card.status !== 'input') {
    field('actions').hidden = true
    showStatus(card.reason || '此任务已更新。可在对话按运行 ID 查看结果。')
    return
  }
  const receiver = card.purpose === 'receiver'
  const testing = card.purpose === 'test_changes'
  document.querySelector('main').classList.toggle('scope-card',testing)
  document.querySelector('main').classList.toggle('receiver-card',receiver || testing)
  for (const id of ['shield','once-receiver','remember-receiver']) field(id).toggleAttribute('hidden', !receiver && !testing)
  field('receiver').hidden = !receiver
  field('test-scope').hidden = !testing
  field('private-note').hidden = receiver || testing
  field('skip').textContent = '取消'
  field('actions').hidden = false
  field('skip').disabled = false
  field('login-submit').hidden = receiver || testing
  showStatus('')
  if (receiver) receiverCard()
  if (testing) testCard()
  if (card.deadline_at) {
    const remaining = Date.parse(card.deadline_at) - Date.now()
    if (remaining <= 0) return expire()
    expiryTimer = setTimeout(() => { if (!sending) expire() }, remaining)
  }
  if (receiver || testing) return
  field('emblem').dataset.icon = card.purpose === 'verification_code' ? 'otp' : 'lock'
  if (card.purpose === 'verification_code') {
    showTarget({site:card.site_name,environment:card.environment,host:card.url,account:card.account_label})
    field('private-note').textContent = '验证码仅在本机处理'
    field('title').textContent = card.code_error === 'expired' ? '验证码已过期' : '输入登录验证码'
    render()
    const focus = card.code_error === 'expired' ? (card.can_resend ? 'resend-code' : 'skip') : 'code'
    field(focus).focus()
    return
  }
  field('title').textContent = card.site_name ? '登录' + card.site_name : '登录站点'
  showTarget({site:'',environment:card.environment,host:card.url,account:''})
  field('private-note').textContent = '账号与密码仅在本机处理'
  loadAccounts()
  const recommended = card.accounts.find(item => item.id === card.recommended)
  quick = Boolean(!card.selected && !card.explicit_method && !card.new_account && !card.restricted_accounts &&
    !card.unavailable_method && recommended && card.methods.includes(recommended.last_method))
  method = card.fixed_method ?? (quick ? recommended.last_method : card.methods.length === 1 ? card.methods[0] : null)
  field('username').value = card.edit_identifier ? card.accounts.find(item => item.id === card.selected)?.label || '' : card.requested_username || ''
  field('alias').value = card.requested_label || ''
  field('password').value = ''
  render()
  if (card.edit_identifier) field('username').focus()
}

// 只向父窗口传运行号。业务批准不会提交账号字段，过期选择不能沿用为写入权限。
async function submit(action,decision) {
  if (sending || !card?.card_id) return
  if (decision !== 'review' && action !== 'skip' && card.deadline_at && Date.now() >= Date.parse(card.deadline_at)) return expire()
  const initialFocus = document.activeElement
  const data = {card_id:card.card_id}
  if (card.purpose === 'receiver' || card.purpose === 'test_changes') {
    if (action === 'submit') {
      if (!decision || card.expired && !['review','readonly'].includes(decision)) return
      data.decision = decision
    }
  } else if (action === 'submit' && card.purpose === 'verification_code') {
    if (card.code_error === 'expired' || !form.reportValidity()) return
    data.code = field('code').value.trim()
  } else if (action === 'submit') {
    if ((!method && !card.identifier_step) || select.value === 'choose' || !form.reportValidity()) return
    if (method) data.method = method
    data.reuse = quick
    if (select.value && !card.edit_identifier) data.account = select.value
    else {
      data.username = field('username').value
      if (field('alias').value.trim()) data.alias = field('alias').value.trim()
    }
    if (field('password').required) data.password = field('password').value
  }
  let restoreFocus = false
  sending = true
  form.setAttribute('aria-busy','true')
  for (const control of form.elements) control.disabled = true
  parent.postMessage({type:'atlas-input-busy',run,busy:true},location.origin)
  showStatus(action === 'resend' ? '正在重新获取…' : '正在处理…')
  try {
    const result = await request(action,data)
    if (result.status === 'expired') return expire(result.reason)
    if (!result.run_id) {
      if (result.status === 'save_failed') field('remember-receiver').textContent = '重试保存'
      if (result.status === 'stale_card') await load()
      showStatus(result.reason || '本机接收失败，请重试。','error')
      restoreFocus = result.status !== 'stale_card'
      return
    }
    field('username').value = field('password').value = field('alias').value = field('code').value = ''
    if (result.needs_account_input) {
      await load()
      showStatus(result.reason || '')
      return
    }
    clearTimeout(expiryTimer)
    card = null
    showStatus(result.reason || '已处理')
    parent.postMessage({type:'atlas-detail-complete',run,resumeBrowser:result.resume_browser === true},location.origin)
  } catch {
    showStatus('本机连接中断，请重试。','error')
    restoreFocus = true
  } finally {
    sending = false
    form.removeAttribute('aria-busy')
    for (const control of form.elements) control.disabled = card?.status !== 'input'
    if (card?.status === 'input') render()
    // 就地重试保留用户原先使用的字段或按钮焦点。
    if (restoreFocus && form.contains(initialFocus) && !initialFocus.disabled && !initialFocus.closest('[hidden]')) initialFocus.focus()
    parent.postMessage({type:'atlas-input-busy',run,busy:false},location.origin)
  }
}

// 更换方式时密码始终清空；当前卡内的账号输入可沿用。
for (const option of methodOptions) option.onchange = () => {
  if (!option.checked) return
  method = option.dataset.method
  field('password').value = ''
  render()
}
field('change-choice').onclick = () => {
  quick = false
  render()
  const first = form.querySelector('#methods:not([hidden]) label:not([hidden]) input:checked')
    ?? form.querySelector('#methods:not([hidden]) label:not([hidden]) input, #choices:not([hidden]) select')
  first?.focus()
}
select.onchange = () => {
  field('username').value = field('password').value = field('alias').value = ''
  render()
}
form.onsubmit = event => { event.preventDefault(); submit('submit') }
field('code').oninput = () => render()
field('resend-code').onclick = () => submit('resend')
// 业务卡拒绝后保留只读任务。到期后只查历史，不再提交选择。
field('skip').onclick = () => {
  if (card?.purpose !== 'test_changes') return submit('skip')
  if (card.deadline_at && Date.now() >= Date.parse(card.deadline_at)) {
    return parent.postMessage({type:'atlas-detail-complete',run,resumeBrowser:false},location.origin)
  }
  return submit('submit','readonly')
}
field('remember-receiver').onclick = () => submit('submit','remember')
field('once-receiver').onclick = () => submit('submit',card?.expired ? 'review' : 'once')
load().catch(() => { showStatus('无法读取本机登录任务，请刷新对话重试。','error') })
