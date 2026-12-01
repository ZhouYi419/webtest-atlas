// 隔离文档只使用当前表单与已认证的同源端点；刷新、关闭或切换会话会销毁字段。
const params = new URLSearchParams(location.hash.slice(1))
const session = params.get('session'), run = params.get('run')
const form = document.querySelector('form'), select = document.querySelector('#account')
const username = document.querySelector('#username'), password = document.querySelector('#password')
const output = document.querySelector('output')
let card
// 只发送组件高度，让对话输入框贴合卡片，窄屏换行时随内容扩展。
new ResizeObserver(() => {
  const height = Math.ceil(document.querySelector('main').getBoundingClientRect().height) + 8
  parent.postMessage({type:'atlas-detail-size',run,height},location.origin)
}).observe(document.querySelector('main'))

// 仅将当前任务与显式填写的字段交给本机受保护的输入端点。
async function request(action, fields = {}) {
  const response = await fetch('/atlas-private/input', {method:'POST',cache:'no-store',
    headers:{'content-type':'application/json'},body:JSON.stringify({action,session,run,...fields})})
  if (!response.ok) throw new Error()
  return response.json()
}

// 锁住提交期间的表单，防止同一任务并发切换身份。
function busy(value) {
  for (const control of form.elements) if (control.tagName !== 'OUTPUT') control.disabled = value
}

// 按本次验证码或密码登录方式，只显示这个身份需要补齐的字段。
function fields() {
  const fresh = !select.value
  const selected = card.accounts.find(item => item.id === select.value)
  const needsPassword = !card.identifier_only && (fresh || card.need_password || selected?.has_password === false)
  document.querySelector('#name').hidden = !fresh
  document.querySelector('#secret').hidden = !needsPassword
  username.required = fresh
  password.required = needsPassword
}

// 当前账号名称仅渲染在隔离卡片里，使用原生选择控件兼容键盘及窄屏。
async function load() {
  card = await request('card')
  if (card.status !== 'input') {
    output.textContent = '此任务已更新。可在对话按运行 ID 查看结果。'
    return
  }
  document.querySelector('#target').textContent = card.environment + ' · ' + card.url
  document.querySelector('#name-label').textContent = card.identifier_only ? '手机号或邮箱' : '账号'
  select.replaceChildren()
  if (!card.selected && card.accounts.length) {
    const prompt = new Option('请选择身份', 'choose', true, true)
    prompt.disabled = true
    select.add(prompt)
  }
  for (const item of card.accounts) {
    if (!card.selected || item.id === card.selected) select.add(new Option('账号 ' + item.number + ' · ' + item.label,item.id))
  }
  if (!card.selected) select.add(new Option('使用新账号',''))
  document.querySelector('#choices').hidden = !card.accounts.length
  if (card.selected) select.value = card.selected
  else if (card.new_account) select.value = ''
  busy(false)
  fields()
}

// 失败时留在原卡，成功只把原运行号通知父窗口。
async function submit(action) {
  if (action === 'submit' && select.value === 'choose') {
    output.textContent = '请选择本次使用的账号。'
    return
  }
  busy(true)
  parent.postMessage({type:'atlas-input-busy',run,busy:true},location.origin)
  output.textContent = '正在处理…'
  try {
    const data = {}
    if (action === 'submit') {
      if (select.value) data.account = select.value
      else data.username = username.value
      if (password.required) data.password = password.value
    }
    const result = await request(action,data)
    if (!result.run_id) {
      output.textContent = result.reason || '本机接收失败，请重试。'
      busy(false)
      return
    }
    username.value = password.value = ''
    if (result.needs_account_input) {
      output.textContent = result.reason
      await load()
      return
    }
    output.textContent = result.reason
    parent.postMessage({type:'atlas-detail-complete',run,resumeBrowser:result.resume_browser === true},location.origin)
  } catch {
    output.textContent = '本机连接中断，请重试。'
    busy(false)
  } finally {
    parent.postMessage({type:'atlas-input-busy',run,busy:false},location.origin)
  }
}
select.onchange = () => { username.value = password.value = ''; fields() }
form.onsubmit = event => { event.preventDefault(); submit('submit') }
document.querySelector('#skip').onclick = () => submit('skip')
load().catch(() => { output.textContent = '无法读取本机登录任务，请刷新对话重试。' })
