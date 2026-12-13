import { spawn, spawnSync } from 'node:child_process'
import { readFile } from 'node:fs/promises'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { prepareComposerText } from './account-command.mjs'

const base = '/atlas-private'
const publicFiles = new Map([['/card', ['card.html', 'text/html']], ['/card.js', ['card.js', 'text/javascript']],
  ['/card.css',['card.css','text/css']], ['/card-theme.js',['card-theme.js','text/javascript']],
  ['/account-command.mjs',['account-command.mjs','text/javascript']]])
const composerStyle = readFileSync(new URL('composer.css',import.meta.url),'utf8')
const cardStyle = readFileSync(new URL('card.css',import.meta.url),'utf8')

// 宿主的工具守卫同步通过私有管道核对会话，结果不进入模型上下文。
function browserReply(action, session, run, account_ref) {
  const project = process.env.ATLAS_PROJECT
  const response = spawnSync(process.env.ATLAS_PYTHON, [join(project, 'integrations/dsh/private_input.py')], {
    cwd:project, env:{...process.env,PYTHONPATH:join(project,'src'),PYTHONUTF8:'1'}, windowsHide:true,
    input:JSON.stringify({action,session,run,account_ref}), encoding:'utf8', stdio:['pipe','pipe','ignore'], timeout:8000,
  })
  if (response.status !== 0) return null
  try { return JSON.parse(response.stdout) } catch { return null }
}

// 绑定和续办只接受原运行确实属于这个 DSH 会话的回执。
export function browserBinding(action, session, run) {
  return browserReply(action, session, run)?.status === 'bound'
}

// 换登录方式时从已认证会话找回最近目标，可在宿主重启后使用。
export function lastBrowserTarget(session) {
  return browserReply('last_browser_target', session)
}

// 仅在本次真人指令点名相同引用后核实会话归属，不读取引用的明文标识。
export function ownsAccountRef(session, ref) {
  return browserReply('owns_account_ref', session, undefined, ref)?.status === 'bound'
}

// 单次子进程以私有管道接收字段；命令行、错误回显及 DSH 工具参数不承载账号或密码。
function localInput(data) {
  return new Promise((resolve, reject) => {
    const project = process.env.ATLAS_PROJECT
    const env = { ...process.env, PYTHONPATH: join(project, 'src'), PYTHONUTF8: '1' }
    const child = spawn(process.env.ATLAS_PYTHON, [join(project, 'integrations/dsh/private_input.py')], {
      cwd: project, env, windowsHide: true, stdio: ['pipe', 'pipe', 'ignore'],
    })
    let output = ''
    const fail = () => reject(new Error('本机输入服务未能完成操作。'))
    child.on('error', fail)
    child.stdin.on('error', fail)
    child.stdout.setEncoding('utf8').on('data', chunk => {
      output += chunk
      if (output.length > 128000) child.kill()
    })
    child.on('close', code => {
      if (code !== 0) return fail()
      try { resolve(JSON.parse(output)) } catch { fail() }
    })
    child.stdin.end(JSON.stringify(data))
  })
}

// 只解析短 JSON 对象，请求体超限或类型错误时不回显原输入。
async function body(req) {
  const parts = []
  let bytes = 0
  for await (const part of req) {
    bytes += part.length
    if (bytes > 16384) throw new Error()
    parts.push(part)
  }
  const data = JSON.parse(Buffer.concat(parts).toString())
  if (!data || Array.isArray(data) || typeof data !== 'object') throw new Error()
  return data
}

