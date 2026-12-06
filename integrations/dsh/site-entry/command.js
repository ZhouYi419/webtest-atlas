// 完整账号只进入当前私有 frame 的内存及本机接收端。普通编辑器只接收服务端组装的公开指令。
const session = new URLSearchParams(location.hash.slice(1)).get('session')
const instruction = document.getElementById('instruction')
const form = document.querySelector('form'), output = document.querySelector('output')
const send = document.getElementById('send-private')
let ready = null, pending = false, retry = false

// 状态消息留在当前卡片，便于更正指令或重试一次发送。
function showStatus(text, tone = 'info') {
  output.dataset.tone = tone
  output.textContent = text
}

// 输入与发送状态共同决定发送按钮，已生成回执时可以直接重试。
function syncSend() {
  send.disabled = pending || !ready && !instruction.value.trim()
  send.textContent = pending ? '正在发送…' : retry ? '重试发送' : '发送登录指令'
}

// 发送期间锁住输入，避免对同一条私密登录指令连续建两次引用。
function busy(value) {
  pending = value
  form.setAttribute('aria-busy',String(value))
  for (const control of form.elements) if (control !== output) control.disabled = value
  syncSend()
}

// 表单高度随错误说明、字体和窄屏换行调整，不传递字段内容。
new ResizeObserver(() => {
  const height = Math.ceil(document.querySelector('main').getBoundingClientRect().height) + 8
  parent.postMessage({type:'atlas-command-size',session,height},location.origin)
}).observe(document.querySelector('main'))

// 先让当前用户的本机端替换账号，再通过父页面的 DSH 会话 API 发送带一次性引用的指令。
form.onsubmit = async event => {
  event.preventDefault()
  if (pending || !ready && !instruction.value.trim()) return
  instruction.removeAttribute('aria-invalid')
  busy(true)
  showStatus('正在发送…')
  try {
    if (!ready) {
      const response = await fetch('/atlas-private/input',{method:'POST',cache:'no-store',
        headers:{'content-type':'application/json'},body:JSON.stringify({session,action:'private_command',instruction:instruction.value})})
      if (!response.ok) throw new Error()
      const result = await response.json()
      if (!result.command) {
        retry = false
        showStatus(result.reason || '本机未能识别登录指令。','error')
        instruction.setAttribute('aria-invalid','true')
        busy(false)
        instruction.focus()
        return
      }
      ready = result.command
      instruction.value = ''
      instruction.required = false
      instruction.readOnly = true
    }
    parent.postMessage({type:'atlas-command-send',session,command:ready},location.origin)
  } catch {
    retry = true
    busy(false)
    showStatus('本机连接中断，请重试。','error')
    send.focus()
  }
}

// 宿主暂时未接收时可重试同一条已脱敏指令，账号不会重新进入输入框。
window.addEventListener('message', event => {
  if (event.origin === location.origin && event.source === parent && event.data?.type === 'atlas-command-failed' && event.data.session === session) {
    retry = true
    busy(false)
    showStatus('对话未确认接收。可核对对话后重试。','error')
    send.focus()
  }
})
// 更正指令后清除上一条输入的错误，保留已受理指令的重试状态。
instruction.addEventListener('input', () => {
  if (instruction.getAttribute('aria-invalid') === 'true') {
    instruction.removeAttribute('aria-invalid')
    showStatus('')
  }
  syncSend()
})
// 取消时先清空私有输入，再通知当前会话关闭卡片。
document.getElementById('cancel-private').onclick = () => {
  instruction.value = ''
  parent.postMessage({type:'atlas-command-close',session},location.origin)
}
instruction.focus()
