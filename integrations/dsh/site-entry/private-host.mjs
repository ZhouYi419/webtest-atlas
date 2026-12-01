import { spawn, spawnSync } from 'node:child_process'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'

const base = '/atlas-private'
const publicFiles = new Map([['/card', ['card.html', 'text/html']], ['/card.js', ['card.js', 'text/javascript']]])

// 宿主的工具守卫同步通过私有管道核对会话，结果不进入模型上下文。
function browserReply(action, session, run) {
  const project = process.env.ATLAS_PROJECT
  const response = spawnSync(process.env.ATLAS_PYTHON, [join(project, 'integrations/dsh/private_input.py')], {
    cwd:project, env:{...process.env,PYTHONPATH:join(project,'src'),PYTHONUTF8:'1'}, windowsHide:true,
    input:JSON.stringify({action,session,run}), encoding:'utf8', stdio:['pipe','pipe','ignore'], timeout:8000,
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
  // 保存同一次本机查询的承诺；晚到的旧请求不能清除随后新绑定的任务。
  const runFor = session => {
    if (!active.has(session)) {
      const pending = input({action:'pending', session}).then(value => value.run).catch(error => {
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
          res.setHeader('content-security-policy', "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'self'; form-action 'none'; base-uri 'none'")
          res.setHeader('referrer-policy', 'no-referrer')
          res.writeHead(200, {'content-type':type+'; charset=utf-8'}).end(data)
          return
        }
        if (path !== '/input' || req.method !== 'POST' || req.headers.origin !== origin
            || req.headers['content-type'] !== 'application/json') {
          res.writeHead(403).end()
          return
        }
        const {session, run, action, account, username, password} = await body(req)
        if (typeof session !== 'string' || !/^[\w-]{1,128}$/u.test(session)) {
          res.writeHead(400).end()
          return
        }
        const slot = runFor(session)
        const current = await slot
        let result
        if (action === 'status') result = {run:current}
        else if (action === 'submit' && current !== run && typeof run === 'string') {
          // 首次提交的回包可能丢失。只查回同一会话的终态，绝不再次提交密码。
          result = await input({action:'receipt',session,run})
        } else if (!current || current !== run || !['card','submit','skip'].includes(action)) {
          res.writeHead(409).end()
          return
        } else {
          result = await input({action,session,run,account,username,password})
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
  return (session, run) => {
    const binding = input({action:'bind', session, run}).then(result => {
      if (result.status === 'bound') return run
      if (active.get(session) === binding) active.delete(session)
      return null
    }).catch(() => {
      if (active.get(session) === binding) active.delete(session)
      return null
    })
    active.set(session, binding)
  }
}
