// 完整账号只进入当前私有 frame 的内存及本机接收端。普通编辑器只接收服务端组装的公开指令。
const session = new URLSearchParams(location.hash.slice(1)).get('session')
const instruction = document.getElementById('instruction')
const form = document.querySelector('form'), output = document.querySelector('output')
let ready = null, pending = false

// 发送期间锁住输入，避免对同一条私密登录指令连续建两次引用。
function busy(value) {
  pending = value
  for (const control of form.elements) if (control !== output) control.disabled = value
}

// 表单高度随错误说明、字体和窄屏换行调整，不传递字段内容。
new ResizeObserver(() => {
  const height = Math.ceil(document.querySelector('main').getBoundingClientRect().height) + 8
  parent.postMessage({type:'atlas-command-size',session,height},location.origin)
}).observe(document.querySelector('main'))

// 先让当前用户的本机端替换账号，再通过父页面的 DSH 会话 API 发送带一次性引用的指令。
form.onsubmit = async event => {
  event.preventDefault()
  if (pending) return
  busy(true)
  try {
    if (!ready) {
      const response = await fetch('/atlas-private/input',{method:'POST',cache:'no-store',
        headers:{'content-type':'application/json'},body:JSON.stringify({session,action:'private_command',instruction:instruction.value})})
      if (!response.ok) throw new Error()
      const result = await response.json()
      if (!result.command) {
        output.textContent = result.reason || '本机未能识别登录指令。'
        busy(false)
        return
      }
      ready = result.command
      instruction.value = ''
      instruction.required = false
      instruction.readOnly = true
    }
    parent.postMessage({type:'atlas-command-send',session,command:ready},location.origin)
    output.textContent = '正在发送…'
  } catch {
    busy(false)
    output.textContent = '本机连接中断，请重试。'
  }
}

// 宿主暂时未接收时可重试同一条已脱敏指令，账号不会重新进入输入框。
window.addEventListener('message', event => {
  if (event.origin === location.origin && event.source === parent && event.data?.type === 'atlas-command-failed' && event.data.session === session) {
    busy(false)
    output.textContent = '对话未确认接收。可核对对话后重试。'
  }
})
document.getElementById('cancel-private').onclick = () => {
  instruction.value = ''
  parent.postMessage({type:'atlas-command-close',session},location.origin)
}
instruction.focus()