// 会话卡只接受守卫核实过的站点任务；当前卡结束后再从运行库找同一会话的其他等待项。
export function privateCards(ctx, input = localInput) {
  const active = new Map()
  // 首页同时装载追问卡样式及编辑区守卫；客户端组件失载时仍挡住会记录草稿的编辑器。
  ctx.inject(['tools'], scope => {
    scope.on('webserver/index-inject', rows => rows.push({kind:'style',text:composerStyle},{kind:'style',text:cardStyle}))
  })
  // 保存同一次本机查询的承诺；晚到的旧请求不能清除随后新绑定的任务。
  const runFor = session => {
    if (!active.has(session)) {
      const pending = input({action:'pending', session}).then(({run,card_id}) => run ? {run,revision:card_id} : null).catch(error => {
        if (active.get(session) === pending) active.delete(session)
        throw error
      })
      active.set(session, pending)
    }
    return active.get(session)
  }
  ctx.inject(['webServer', 'connection'], scope => {
    const remove = scope.webServer.register({kind:'prefix', path:base, async handler(req, res) {
      res.setHeader('cache-control', 'no-store')
      res.setHeader('x-content-type-options', 'nosniff')
      const admission = scope.connection.admit(req)
      const origin = scope.webServer.getOrigin()
      if (!admission.peer || admission.peer !== scope.connection.browserPeer
          || !['127.0.0.1','::1','::ffff:127.0.0.1'].includes(req.socket.remoteAddress)
          || req.headers.host !== new URL(origin).host) {
        res.writeHead(admission.rejection ?? 403).end()
        return
      }
      const path = req.url.split('?')[0].slice(base.length)
      try {
        if (req.method === 'GET' && publicFiles.has(path)) {
          const [file, type] = publicFiles.get(path)
          const data = await readFile(new URL(file, import.meta.url))
          res.setHeader('content-security-policy', "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self'; frame-ancestors 'self'; form-action 'none'; base-uri 'none'")
          res.setHeader('referrer-policy', 'no-referrer')
          res.writeHead(200, {'content-type':type+'; charset=utf-8'}).end(data)
          return
        }
        if (path !== '/input' || req.method !== 'POST' || req.headers.origin !== origin
            || req.headers['content-type'] !== 'application/json') {
          res.writeHead(403).end()
          return
        }
        const {session, run, action, instruction, request_id, card_id, decision, rule_id, method, account, username, alias, password, reuse, code} = await body(req)
        if (typeof session !== 'string' || !/^[\w-]{1,128}$/u.test(session)) {
          res.writeHead(400).end()
          return
        }
        if (action === 'receivers' || action === 'revoke_receiver') {
          // 只传本地规则标识，接收方和范围由原会话的部署记录决定。
          const result = await input({action,session,rule_id})
          res.writeHead(200, {'content-type':'application/json'}).end(JSON.stringify(result))
          return
        }
        if (action === 'composer_ready') {
          const result = await input({action,session})
          res.writeHead(result.ready ? 200 : 503, {'content-type':'application/json'}).end(JSON.stringify({ready:result.ready === true}))
          return
        }
        if (action === 'compose') {
          const parsed = prepareComposerText(instruction)
          let reply
          if (parsed.reason || parsed.command) reply = parsed
          else {
            const {publicText,...privateFields} = parsed
            const reservation = {action:'reserve_account_ref',session,...privateFields}
            // 没给网址时，本机只核对原话中已登记的站名。此段文字不随凭据落库。
            if (parsed.password && !parsed.entry_url) {
              reservation.scope_text = publicText.replaceAll('〔本机账号〕',' ').replaceAll('〔本机密码〕',' ')
            }
            if (request_id !== undefined) reservation.request_id = request_id
            const reserved = await input(reservation)
            reply = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/iu.test(reserved.account_ref)
              ? {command:publicText + '\n本机身份引用 ' + reserved.account_ref}
              : {reason:reserved.status === 'invalid' ? reserved.reason : '本机未能保存本次身份引用，请重试。'}
          }
          res.writeHead(200, {'content-type':'application/json; charset=utf-8'}).end(JSON.stringify(reply))
          return
        }
        const slot = runFor(session)
        const binding = await slot
        const current = binding?.run
        let result
        if (action === 'status') result = binding ?? {run:null}
        else if (['submit','resend'].includes(action) && current !== run && typeof run === 'string') {
          // 回包可能丢失。只查同一会话的回执，不重送口令，也不重复发码。
          result = await input({action:'receipt',session,run,card_id})
        } else if (!current || current !== run || !['card','submit','skip','resend'].includes(action)) {
          res.writeHead(409).end()
          return
        } else {
          const data = {action,session,run,card_id}
          if (action === 'submit') {
            if (decision !== undefined) data.decision = decision
            else if (code !== undefined) data.code = code
            else Object.assign(data,{method,account,username,alias,password,reuse})
          }
          result = await input(data)
          if (action !== 'card' && result.run_id === run && !result.needs_account_input && active.get(session) === slot) {
            active.delete(session)
          }
        }
        res.writeHead(200, {'content-type':'application/json'}).end(JSON.stringify(result))
      } catch {
        res.writeHead(503).end()
      }
    }})
    scope.on('dispose', remove)
  })
  // 绑定运行库刚签发的当前卡，旧的查询结果不覆盖新卡。
  const bind = (session, run) => {
    const binding = input({action:'bind', session, run}).then(result => {
      if (result.status === 'bound') return {run,revision:result.card_id}
      if (active.get(session) === binding) active.delete(session)
      return null
    }).catch(() => {
      if (active.get(session) === binding) active.delete(session)
      return null
    })
    active.set(session, binding)
  }
  // 停止或续查由浏览器工具结案，不经过卡片提交接口。只撤下仍指向原运行的缓存。
  bind.close = async (session, run) => {
    const slot = active.get(session)
    if (!slot) return
    const card = await slot.catch(() => null)
    if (card?.run === run && active.get(session) === slot) active.delete(session)
  }
  return bind
}
