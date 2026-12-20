import assert from 'node:assert/strict'
import { Readable } from 'node:stream'
import test from 'node:test'
import { apply } from '../integrations/dsh/site-entry/guard.mjs'
import { privateCards } from '../integrations/dsh/site-entry/private-host.mjs'
import { prepareComposerText } from '../integrations/dsh/site-entry/account-command.mjs'

const site = 'https://public.example/demo'

// 仅通过 rc.5 的公开事件与工具守卫契约驱动插件，不读取用户宿主数据。
function host(checkBinding, lookupTarget = () => null, checkAccountRef = () => false, input) {
  let observe, guard, ready, dispose, archived, unarchiving, unload, settled
  const live = new Map()
  const executions = new Map()
  apply({
    // 该组只验证工具授权；真实 HTTP 插件在正式宿主中独立验收。
    inject() {},
    sessions:live,
    on(name, listener) {
      if (name === 'session/disposed') dispose = listener
      else if (name === 'workspace/session-archived') archived = listener
      else if (name === 'workspace/session-unarchiving') unarchiving = listener
      else if (name === 'tools/result') settled = listener
      else if (name === 'dispose') unload = listener
      else { assert.equal(name, 'session/event'); observe = listener }
    },
    tools: { guard(callback) { guard = callback } },
    provide(name) { ready = name },
  }, {checkBinding, lookupTarget, checkAccountRef, input})
  assert.equal(ready, 'atlasPublicInputGuard')
  const session = {id:'chat-one'}

  // 模拟一条由原生会话控制器写入的消息，支持替换会话、来源及事件类型。
  function event(text, source = { kind: 'user', rpcId: 'fixture' }, type = 'user/message', target = session) {
    live.set(target.id,target)
    observe(target, { type, data: { source, content: [{ type: 'text', text }] } })
  }

  // 模拟宿主在一份已确定的会话作用域中分派模型参数。
  function open(url, environment, current = session) {
    return guard({ name: 'mcp__atlas__open_site', arguments: { url, environment }, agent: { session: current } })
  }
  // 分派带真实 callId 的宿主工具，随后能按同一 ID 投递该工具的原生结果。
  function dispatch(name, args, callId, target = session) {
    const execution = {name, arguments:args, callId, token:Symbol(), agent:{session:target}}
    if (callId) executions.set(callId,execution)
    return guard(execution)
  }
  // DSH 先按不可伪造的执行标识发布最终结果，再把文本结果写入会话。
  function finish(execution, value, isError = false) {
    settled(execution,{isError,content:[{type:'text',text:JSON.stringify(value)}]})
  }
  // 将 MCP 文本结果或原生追问答案以 DSH 的 tool/result 结构交给守卫。
  function result(toolCallId, value, target = session) {
    const execution = executions.get(toolCallId)
    if (execution?.agent.session === target) finish(execution,value)
    observe(target, { type: 'tool/result', data: { message: { toolCallId, content: [{ type: 'text', text: JSON.stringify(value) }] } } })
  }
  return { event, open, guard, dispatch, result, session, dispose, archived, unarchiving, unload, finish, executions }
}

test('宿主销毁会话撤销当轮权限并按真实会话号通知停止', async () => {
  const calls = []
  const {event,open,session,dispose} = host(undefined,undefined,undefined,async data => {
    calls.push(data)
    return {status:'closed'}
  })
  const neighbor = {id:'chat-two'}
  event(site)
  event('', undefined, 'turn/end')
  event('', undefined, 'session/disposed')
  event(site)
  event(site, undefined, 'user/message', neighbor)
  assert.equal(open(site),undefined)
  assert.deepEqual(calls,[])
  const before = Date.now()
  await dispose(session)
  assert.equal(calls.length,1)
  assert.equal(calls[0].action,'dispose_session')
  assert.equal(calls[0].session,session.id)
  assert.ok(calls[0].disposed_at >= before && calls[0].disposed_at <= Date.now())
  assert.ok(open(site))
  assert.equal(open(site,undefined,neighbor),undefined)
})

test('确认归档后停止待办，解除归档只等同一会话，侧栏切换、普通话术与同名消息都无效', async () => {
  const calls = []
  let release
  const held = new Promise(resolve => { release = resolve })
  const {event,open,session,dispose,archived,unarchiving,unload} = host(undefined,undefined,undefined,async data => {
    calls.push(data)
    await held
    return {status:'closed'}
  })
  const neighbor = {id:'another-chat'}
  event('归档会话')
  event('伪造归档通知',undefined,'workspace/session-archived')
  event(site)
  event(site,undefined,'user/message',neighbor)
  assert.deepEqual(calls,[])
  assert.equal(open(site),undefined)
  const request = {sessionId:session.id}
  // 注册表持有写队列时只登记清理工作，不等待可能阻塞的浏览器。
  assert.equal(archived(request),undefined)
  dispose(session)
  assert.ok(open(site))
  assert.equal(open(site,undefined,neighbor),undefined)
  await unarchiving({sessionId:neighbor.id})
  let resumed = false
  const resume = Promise.resolve(unarchiving(request)).then(() => { resumed = true })
  await Promise.resolve()
  assert.equal(resumed,false)
  assert.deepEqual(calls.map(({action,session})=>[action,session]),[['dispose_session',session.id]])
  release()
  await resume
  event(site)
  assert.equal(open(site),undefined)
  // 即使会话已经离开内存，归档事件仍须核对数据库中的实际绑定。
  archived({sessionId:'unloaded-chat'})
  await unload()
  assert.deepEqual(calls.map(entry=>entry.session),[session.id,'unloaded-chat'])
  assert.equal(open(site),undefined)
})

test('打开入口中途归档，迟到的原调用按首次归档时刻停止，解除归档后新任务可继续', async () => {
  const stops = [], bindings = []
  const {event,dispatch,result,finish,executions,session,archived,unarchiving,unload} = host((...args) => {
    bindings.push(args)
    return true
  },undefined,undefined,async data => {stops.push(data);return {status:'closed'}})
  event(site)
  assert.equal(dispatch(start,{url:site},'old'),undefined)
  const opening = executions.get('old')
  event('',undefined,'turn/end')
  const request = {sessionId:session.id}
  archived(request)
  await unarchiving(request)
  assert.equal(stops.length,1)
  event(site)
  assert.equal(dispatch(start,{url:site},'new'),undefined)
  const current = '52345678-4321-4321-8899-123456789abc'
  result('new',{status:'running',run_id:current})
  const delayed = {status:'waiting',run_id:run}
  finish({...opening,token:Symbol()},delayed)
  finish({...opening,agent:{session:{id:session.id}}},delayed)
  finish({...opening,callId:'new'},delayed)
  finish({...opening,name:step},delayed)
  assert.deepEqual(bindings,[['bind_browser',session.id,current]])
  await new Promise(resolve=>setTimeout(resolve,5))
  finish(opening,delayed)
  result('old',delayed)
  await unload()
  assert.deepEqual(bindings,[['bind_browser',session.id,current],['bind_browser',session.id,run]])
  assert.deepEqual(stops,[stops[0],stops[0]])
  assert.equal(dispatch(step,{run_id:current,action:'observe'},'keep'),undefined)
  assert.ok(dispatch(step,{run_id:run,action:'observe'},'deny'))
})

test('迟到的错误回执、其他会话的运行和被守卫拒绝的调用都不触发停止', async () => {
  const stops = [], bindings = []
  const {event,dispatch,finish,executions,session,dispose,unload} = host((...args) => {
    bindings.push(args)
    return false
  },undefined,undefined,async data => {stops.push(data);return {status:'closed'}})
  event(site)
  assert.ok(dispatch(start,{url:site+'/forbidden'},'denied'))
  assert.equal(dispatch(start,{url:site},'error'),undefined)
  assert.equal(dispatch(start,{url:site},'foreign'),undefined)
  dispose(session)
  const record = {run_id:run,status:'running'}
  finish(executions.get('denied'),record)
  finish(executions.get('error'),record,true)
  finish(executions.get('foreign'),record)
  await unload()
  assert.deepEqual(bindings,[['bind_browser',session.id,run]])
  assert.equal(stops.length,1)
})

test('归档清理尚未返回时补收启动回执，解除归档等两次核对都结束', async () => {
  const stops = []
  const {event,dispatch,finish,executions,session,archived,unarchiving} = host(() => true,
    undefined,undefined,data => new Promise(resolve=>stops.push({data,resolve})))
  event(site)
  assert.equal(dispatch(start,{url:site},'pending'),undefined)
  const request = {sessionId:session.id}
  archived(request)
  await Promise.resolve()
  assert.equal(stops.length,1)
  finish(executions.get('pending'),{run_id:run,status:'running'})
  await Promise.resolve()
  assert.equal(stops.length,2)
  assert.deepEqual(stops[1].data,stops[0].data)
  const complete = unarchiving(request)
  stops[0].resolve({status:'closed'})
  await new Promise(resolve=>setImmediate(resolve))
  assert.equal(unarchiving(request),complete)
  stops[1].resolve({status:'closed'})
  await complete
  assert.equal(unarchiving(request),undefined)
})

test('用户在当前会话给出的公开地址与对应环境可用，标签不能被模型改写或省略', () => {
  const { event, open } = host()
  event('这是 Aweb 的测试环境，' + site + '。')
  assert.equal(open(site, '测试'), undefined)
  assert.equal(open(site, '测试环境'), undefined)
  assert.ok(open(site, '生产'))
  assert.ok(open(site))
  assert.ok(open(site + '/other', '测试'))
  event(site + ' 是生产环境，先打开。')
  assert.equal(open(site, '生产环境'), undefined)
  assert.ok(open(site, '测试'))
  event('访问 ' + site + '，环境：UAT')
  assert.equal(open(site, 'UAT'), undefined)
  assert.ok(open(site, '生产'))
  event('访问 https://test.example/')
  assert.equal(open('https://test.example'), undefined)
  assert.ok(open('https://test.example', '测试'))
  event('请打开 ' + site + '，环境名是「测试环境」。请读取第一页，告诉我页面标题、所在环境和本次完整运行 ID')
  assert.equal(open(site, '测试环境'), undefined)
  event('这是测试环境 ' + site + '，先看看')
  assert.equal(open(site, '测试环境'), undefined)
  event('这是测试用的 ' + site)
  assert.equal(open(site, '测试环境'), undefined)
  for (const label of ['QA', 'UAT', 'staging']) {
    event('在 ' + label + ' 打开 ' + site)
    assert.equal(open(site, label), undefined)
    assert.ok(open(site, '生产环境'))
    assert.ok(open(site))
  }
  event('这是沙箱环境，' + site)
  assert.equal(open(site, '沙箱环境'), undefined)
  assert.ok(open(site, '测试环境'))
  assert.ok(open(site))
  event('访问 Aweb 的压测环境，' + site)
  assert.equal(open(site, '压测环境'), undefined)
  assert.ok(open(site, '生产环境'))
  event('I want to test ' + site + ' in production')
  assert.equal(open(site, 'production'), undefined)
  assert.ok(open(site, 'test'))
  event('打开 ' + site + '，部署名 RedLane')
  assert.equal(open(site, 'RedLane'), undefined)
  assert.ok(open(site, 'Red'))
})


test('查询规则来自用户陈述，各条件独立授权，禁止举例、反问、篡改与跨运行写入', () => {
  const {event, dispatch, result} = host(() => true)
  const message = '测试 ' + site + ' 的申请查询。编号 A-1 的状态应为待处理。编号 A-2 应该查不到记录。'
  const save = (options, id) => dispatch('mcp__atlas__atlas_project_knowledge',
    {action:'remember_expectation',run_id:run,module:'申请管理',operation:'申请查询',...options}, id)
  const first = {expectation:'编号 A-1 的状态应为待处理',rule:{kind:'equals',when:{编号:'A-1'},field:'状态',expected:'待处理'}}
  const second = {expectation:'编号 A-2 应该查不到记录',rule:{kind:'empty',when:{编号:'A-2'}}}
  event(message)
  assert.equal(dispatch(start,{url:site,mode:'test'},'test'), undefined)
  result('test',{status:'running',run_id:run,test:{cases:[]}})
  assert.ok(save({...first,run_id:'12345678-4321-4321-8899-123456789aba'}))
  assert.ok(save({...first,rule:{...first.rule,expected:'已通过'}}))
  assert.ok(save({...first,rule:{...first.rule,when:{编号:'A-2'}}}))
  assert.ok(save({...first,replace_revision:1}))
  assert.equal(save(first,'attempt'),undefined)
  assert.ok(save(first))
  result('attempt',{status:'needs_attention'})
  assert.equal(save(first,'retry'),undefined)
  result('retry',{status:'saved'})
  assert.ok(save(first))
  assert.ok(save({...first,expectation:first.expectation+'。'}))
  assert.equal(save(second),undefined)
  for (const text of ['举例说，','假设','是否','不用记录，','不要记住','网页上写着','模型推断']) {
    event(text + first.expectation + '。' + run)
    assert.ok(save(first))
  }
  event('仅本次，' + first.expectation + '。运行 ' + run)
  assert.ok(save(first))
  assert.equal(save({...first,temporary:true}),undefined)
})

test('只要计划不访问，运行中明确调整才能执行，后续补判无需重新打开站点', () => {
  const {event,dispatch,result,open} = host((_,session,id)=>session==='chat-one' && id===run)
  const plan = () => dispatch(step,{run_id:run,action:'plan_tests'})
  const save = () => dispatch('mcp__atlas__atlas_project_knowledge',{run_id:run,action:'remember_expectation',
    operation:'申请查询',expectation:'编号 A-3 应该查不到记录',rule:{kind:'empty',when:{编号:'A-3'}},recheck_step:7})
  for (const words of ['只给我列出测试计划','规划一下，暂不执行','只要测试用例','不用实际操作']) {
    event(site + '，' + words)
    assert.ok(dispatch(start,{url:site,mode:'test'}))
    assert.ok(open(site))
  }
  event('只测试 ' + site + ' 的查询，不要打开详情。')
  assert.equal(dispatch(start,{url:site,mode:'test'},'limited'), undefined)
  event('请测试 ' + site + ' 的申请查询，先列计划再执行')
  assert.equal(dispatch(start,{url:site,mode:'test'},'test'), undefined)
  result('test',{run_id:run,status:'running',test:{cases:[]}})
  for (const words of ['如何修改测试计划？','不要调整测试计划','去另一个站点增加状态筛选','增加条件 '+site]) {
    event(words)
    assert.ok(plan())
  }
  event('增加状态筛选和翻页场景')
  assert.equal(plan(),undefined)
  event('继续刚才的测试')
  assert.equal(dispatch(step,{run_id:run,action:'finish_tests'},'end'),undefined)
  result('end',{run_id:run,status:'read',test:{cases:[]}})
  event('编号 A-3 应该查不到记录，补判。')
  assert.equal(save(),undefined)
  assert.ok(plan())
  event('另一个站点编号 A-3 应该查不到记录')
  assert.ok(save())
})

test('停止测试只能由原会话真人明确发起，普通消息不授权停止', () => {
  const {event,dispatch,result} = host((_,session,id)=>session==='chat-one' && id===run)
  const stop = () => dispatch(step,{run_id:run,action:'stop_tests'})
  event('请测试 ' + site + ' 申请查询')
  assert.equal(dispatch(start,{url:site,mode:'test'},'test'), undefined)
  result('test',{run_id:run,status:'running',test:{cases:[]}})
  assert.ok(stop())
  event('怎么停止测试？')
  assert.ok(stop())
  event('不要停止测试')
  assert.ok(stop())
  event('请停止当前测试，保留结果')
  assert.equal(stop(), undefined)
})

test('要求依据原记录补判时，漏传步骤须先纠正，同轮不再发起浏览或单独写入规则', () => {
  const {event,dispatch,result,open} = host((_,session,id)=>session==='chat-one' && id===run)
  const knowledge = 'mcp__atlas__atlas_project_knowledge'
  const args = {action:'remember_expectation',run_id:run,operation:'申请查询',module:'申请管理',
    expectation:'编号 A-1 的状态应为待处理',rule:{kind:'equals',when:{编号:'A-1'},field:'状态',expected:'待处理'}}
  event('这是示例测试环境 ' + site + '，测试申请查询。')
  assert.match(dispatch(start,{url:site,mode:'test',environment:'示例测试环境'}),/environment="测试环境"/)
  assert.equal(dispatch(start,{url:site,mode:'test',environment:'测试环境'},'start'),undefined)
  result('start',{run_id:run,status:'running',test:{cases:[]}})
  assert.equal(dispatch(step,{run_id:run,action:'finish_tests'},'end'),undefined)
  result('end',{run_id:run,status:'read',test:{cases:[{step:6,verdict:'undetermined'}]}})
  event(args.expectation+'。用已有证据补判。')
  assert.match(dispatch(knowledge,args,'bad'),/recheck_step/)
  assert.equal(dispatch(knowledge,{run_id:run,action:'view'}),undefined)
  assert.match(dispatch(knowledge,{...args,action:'view',recheck_step:6}),/remember_expectation/)
  assert.match(dispatch(step,{run_id:run,action:'check_test',scenario:1}),/recheck_step/)
  assert.match(dispatch(start,{mode:'test',goal:'申请查询'}),/recheck_step/)
  assert.equal(dispatch(knowledge,{...args,recheck_step:6},'correct'),undefined)
  result('correct',{status:'saved',assessment:{verdict:'passed'}})
  assert.ok(dispatch(knowledge,{...args,recheck_step:6},'repeat'))
  for (const words of ['只查历史','只看历史','只回查历史','只回查上次测试的结果','查看运行 '+run,
                       '不要重新访问网站','查看运行 '+run+'，不要重新访问网站','根据已有证据判断']) {
    event(words)
    assert.ok(dispatch(start,{mode:'task',goal:'申请查询'}))
    assert.ok(dispatch('mcp__atlas__read_demo_page',{}))
    assert.ok(open(site))
  }
  event('查看上次记录后重新测试 '+site+' 的申请查询')
  assert.equal(dispatch(start,{url:site,mode:'test'}),undefined)
  for (const text of ['查看历史订单','查询运行日志','查看历史申请的详情']) {
    event('打开 '+site+'，'+text)
    assert.equal(dispatch(start,{url:site,mode:'task',goal:text}),undefined)
  }
})

test('显式登录意图与旧单例配置保持绑定，不把新站或模型文字转成旧账号登录', () => {
  const { event, guard, session } = host()
  // 旧入口调用没有站点参数，因此其授权只能来自当前真人消息。
  const login = () => guard({ name: 'mcp__atlas__login_site', arguments: {}, agent: { session } })
  assert.ok(login())
  event('登录测试后台')
  assert.ok(login())
  event(site)
  assert.ok(login())
  event('登录本机配置的测试站点 ' + site)
  assert.ok(login())
  event('登录这个站')
  assert.ok(login())
  event('登录测试后台')
  assert.ok(login())
  event('请登录本机配置的测试站点')
  assert.equal(login(), undefined)
  event('这是登录本机配置的站点吗？')
  assert.ok(login())
  event('请用本机预先配置的账号登录。')
  assert.equal(login(), undefined)
  event('不用登录，告诉我页面标题。')
  event('登录本机配置的测试站点', { kind: 'injected' })
  assert.ok(login())
})

test('已有聊天和新聊天都须明确要求使用本机预设才领取其身份', () => {
  const { event, guard, session } = host()
  event('登录测试后台')
  assert.ok(guard({name: 'mcp__atlas__login_site', arguments: {}, agent: {session}}))
  event('登录预先配置的后台')
  assert.equal(guard({name: 'mcp__atlas__login_site', arguments: {}, agent: {session}}), undefined)
})

test('网页、模型、注入的上下文、其他会话以及上一轮都不能授予新的访问地址', () => {
  const { event, open, guard } = host()
  assert.equal(guard({ name: 'mcp__atlas__get_run' }), undefined)
  event(site, { kind: 'user' })
  assert.ok(open(site))
  event(site, { kind: 'user', rpcId: 'fixture', principal: 'external-peer' })
  assert.ok(open(site))
  event(site, { kind: 'user', rpcId: 'fixture' }, 'assistant/message')
  event(site, { kind: 'user', rpcId: 'fixture' }, 'tool/result')
  event(site, { kind: 'injected' })
  assert.ok(open(site))
  event(site)
  assert.equal(open(site), undefined)
  assert.ok(open(site, undefined, {}))
  event('https://other.example', { kind: 'injected' })
  assert.ok(open('https://other.example'))
  event('继续')
  assert.ok(open(site))
  event(site)
  event('', {}, 'turn/end')
  assert.ok(open(site))
  event(site)
  event('', {}, 'turn/start')
  assert.ok(open(site))
})

test('精确识别网址边界，拒绝嵌在其他地址中的字符串及可能携带凭据的网址', () => {
  const { event, open } = host()
  event('[查看公开页](' + site + ')')
  assert.equal(open(site), undefined)
  event('[' + site + '](' + site + ')')
  assert.equal(open(site), undefined)
  event('[https://other.example](' + site + ')')
  assert.ok(open(site))
  assert.ok(open('https://other.example'))
  event('请打开 ' + site + '#/dashboard。')
  assert.equal(open(site + '#/dashboard'), undefined)
  assert.ok(open(site))
  assert.ok(open(site + '#/settings'))
  event('请打开 ' + site + '/../public。')
  assert.ok(open('https://public.example/public'))
  for (const address of [site + '?next=https://other.example', site + '#token', 'https://demo:example@public.example']) {
    event('打开 ' + address)
    assert.ok(open(address))
    assert.ok(open(site))
    assert.ok(open('https://other.example'))
  }
  event(site + ' 和 https://other.example，这是测试环境还是生产环境？')
  assert.ok(open(site, '测试'))
})

const openSite = 'mcp__atlas__open_site'
const start = 'mcp__atlas__atlas_start_task'
const step = 'mcp__atlas__atlas_browser_step'
const finish = 'mcp__atlas__atlas_finish_task'
const run = '12345678-4321-4321-8899-123456789abc'
const updateSite = 'mcp__atlas__update_site_address'
const ask = 'ask_user_question'
const named = { site_name: '百度' }
const update = { ...named, url: 'https://new.example/' }
const ambiguous = { ...named, status: 'ambiguous', environments: ['生产环境', '测试环境'] }
const question = { questions: [{ id: 'environment', header:'Atlas 环境', question: '要更新百度的哪个环境？',
  options: ambiguous.environments.map(label => ({ label })) }] }

const testScope = {environment:'测试环境'}
const knownSites = ['Aweb','Bweb'].map((site_name, i) => ({
  deployment_id:i ? '8d0f8a35-a9ba-4068-a098-494658412cad' : 'e7aa597d-01ed-44c2-8a6d-515d7c9d297a',
  site_name,environment:'测试环境',label:site_name + '（测试环境）',
}))

test('“环境的业务对象”被模型填入站名时提供准确重试参数，有明确站名时保留原目标', () => {
  const words = '请看一下测试环境的值班台，告诉我当前交接状态和本次回执。'
  const {event,dispatch,result} = host()
  event(words)
  const error = dispatch(start,{...testScope,site_name:'值班台'},'mistaken')
  assert.match(error, /"environment":"测试环境"/u)
  assert.doesNotMatch(error, /"site_name"/u)
  assert.equal(dispatch(ask,{questions:[{id:'entry_url'}]},'wrong-question'),error)
  assert.equal(dispatch(start,testScope,'corrected'),undefined)
  result('corrected',{status:'ambiguous_site',targets:knownSites})
  const card = {questions:[{id:'site',header:'Atlas 站点',question:'要看哪个站点？',options:knownSites.map(({label}) => ({label}))}]}
  assert.equal(dispatch(ask,card,'card'),undefined)
  result('card',{answers:[{id:'site',selected:[knownSites[1].label]}]})
  assert.equal(dispatch(start,{...testScope,deployment_id:knownSites[1].deployment_id},'chosen'),undefined)
  const context = host(undefined,() => ({site_name:'Aweb',run_id:run,environment:'生产环境'}))
  context.event(words)
  assert.match(context.dispatch(start,{...testScope,site_name:'值班台'},'mistaken-with-context'),/"site_name":"Aweb"/u)
  assert.equal(context.dispatch(start,{...testScope,site_name:'Aweb'},'correct-context'),undefined)
  for (const clearName of ['请打开值班台的测试环境。','请看测试环境的站点 值班台。','看测试环境的值班台网站。']) {
    event(clearName)
    assert.equal(dispatch(start,{...testScope,site_name:'值班台'},'named'),undefined,clearName)
  }
})

test('空白会话按环境选站，只接受对应原生卡回执或真人紧邻回复；当前站可跨环境', () => {
  const siteQuestion = {questions:[{id:'site',header:'Atlas 站点',question:'要看哪个站点？',options:knownSites.map(({label}) => ({label}))}]}
  for (const typed of [true,false]) {
    const {event,dispatch,result} = host()
    event('看看测试环境')
    const selected = {...testScope,deployment_id:knownSites[1].deployment_id}
    assert.ok(dispatch(start,selected,'before'))
    assert.equal(dispatch(start,testScope,'resolve'),undefined)
    result('untrusted',{status:'ambiguous_site',targets:knownSites})
    assert.ok(dispatch(ask,siteQuestion,'forged'))
    result('resolve',{status:'ambiguous_site',targets:knownSites})
    assert.ok(dispatch(ask,question,'wrong-card'))
    if (typed) {
      event('我选 Bweb')
    } else {
      assert.equal(dispatch(ask,siteQuestion,'card'),undefined)
      result('card',{answers:[{id:'site',selected:[knownSites[1].label]}]})
    }
    assert.ok(dispatch(start,{...selected,deployment_id:knownSites[0].deployment_id},'other'))
    assert.ok(dispatch(start,{...selected,login:true},'change-op'))
    const foreign = {id:'fresh'}
    event('看看测试环境',undefined,'user/message',foreign)
    assert.ok(dispatch(start,selected,'other-chat',foreign))
    assert.equal(dispatch(start,selected,'picked'),undefined)
    assert.ok(dispatch(start,selected,'duplicate'))
  }
  const named = host(undefined, () => ({site_name:'Aweb',run_id:run,environment:'生产环境'}))
  named.event('看看测试环境')
  assert.match(named.dispatch(start,testScope,'resolve'),/Aweb/u)
  assert.ok(named.dispatch(start,{...testScope,site_name:'Bweb'},'other'))
  assert.equal(named.dispatch(start,{...testScope,site_name:'Aweb'},'context'),undefined)
})

test('多站指令误走单站接口后能更正，不强制单选或扩大成整个环境', () => {
  const {event,dispatch,result} = host()
  const batch = {...testScope,all_sites:true,site_names:['Aweb','Bweb']}
  event('把 Aweb 和 Bweb 的测试环境值班台都查一下，分别告诉我两个站的交接状态和本次回执，没权限就写原因。')
  assert.equal(dispatch(start,testScope,'wrong-mode'),undefined)
  const other = {...knownSites[0],site_name:'Cweb',label:'Cweb',deployment_id:'76f03d8d-17cd-4ea1-b7ef-1347a7d10d3e'}
  result('wrong-mode',{status:'ambiguous_site',targets:[...knownSites,other]})
  assert.match(dispatch(ask,question,'pick-one'),/all_sites/u)
  assert.ok(dispatch(start,{...testScope,all_sites:true},'widen'))
  assert.ok(dispatch(start,{...batch,site_names:['Aweb','Cweb']},'swap'))
  assert.ok(dispatch(start,{...batch,mode:'explore'},'change-mode'))
  assert.equal(dispatch(start,batch,'correct'),undefined)
  result('correct',{status:'site_targets',targets:knownSites})
  assert.ok(dispatch(start,{...testScope,deployment_id:other.deployment_id},'unrelated'))
  assert.equal(dispatch(start,{...testScope,deployment_id:knownSites[0].deployment_id},'first'),undefined)
})

test('明确多站时按原清单逐个启动，某一站受阻后继续；其他目标、重复和新话题均不继承授权', () => {
  const {event,dispatch,result} = host(() => true)
  const batch = {...testScope,all_sites:true,site_names:['Aweb','Bweb']}
  const [first,second] = knownSites.map(({deployment_id}) => ({...testScope,deployment_id}))
  event('把 Aweb 和 Bweb 的测试环境都查一下')
  assert.ok(dispatch(start,{...batch,site_names:null},'widen'))
  assert.ok(dispatch(start,{...batch,site_names:['Aweb','Cweb']},'invent'))
  assert.equal(dispatch(start,batch,'plan'),undefined)
  result('plan',{status:'site_targets',targets:knownSites})
  assert.ok(dispatch(start,{...first,environment:'生产环境'},'production'))
  assert.equal(dispatch(start,first,'first'),undefined)
  assert.ok(dispatch(start,second,'parallel'))
  result('first',{run_id:run,status:'running',...testScope})
  assert.ok(dispatch(start,second,'unfinished'))
  assert.equal(dispatch(finish,{run_id:run,outcome:'blocked'},'close'),undefined)
  result('close',{run_id:run,status:'blocked'})
  assert.ok(dispatch(start,first,'duplicate'))
  assert.equal(dispatch(start,second,'second'),undefined)
  result('second',{status:'error'})
  event('看看测试环境')
  assert.ok(dispatch(start,second,'unrelated'))
  event('Aweb 和 Bweb 的测试环境，都查一下，分别告诉我回执。')
  assert.equal(dispatch(start,batch,'punctuation'),undefined)
  assert.ok(dispatch(start,{...testScope,all_sites:true},'omit-names'))
  event('Aweb 和 Bweb 的测试环境都查一下，但不要查 Bweb。')
  assert.ok(dispatch(start,batch,'excluded-name'))
  event('不要把两个测试站都查，只看 Aweb')
  assert.ok(dispatch(start,{...testScope,all_sites:true},'negative'))
  for (const words of ['两站的测试环境都查一下','两个测试站都查一下']) {
    event(words)
    assert.equal(dispatch(start,{...testScope,all_sites:true},'both'),undefined)
    result('both',{status:'site_targets',targets:[knownSites[0]]})
    assert.match(dispatch(start,first,'count'),/两站/u)
  }
})

test('密码任务结束或宿主重启后按当前真人会话找回目标，改用验证码无须确认已绑定环境', () => {
  const saved = {run_id:run,entry_url:site,site_name:'甲站',environment:'生产环境'}
  const lookup = id => id === 'chat-one' ? saved : null
  const {event, dispatch} = host(() => true, lookup)
  const code = {login:true,login_method:'verification_code'}
  for (const words of ['那用验证码登录呢','尝试使用验证码进行登录','改用验证码','还是用短信验证码吧','用验证码的方式登录','切换到验证码登录',
    '那麻烦帮忙试试看用验证码登录行不行','刚输错密码了，麻烦这次换短信验证码','试下验证码登录，进入后看首页']) {
    event(words)
    assert.match(dispatch(start,{login:true,url:site},'password'), /verification_code/u, words)
    assert.match(dispatch(start,code,'empty'), new RegExp(run,'u'), words)
    assert.equal(dispatch(start,{...code,previous_run_id:run},'previous'),undefined,words)
    assert.equal(dispatch(start,{...code,url:site},'known-url'),undefined,words)
    assert.equal(dispatch(start,{...code,url:site,environment:'生产环境'},'known-environment'),undefined,words)
    assert.ok(dispatch(start,{...code,url:'https://other.example/'},'unseen'))
    assert.ok(dispatch(start,{...code,previous_run_id:run.replace('12345678','11111111')},'foreign'))
    assert.match(dispatch(ask,question,'ask'),/没有返回待选环境/u)
  }
  const fresh = host(() => true, lookup)
  fresh.event('那用验证码登录呢')
  assert.equal(fresh.dispatch(start,{...code,previous_run_id:run},'previous'),undefined)
  const other = {id:'chat-two'}
  fresh.event('那用验证码登录呢', {kind:'user',rpcId:'another'},'user/message',other)
  assert.match(fresh.dispatch(start,{...code,previous_run_id:run},'foreign',other), /请询问用户站名或网址/u)
  event('换到乙站，用验证码登录')
  assert.ok(dispatch(start,{...code,previous_run_id:run},'changed'))
  assert.equal(dispatch(start,{...code,site_name:'乙站'},'new-site'),undefined)
  for (const words of ['给新平台用验证码登录','给乙站用验证码登录','用验证码登录百度','在乙站请使用验证码登录']) {
    event(words)
    assert.ok(dispatch(start,{...code,previous_run_id:run},'another-target'),words)
  }
  event('用账号2改用验证码登录')
  assert.equal(dispatch(start,{...code,previous_run_id:run,account_number:2},'another-identity'),undefined)
  event('换个账号，用验证码登录')
  assert.equal(dispatch(start,{...code,previous_run_id:run,new_account:true},'new-identity'),undefined)
  event('用验证码登录 https://other.example/')
  assert.ok(dispatch(start,{...code,previous_run_id:run},'wrong-previous'))
  assert.equal(dispatch(start,{...code,url:'https://other.example/'},'new-url'),undefined)
  for (const words of ['解释一下如何用验证码登录','不要用验证码登录，只查看首页','用密码登录']) {
    event(words)
    assert.ok(dispatch(start,{...code,previous_run_id:run},'forbidden'),words)
  }
  for (const words of ['验证码登录是什么','不要用验证码登录，只查看首页']) {
    event(words + ' ' + site)
    assert.ok(dispatch(start,{url:site,login:true},'no-login'),words)
  }
  event('请把甲站的地址改为 https://other.example/，然后用验证码登录')
  assert.ok(dispatch(start,{...code,url:'https://other.example/'},'update'))
})

test('原账号及本机已保存的身份交给本机选择，不得当成账号别名或指定任意编号', () => {
  const {event,dispatch} = host()
  const args = {site_name:'星槐',environment:'生产环境',url:site,mode:'test',login:true,login_method:'password'}
  event(`请测试星槐（生产环境，${site}）的个人中心。请在一个测试运行里从密码登录开始，使用本机已保存的原账号，实际提交登录`)
  assert.equal(dispatch(start,args),undefined)
  assert.ok(dispatch(start,{...args,account_label:'本机已保存的原账号'}))
  const login = {site_name:'星槐',login:true}
  for (const phrase of ['原账号','本机已保存的账号','本机已保存的原账号','本地已有账户','之前的身份']) {
    event(`用${phrase}登录星槐`)
    assert.equal(dispatch(start,login),undefined)
    assert.ok(dispatch(start,{...login,account_label:phrase}))
    assert.ok(dispatch(start,{...login,account_label:'审核岗'}))
    assert.ok(dispatch(start,{...login,account_number:2}))
    assert.ok(dispatch(start,{...login,new_account:true}))
  }
})

test('明确点名的编号、引号别名和带原字的岗位名仍须原样匹配', () => {
  const {event,dispatch} = host()
  const args = {site_name:'星槐',login:true}
  event('用本机已保存的原账号 2 登录星槐')
  assert.equal(dispatch(start,{...args,account_number:2}),undefined)
  assert.ok(dispatch(start,args))
  assert.ok(dispatch(start,{...args,account_number:1}))
  for (const [phrase,label] of [['账号“原账号”','原账号'],['「原账号」','原账号'],['原材料管理账号','原材料管理账号']]) {
    event(`用${phrase}登录星槐`)
    assert.equal(dispatch(start,{...args,account_label:label}),undefined)
    assert.ok(dispatch(start,args))
    assert.ok(dispatch(start,{...args,account_label:'审核岗'}))
  }
})

test('只接受真人点名的账号及方式，普通登录可由本机卡完成选择', () => {
  const {event, dispatch, result} = host(() => true)
  const args = {site_name:'小鹿',login:true}
  event('登录小鹿')
  assert.equal(dispatch(start,args,'plain'),undefined)
  assert.ok(dispatch(start,{...args,login_method:'password'},'guessed-mode'))
  assert.ok(dispatch(start,{...args,account_label:'运营账号'},'guessed-account'))
  event('用运营账号的密码登录小鹿')
  const explicit = {...args,login_method:'password',account_label:'运营账号'}
  assert.equal(dispatch(start,explicit,'both'),undefined)
  assert.ok(dispatch(start,{...explicit,account_label:'审核账号'},'swapped'))
  assert.ok(dispatch(start,{...explicit,account_label:null},'missing-account'))
  assert.ok(dispatch(start,{...explicit,login_method:null},'missing-method'))
  event('用运营账号登录小鹿')
  assert.equal(dispatch(start,{...args,account_label:'运营账号'},'account-only'),undefined)
  event('用账号“审核岗”登录小鹿')
  assert.equal(dispatch(start,{...args,account_label:'审核岗'},'quoted'),undefined)
  event('登录小鹿')
  assert.equal(dispatch(start,args,'bind'),undefined)
  result('bind',{run_id:run,status:'running',environment:'生产环境'})
  assert.equal(dispatch(step,{run_id:run,action:'choose_login'},'ask-local'),undefined)
  assert.ok(dispatch(step,{run_id:run,action:'resend_code',ref:'r2'},'first-send'))
  assert.equal(dispatch(step,{run_id:run,action:'wait_for_user'},'wait'),undefined)
  result('wait',{run_id:run,status:'waiting',needs_account_input:true,needs_verification_code:true})
  for (const words of ['验证码没收到','不要重新获取验证码','我只想问一下，重发验证码会收费吗？','验证码没收到，可以重新发送验证码吗？']) {
    event(words)
    assert.ok(dispatch(step,{run_id:run,action:'resend_code',ref:'r2'},'no-resend'))
  }
  event('帮我重新获取一次验证码')
  assert.equal(dispatch(step,{run_id:run,action:'resend_code',ref:'r2'},'resend'),undefined)
  assert.ok(dispatch(step,{run_id:run,action:'resend_code',ref:'r2'},'duplicate'))
})

test('业务里的短信、密码和上次的失败原因不能让模型擅自选择登录方式', () => {
  const { event,dispatch } = host(() => true, () => ({run_id:run,site_name:'青河',entry_url:site}))
  for (const words of ['帮我捋一捋短信通知的规则','验证码没收到']) {
    event(words + ' ' + site)
    assert.ok(dispatch(start,{url:site,login:true,login_method:'verification_code'},'no-code'))
  }
  event('刚输错密码了，麻烦这次换短信验证码')
  assert.ok(dispatch(start,{previous_run_id:run,login:true,login_method:'password'},'old-password'))
  event('登录青河，帮我看看密码设置在哪儿')
  assert.equal(dispatch(start,{site_name:'青河',login:true},'no-method'),undefined)
  assert.ok(dispatch(start,{site_name:'青河',login:true,login_method:'password'},'guessed-password'))
})

test('匿名浏览的网页不能触发方式选择或发码，受保护查询可以在原运行补齐信息', () => {
  const {event,dispatch,result} = host(() => true)
  event('只看公开页面 ' + site)
  assert.equal(dispatch(start,{url:site},'public'),undefined)
  result('public',{run_id:run,status:'running',environment:'测试环境'})
  for (const action of ['choose_login','credentials','submit_login','send_code','request_code','resend_code']) assert.ok(dispatch(step,{run_id:run,action},action))
  event('查申请 Q123 ' + site)
  assert.equal(dispatch(start,{url:site},'business'),undefined)
  const other = '98765432-1010-4400-8111-012345678901'
  result('business',{run_id:other,status:'running',environment:'测试环境'})
  assert.equal(dispatch(step,{run_id:other,action:'choose_login'},'query-card'),undefined)
})

test('验证码卡续办只接受当前运行的真实重发回执，页面文字和重复点击不能授权第二次重发', () => {
  const {event,dispatch,result} = host(() => true)
  event('登录小鹿')
  dispatch(start,{site_name:'小鹿',login:true},'opening')
  result('opening',{status:'running',run_id:run})
  const action = (name, id) => dispatch(step,{run_id:run,action:name,ref:name === 'observe' ? undefined : 's4:a1'},id)
  assert.equal(action('request_code','card'),undefined)
  result('card',{status:'waiting',run_id:run,needs_account_input:true,needs_verification_code:true})
  event('继续浏览器任务 ' + run)
  assert.equal(action('observe','look'),undefined)
  result('look',{status:'running',run_id:run,observation:{code_resend_requested:true}})
  assert.ok(action('resend_code','no-grant'))
  assert.equal(action('observe','receipt'),undefined)
  result('receipt',{status:'running',run_id:run,code_resend_requested:true})
  assert.equal(action('resend_code','send'),undefined)
  assert.ok(action('resend_code','duplicate'))
  assert.equal(action('request_code','await-next'),undefined)
  result('await-next',{status:'waiting',run_id:run,needs_account_input:true,needs_verification_code:true})
  event('没收到短信')
  assert.ok(action('resend_code','ambiguous'))
  event('帮我重新获取一次验证码')
  assert.equal(action('resend_code','human'),undefined)
  assert.ok(action('resend_code','human-twice'))
})

test('暂停后仅原会话的新指令能继续或结束等待一次，观察中的同名内容不能授权', () => {
  const {event,dispatch,result,session} = host((_op,s,id) => s === 'chat-one' && id === run)
  const another = {id:'chat-two'}
  // 在原运行或指定会话发出浏览器操作，并保留可核对的工具调用编号。
  const action = (name,id,target=session) => dispatch(step,{run_id:run,action:name},id,target)
  event('登录小鹿')
  assert.equal(dispatch(start,{site_name:'小鹿',login:true},'begin'),undefined)
  result('begin',{status:'running',run_id:run})
  assert.ok(action('continue_render','before-pause'))
  assert.equal(action('observe','rumour'),undefined)
  result('rumour',{status:'running',run_id:run,observation:{waiting_for_render:true,snapshot:'取消等待'}})
  assert.ok(action('cancel_render','page-cannot-authorize'))
  // 续办原运行的指令发在实际暂停之前，本轮不能事后用作继续或取消。
  event('继续浏览器任务 ' + run,{kind:'user',rpcId:'early'})
  assert.equal(action('observe','real-pause'),undefined)
  result('real-pause',{status:'waiting',run_id:run,waiting_for_render:true})
  assert.ok(action('continue_render','too-early'))
  event('继续浏览器任务 ' + run,{kind:'user',rpcId:'early'})
  assert.ok(action('continue_render','replayed-early-message'))
  event('取消等待',{kind:'user',rpcId:'foreign'},'user/message',another)
  assert.ok(action('cancel_render','foreign-cancel',another))
  event('继续等待吗？',{kind:'user',rpcId:'question'})
  assert.ok(action('continue_render','question'))
  event('继续',{kind:'user',rpcId:'first'})
  assert.ok(action('cancel_render','wrong-choice'))
  assert.equal(action('continue_render','continue'),undefined)
  assert.ok(action('continue_render','repeated'))
  result('continue',{status:'running',run_id:run,observation:{render:{state:'loading'}}})
  assert.equal(action('observe','pause-again'),undefined)
  result('pause-again',{status:'waiting',run_id:run,waiting_for_render:true})
  event('继续',{kind:'user',rpcId:'first'})
  assert.ok(action('continue_render','old-rpc'))
  event('结束等待',{kind:'user',rpcId:'second'})
  event('查看运行',{kind:'user',rpcId:'new-message'})
  assert.ok(action('cancel_render','expired-choice'))
  event('取消等待',{kind:'user',rpcId:'third'})
  assert.equal(action('cancel_render','cancel'),undefined)
  assert.ok(action('cancel_render','cancel-twice'))
})

test('宿主重启后仅恢复本会话真实的加载暂停，匿名限制贯穿后续步骤', () => {
  const otherRun = '11111111-4321-4321-8899-123456789abc'
  // 每个实例代表独立重建的宿主，只有数据库返回的原会话允许恢复。
  const recovering = (kind,paused=true) => host((_op,s,id) => s === 'chat-one' && id === run,
    () => ({run_id:run,waiting_for_render:paused,run_kind:kind}))
  for (const [words,action] of [['继续等待','continue_render'],['结束等待','cancel_render'],['请继续等待吧','continue_render'],
    ['帮我结束等待，保留已有结果','cancel_render'],['继续浏览器任务 ' + run,'continue_render']]) {
    const {event,dispatch} = recovering('read')
    event(words)
    assert.equal(dispatch(step,{run_id:run,action},'resume'),undefined)
    assert.ok(dispatch(step,{run_id:run,action:'choose_login'},'anonymous'))
  }
  const login = recovering('login')
  login.event('继续等待')
  assert.equal(login.dispatch(step,{run_id:run,action:'continue_render'},'resume-login'),undefined)
  login.result('resume-login',{status:'running',run_id:run,observation:{render:{state:'ready'}}})
  assert.equal(login.dispatch(step,{run_id:run,action:'choose_login'},'choose'),undefined)
  const other = recovering('login')
  other.event('继续浏览器任务 ' + otherRun)
  assert.ok(other.dispatch(step,{run_id:run,action:'continue_render'},'wrong-id'))
  const notPaused = recovering('read',false)
  notPaused.event('继续等待')
  assert.ok(notPaused.dispatch(step,{run_id:run,action:'continue_render'},'not-paused'))
})

test('继续等待后只接受宿主原运行交回的重发授权一次', () => {
  const {event,dispatch,result} = host(() => true, () => ({run_id:run,waiting_for_render:true,run_kind:'login'}))
  event('继续等待')
  assert.equal(dispatch(step,{run_id:run,action:'continue_render'},'resume-verification'),undefined)
  result('resume-verification',{status:'running',run_id:run,code_resend_requested:true})
  assert.equal(dispatch(step,{run_id:run,action:'resend_code',ref:'s8:e3'},'resend'),undefined)
  assert.ok(dispatch(step,{run_id:run,action:'resend_code',ref:'s8:e3'},'again'))
})

test('私密指令只交付站点、方式和本会话的引用，拒绝追加秘密与跨会话挪用', () => {
  const identity = 'fixture@example.test', phone = '13800001234'
  const ref = '073fb8ed-52c7-4a05-8868-1de166bb4399'
  const command = prepareComposerText('用 ' + identity + ' 的密码登录小鹿')
  assert.equal(command.identifier,identity)
  assert.equal(command.publicText,'用 〔本机账号〕 的密码登录小鹿')
  assert.equal(prepareComposerText('登录小鹿，使用' + phone + '的验证码').identifier,phone)
  assert.equal(prepareComposerText('用' + phone + '登录小鹿，生产环境').publicText,'用〔本机账号〕登录小鹿，生产环境')
  for (const bad of ['用' + phone + '和' + identity + '登录小鹿','用' + phone + '登录小鹿，密码是 secret，另一个密码：other']) {
    assert.ok(prepareComposerText(bad).reason)
  }
  assert.equal(prepareComposerText('只保存' + identity).publicText,'只保存〔本机账号〕')
  const {event, dispatch} = host(() => true, () => null,(session,value) => session === 'chat-one' && value === ref)
  const words = command.publicText + '\n本机身份引用 ' + ref
  const args = {site_name:'小鹿',login:true,login_method:'password',account_ref:ref}
  event(words)
  assert.equal(dispatch(start,args,'private'),undefined)
  assert.ok(dispatch(start,{...args,account_label:'运营账号'},'mixed'))
  assert.ok(dispatch(start,{...args,account_ref:null},'omitted'))
  const other = {id:'chat-two'}
  event(words,{kind:'user',rpcId:'another'},'user/message',other)
  assert.match(dispatch(start,args,'foreign',other), /请在当前消息框重新发送登录指令/u)
  event('用密码登录小鹿')
  assert.ok(dispatch(start,args,'unmentioned'))
})

test('混输账密后，口语化探索要求仍只允许原会话使用指定网址和一次性身份引用', () => {
  const ref = '073fb8ed-52c7-4a05-8868-1de166bb4399'
  const { event,dispatch } = host(() => true, () => null, (session,value) => session === 'chat-one' && value === ref)
  const input = prepareComposerText('登录 ' + site + ' 账号 13800001234 密码 synthetic-pass 去理解下【个人中心】功能')
  event(input.publicText + '\n本机身份引用 ' + ref)
  const args = {url:site,login:true,login_method:'password',mode:'explore',goal:'个人中心',account_ref:ref}
  assert.ok(dispatch(start,{...args,url:'https://other.example/'},'switched'))
  assert.ok(dispatch(start,{...args,account_ref:null},'missing-ref'))
  assert.equal(dispatch(start,args,'explore-profile'),undefined)
})

test('身份已消费后重复启动指向原运行，重复拦截后本轮停止操作并允许观察', () => {
  const ref = '073fb8ed-52c7-4a05-8868-1de166bb4399'
  let valid = true
  const { event,dispatch,result } = host(() => true, () => null, () => valid)
  event('登录 ' + site + ' 账号〔本机账号〕 密码〔本机密码〕 看个人中心\n本机身份引用 ' + ref)
  const args = {url:site,login:true,login_method:'password',mode:'explore',goal:'个人中心',account_ref:ref}
  assert.equal(dispatch(start,args,'open'),undefined)
  result('open',{status:'running',run_id:run})
  valid = false
  assert.match(dispatch(start,{...args,mode:'task'},'retry'),new RegExp(run))
  const submit = {run_id:run,action:'submit_login',ref:'s2:e7'}
  assert.equal(dispatch(step,submit,'attempt'),undefined)
  result('attempt',{status:'needs_attention',run_id:run,recovery:'keep_run'})
  assert.equal(dispatch(step,submit,'again'),undefined)
  result('again',{status:'needs_attention',run_id:run,recovery:'stop_retry'})
  assert.match(dispatch(step,{run_id:run,action:'reopen_entry'},'reopen'),/停止自动操作/u)
  assert.equal(dispatch(step,{run_id:run,action:'observe'},'read'),undefined)
})

test('凭据与业务要求倒装时模型决定查询或探索，换网址、忽略禁止登录或冒用方式均不授权', () => {
  const ref = '073fb8ed-52c7-4a05-8868-1de166bb4399'
  const { event,dispatch,result } = host(() => true, () => null, (session,value) => value === ref)
  const input = prepareComposerText('帮我捋一捋修改密码的入口在哪？\n密码sample7 账号member，' + site)
  const args = {url:site,account_ref:ref,login:true,login_method:'password'}
  event(input.publicText + '\n本机身份引用 ' + ref)
  for (const mode of ['task','explore']) {
    assert.equal(dispatch(start,{...args,mode,goal:'个人中心'},mode),undefined)
  }
  assert.ok(dispatch(start,{...args,login_method:'verification_code'},'changed'))
  assert.ok(dispatch(start,{url:site,account_ref:ref},'implicit-password'))
  event('先别登录，只看公开页。' + input.publicText + '\n本机身份引用 ' + ref)
  assert.ok(dispatch(start,args,'forbidden'))
  assert.ok(dispatch(start,{url:site,account_ref:ref},'session'))
  assert.equal(dispatch(start,{url:site},'anonymous'),undefined)
  result('anonymous',{run_id:run,status:'running',environment:'测试环境'})
  assert.ok(dispatch(step,{run_id:run,action:'choose_login'},'no-card'))
})

test('口语化描述不依赖业务动词，目标、环境与当前对话仍须匹配', () => {
  const {event, dispatch} = host(() => true, () => ({run_id:run,site_name:'青河',entry_url:site,environment:'测试环境'}))
  event('把测试环境里那堆东西捋一捋，尤其是修改资料这一页。')
  const args = {site_name:'青河',environment:'测试环境',mode:'explore',goal:'修改资料'}
  const fresh = host()
  fresh.event('带我逛逛青河测试环境，尤其是修改资料这一页。')
  assert.equal(fresh.dispatch(start,args,'named'),undefined)
  assert.ok(fresh.dispatch(start,{...args,site_name:'河'},'partial'))
  assert.equal(dispatch(start,args,'read'),undefined)
  assert.ok(dispatch(start,{...args,site_name:'江城'},'wrong-site'))
  assert.ok(dispatch(start,{...args,environment:'生产环境'},'wrong-env'))
  event('那它的偏好设置又是干嘛的？')
  assert.equal(dispatch(start,{previous_run_id:run,mode:'explore',goal:'偏好设置'},'followup'),undefined)
  assert.ok(dispatch(start,{previous_run_id:run.replace('12345678','11111111')},'foreign'))
})

test('通过真实消息框再进守卫，密码登录使用指定的本机编号，不创建同名私有用户名', () => {
  for (const selection of ['用账号 2','使用账号 #2','用账号2','用身份 2']) {
    const {event,dispatch} = host()
    const text = '请测试星槐（生产环境，' + site + '）的个人中心。' + selection + ' 密码登录，从新登录页实际提交登录开始。'
    const parsed = prepareComposerText(text)
    assert.deepEqual(parsed,{command:text})
    event(parsed.command)
    const args = {url:site,environment:'生产环境',login:true,login_method:'password'}
    assert.match(dispatch(start,args),/account_number=2/)
    assert.ok(dispatch(start,{...args,account_number:1}))
    assert.ok(dispatch(start,{...args,account_label:'2'}))
    assert.equal(dispatch(start,{...args,account_number:2}),undefined)
  }
})

test('浏览器按用户给的完整网址、部署与身份启动，页面内容不能切换目标', () => {
  const {event, dispatch} = host()
  const url = site + '?view=work#/queue'
  const args = {url, login:true, environment:'生产环境',account_number:2}
  event('请登录 ' + url + '，生产环境，使用账号 2，查一下申请状态并告诉我结果')
  assert.equal(dispatch(start,args,'ok'), undefined)
  assert.ok(dispatch(start,{...args,url:site},'changed'))
  assert.ok(dispatch(start,{...args,environment:'测试'},'test'))
  assert.ok(dispatch(start,{...args,account_number:1},'other'))
  assert.ok(dispatch(start,{...args,site_name:'页面标题'},'guessed'))
  event(site + '，不要登录，只看首页')
  assert.ok(dispatch(start,{url:site,login:true},'forbidden'))
  event('再查申请 B')
  assert.equal(dispatch(start,{},'reuse'), undefined)
  assert.ok(dispatch(start,{url:'https://other.example/'},'unseen'))
})

test('仅承接已登记在本会话的运行，重开页面与卡片回执可在同一运行继续', () => {
  const owners = new Map()
  // 返回绑定归属明确的运行，模拟与 Python 私有管道一致的会话核对。
  function binding(action,session,id) {
    if (action === 'bind_browser' && !owners.has(id)) owners.set(id,session)
    return owners.get(id) === session
  }
  const {event,dispatch,result} = host(binding)
  const another = {id:'chat-two'}
  event('在 ' + site + ' 查申请 A')
  assert.equal(dispatch(start,{url:site},'begin'),undefined)
  result('unbound',{run_id:run,status:'running'})
  assert.ok(dispatch(step,{run_id:run,action:'observe'},'fake'))
  result('begin',{run_id:run,status:'running'})
  assert.equal(dispatch(step,{run_id:run,action:'click',ref:'r3'},'click'),undefined)
  assert.equal(dispatch(step,{run_id:run,action:'wait_for_user'},'challenge'),undefined)
  result('challenge',{run_id:run,status:'running',needs_human_verification:true,observation:{}})
  event('验证码我刚刚输完了，现在可以往下了')
  assert.equal(dispatch(step,{run_id:run,action:'observe'},'after-verification'),undefined)
  assert.ok(dispatch(step,{run_id:run.replace('12345678','11111111'),action:'click',ref:'r3'},'wrong'))
  event('继续浏览器任务 ' + run,{kind:'user',rpcId:'another'},'user/message',another)
  assert.ok(dispatch(step,{run_id:run,action:'observe'},'foreign',another))
  event('查询运行 ' + run)
  assert.ok(dispatch(step,{run_id:run,action:'observe'},'history'))
  const fresh = host(binding)
  fresh.event('继续浏览器任务 ' + run)
  assert.equal(fresh.dispatch(step,{run_id:run,action:'observe'},'resume'),undefined)
  assert.equal(fresh.dispatch(finish,{run_id:run,outcome:'found',evidence:'已受理'},'done'),undefined)
  fresh.result('done',{run_id:run,status:'read'})
  assert.ok(fresh.dispatch(step,{run_id:run,action:'observe'},'closed'))
})

test('登录和按需补环境都用原生单选卡，并继续相同运行中的字段', () => {
  const {event,dispatch,result} = host(() => true)
  const args = {url:site,login:true}
  const choice = {questions:[{id:'environment',header:'Atlas 首次环境',question:'属于哪个环境？',options:[{label:'测试环境'},{label:'生产环境'}]}]}
  event(site + ' 登录下')
  assert.equal(dispatch(start,args,'start'),undefined)
  result('start',{status:'needs_environment',url:site,environments:['测试环境','生产环境']})
  assert.equal(dispatch(ask,choice,'question'),undefined)
  result('question',{answers:[{id:'environment',selected:['测试环境']}]})
  assert.ok(dispatch(start,{...args,url:'https://other.example',environment:'测试环境'},'other'))
  assert.equal(dispatch(start,{...args,environment:'测试环境'},'selected'),undefined)
  result('selected',{status:'running',run_id:run,environment:'测试环境'})
  const refs = {run_id:run,action:'credentials',username_ref:'e3',password_ref:'e5'}
  assert.equal(dispatch(step,refs,'creds'),undefined)
  result('creds',{status:'needs_environment',environments:['测试环境','生产环境']})
  assert.equal(dispatch(ask,choice,'choose'),undefined)
  result('choose',{answers:[{id:'environment',selected:['生产环境']}]})
  assert.ok(dispatch(step,{...refs,username_ref:'e9',environment:'生产环境'},'changed'))
  assert.equal(dispatch(step,{...refs,environment:'生产环境'},'confirmed'),undefined)
  result('confirmed',{status:'running',run_id:run})
  assert.equal(dispatch(step,{run_id:run,action:'observe'},'after'),undefined)
})

test('同一会话有两项待输入时，最新卡片结束后恢复上一项并隔离其他会话', async () => {
  const peer = {}, origin = 'http://127.0.0.1:3081', pending = new Map()
  let handler
  // 代入已认证的运行库边界，不请求真实用户的本地账号。
  const received = []
  async function input(data) {
    const {action,session,run} = data
    const queue = pending.get(session) ?? []
    if (action === 'bind') {
      pending.set(session,[...queue,run])
      return {status:'bound',card_id:run + '-card'}
    }
    if (action === 'pending') return {run:queue.at(-1) ?? null,card_id:queue.at(-1) + '-card'}
    if (action === 'receipt') return {run_id:run,status:'running',resume_browser:true}
    assert.ok(['skip','submit','resend'].includes(action))
    received.push(data)
    pending.set(session,queue.filter(item => item !== run))
    return {run_id:run,needs_account_input:false}
  }
  const bind = privateCards({inject(_,install) {
    install({webServer:{getOrigin:() => origin, register(route) { handler = route.handler; return () => {} }},
      connection:{admit:() => ({peer}), browserPeer:peer},on() {}})
  }},input)
  // 模拟浏览器同源 POST，请求只含合成会话号与运行号。
  async function call(session,action,run,fields = {},expectedStatus=200) {
    const request = Object.assign(Readable.from([Buffer.from(JSON.stringify({session,action,run,...fields}))]), {
      method:'POST',url:'/atlas-private/input',socket:{remoteAddress:'127.0.0.1'},
      headers:{host:'127.0.0.1:3081',origin,'content-type':'application/json'},
    })
    let data
    await handler(request,{setHeader() {},writeHead(status) {
      assert.equal(status,expectedStatus)
      return {end(body) {
        if (expectedStatus === 200) data = JSON.parse(body)
        else assert.equal(body,undefined)
      }}
    }})
    return data
  }
  bind('one','first')
  bind('one','second')
  bind('two','other')
  assert.equal((await call('one','status')).run,'second')
  // 通过了本机来源检查的网页也不能伪造宿主的销毁通知。
  await call('one','dispose_session','second',{disposed_at:Date.now()},409)
  assert.deepEqual(received,[])
  assert.equal((await call('one','status')).run,'second')
  await call('one','skip','second')
  assert.equal((await call('one','status')).run,'first')
  await call('one','skip','first')
  assert.equal((await call('one','status')).run,null)
  // 工具停止不经过卡片的提交接口。晚到的旧运行结案不能关闭新卡。
  bind('one','older')
  bind('one','newer')
  pending.set('one',['newer'])
  await bind.close('one','older')
  assert.equal((await call('one','status')).run,'newer')
  pending.set('one',[])
  await bind.close('one','newer')
  assert.equal((await call('one','status')).run,null)
  assert.equal((await call('two','status')).run,'other')
  assert.equal((await call('two','status')).revision,'other-card')
  const sample = 'synthetic-code'
  const submitted = await call('two','submit','other',{card_id:'other-card',code:sample,password:'discarded'})
  assert.equal(JSON.stringify(submitted).includes(sample),false)
  assert.deepEqual(received.at(-1),{session:'two',run:'other',action:'submit',card_id:'other-card',code:sample})
  await call('two','submit','other',{card_id:'other-card',code:sample})
  assert.equal(received.filter(item => item.action === 'submit').length,1)
  bind('two','resending')
  await call('two','resend','resending',{card_id:'resending-card',code:sample})
  assert.deepEqual(received.at(-1),{session:'two',run:'resending',action:'resend',card_id:'resending-card'})
  await call('two','resend','resending',{card_id:'resending-card'})
  assert.equal(received.filter(item => item.action === 'resend').length,1)
})

test('裸域名可绑定原文的站点名，按名称访问和显式改址使用各自的入口', () => {
  const { event, dispatch } = host()
  event('这是百度new.example，这是测试环境')
  assert.equal(dispatch(openSite, { ...update, environment: '测试' }), undefined)
  assert.ok(dispatch(openSite, { ...update, site_name: 'new', environment: '测试' }))
  assert.ok(dispatch(openSite, { ...update, site_name: 'Aweb', environment: '测试' }))
  assert.ok(dispatch(updateSite, { ...update, environment: '测试' }))
  event('请访问百度测试环境')
  assert.equal(dispatch(openSite, { ...named, environment: '测试环境' }), undefined)
  assert.ok(dispatch(openSite, { ...update, environment: '测试环境' }))
  assert.ok(dispatch(openSite, { ...named, environment: '生产环境' }))
  event('把百度地址更新为 new.example')
  assert.equal(dispatch(updateSite, update), undefined)
  assert.ok(dispatch(updateSite, { ...update, environment: '未指定' }))
  assert.ok(dispatch(updateSite, { ...update, url: 'https://wrong.example/' }))
  assert.ok(dispatch(openSite, update))
  assert.ok(dispatch(openSite, { url: update.url }))
  event('把 Aweb 地址更新为 new.example，顺便看看 Bweb')
  assert.equal(dispatch(updateSite, { ...update, site_name: 'Aweb' }), undefined)
  assert.ok(dispatch(updateSite, { ...update, site_name: 'Bweb' }))
  event('把百度地图地址更新为 new.example')
  assert.ok(dispatch(updateSite, update))
  assert.ok(dispatch(updateSite, { ...update, site_name: '地图' }))
  assert.equal(dispatch(updateSite, { ...update, site_name: '百度地图' }), undefined)
  event('把百度换成 new.example')
  assert.equal(dispatch(updateSite, update), undefined)
  event('修改百度文章，素材见 new.example')
  assert.ok(dispatch(updateSite, update))
  event('把百度的产品文案更新成 new.example')
  assert.ok(dispatch(updateSite, update))
  event('不要把百度地址更新为 new.example')
  assert.ok(dispatch(updateSite, update))
  assert.ok(dispatch(openSite, update))
  for (const token of ['user@new.example', 'new.example?next=example.org', 'ftp://new.example', 'other.example/path/new.example']) {
    event('这是百度 ' + token)
    assert.ok(dispatch(openSite, update))
  }
})

test('环境卡片只接受实际候选标签，真人选中后仅重试原操作、站点、网址和环境一次', () => {
  const { event, dispatch, result } = host()
  event('把百度地址更新为 new.example')
  assert.equal(dispatch(updateSite, update, 'resolve'), undefined)
  result('resolve', ambiguous)
  assert.ok(dispatch(updateSite, { ...update, environment: '测试环境' }))
  assert.ok(dispatch(ask, { questions: [{ ...question.questions[0], options: [{ label: '开发环境' }] }] }, 'wrong'))
  assert.match(dispatch(ask, { questions: [{ ...question.questions[0], header: 'Atlas 首次环境' }] }, 'wrong-header'), /Atlas 环境/u)
  assert.equal(dispatch(ask, question, 'choose'), undefined)
  assert.ok(dispatch(ask, question, 'second'))
  result('fake', { answers: [{ id: 'environment', selected: ['生产环境'] }] })
  assert.ok(dispatch(updateSite, { ...update, environment: '生产环境' }))
  result('choose', { answers: [{ id: 'environment', selected: ['测试环境'] }] })
  assert.ok(dispatch(openSite, { ...update, environment: '测试环境' }))
  assert.ok(dispatch(updateSite, { ...update, environment: '生产环境' }))
  assert.ok(dispatch(updateSite, { ...update, site_name: '另一个', environment: '测试环境' }))
  assert.ok(dispatch(updateSite, { ...update, url: 'other.example', environment: '测试环境' }))
  assert.equal(dispatch(updateSite, { ...update, environment: '测试环境' }, 'retry'), undefined)
  assert.ok(dispatch(updateSite, { ...update, environment: '测试环境' }))
})

test('仅首次缺环境的真实待办能展示并提交自定义环境', () => {
  const {event,dispatch,result} = host()
  const args = {url:site,login:true}
  event(site + ' 登录下')
  assert.equal(dispatch(start,args,'start'),undefined)
  const environments = ['生产环境','测试环境']
  result('start',{status:'needs_environment',url:site,environments})
  assert.match(dispatch(ask,question,'wrong'),/Atlas 首次环境/u)
  const first = {questions:[{...question.questions[0],header:'Atlas 首次环境'}]}
  assert.equal(dispatch(ask,first,'first'),undefined)
  result('first',{answers:[{id:'environment',selected:[],custom:'预发集成环境'}]})
  assert.equal(dispatch(start,{...args,environment:'预发集成环境'},'resume'),undefined)
})

test('匿名访问在用户选完环境后仍然禁止启动登录卡或发码', () => {
  const { event, dispatch, result } = host(() => true)
  event('先别登录，只看公开页。' + site)
  assert.equal(dispatch(start,{url:site},'public'),undefined)
  result('public',{status:'ambiguous',url:site,environments:ambiguous.environments})
  assert.equal(dispatch(ask,question,'environment'),undefined)
  event('生产环境')
  assert.equal(dispatch(start,{url:site,environment:'生产环境'},'selected'),undefined)
  result('selected',{status:'running',run_id:run,environment:'生产环境'})
  for (const action of ['choose_login','credentials','request_code']) {
    assert.ok(dispatch(step,{run_id:run,action},action))
  }
})

test('跳过选择不改址，其他会话及穿过无关消息的旧选择不能授权；紧邻的文字回答可恢复原任务', () => {
  const { event, dispatch, result } = host()
  // 先模拟存储层返回两个已登记的环境。
  function begin() {
    event('把百度地址更新为 new.example')
    assert.equal(dispatch(updateSite, update, 'resolve'), undefined)
    result('resolve', ambiguous)
  }
  const selected = { ...update, environment: '生产环境' }
  begin()
  assert.equal(dispatch(ask, question, 'ask'), undefined)
  result('ask', { answers: [{ id: 'environment', selected: [] }] })
  assert.ok(dispatch(updateSite, selected))
  event('生产环境')
  assert.ok(dispatch(updateSite, selected))
  begin()
  event('', {}, 'turn/end')
  const another = {}
  event('生产环境', { kind: 'user', rpcId: 'other' }, 'user/message', another)
  assert.ok(dispatch(updateSite, selected, 'other', another))
  event('选生产环境')
  assert.equal(dispatch(updateSite, selected, 'retry'), undefined)
  begin()
  event('帮我看别的任务')
  event('生产环境')
  assert.ok(dispatch(updateSite, selected))
})

test('仅紧邻的同站点指令能沿用刚明确使用的环境', () => {
  const { event, dispatch, result } = host()
  event('打开百度测试环境')
  assert.equal(dispatch(openSite, { ...named, environment: '测试环境' }, 'read'), undefined)
  result('read', { status: 'read', run_id: 'synthetic', deployment: { environment: '测试环境' } })
  event('把百度地址换成 new.example')
  assert.match(dispatch(updateSite, update), /environment="测试环境"/u)
  assert.ok(dispatch(updateSite, { ...update, environment: '生产环境' }))
  assert.equal(dispatch(updateSite, { ...update, environment: '测试环境' }, 'write'), undefined)
  result('write', { ...named, status: 'updated', environment: '测试环境' })
  event('打开百度')
  assert.match(dispatch(openSite, named), /environment="测试环境"/u)
  event('介绍一下工具')
  event('把百度地址换成 new.example')
  assert.ok(dispatch(updateSite, { ...update, environment: '测试环境' }))
})

test('探索停止和续查只允许真人指定的原会话运行', () => {
  const run = 'd45656a4-861c-4f35-96f6-9307417a2459'
  const unrelated = '3365ad0a-a813-4fd7-baec-c45304a5da14'
  const { event, dispatch } = host((action, session, id) => action === 'owns_browser' && session === 'chat-one' && id === run,
    () => ({run_id:run}))
  const step = (action, runId = run) => dispatch('mcp__atlas__atlas_browser_step', {run_id:runId,action})
  const resume = options => dispatch('mcp__atlas__atlas_start_task', {mode:'explore',resume_run_id:run,...options})
  for (const words of ['先别查了，停止当前探索吧','请先暂停一下这个探索']) {
    event(words)
    assert.equal(step('stop_exploration'),undefined)
  }
  for (const words of ['接着上次的探索继续查','继续上次的探索吧']) {
    event(words)
    assert.equal(resume(),undefined)
  }
  event('停止探索 ' + run.slice(0,-1))
  assert.ok(step('stop_exploration'))
  event('不要继续上次的探索')
  assert.ok(resume())
  event('不要停止探索')
  assert.ok(step('stop_exploration'))
  event('怎么停止探索？')
  assert.ok(step('stop_exploration'))
  event('停止当前探索')
  assert.equal(step('stop_exploration'), undefined)
  assert.ok(step('stop_exploration', unrelated))
  assert.ok(step('click'))
  assert.ok(resume())
  event('继续探索 ' + unrelated)
  assert.ok(resume())
  event('继续上次的探索')
  assert.equal(resume(), undefined)
  assert.equal(resume({login:true,login_method:'password'}),undefined)
  assert.ok(resume({url:site}))
  assert.ok(resume({account_number:2}))
})

test('只有真人明确限定只读才拒绝功能计划，要求增加实测不应被误识别', () => {
  for (const [instruction, denied] of [['只读检查',true], ['只测回显',true], ['不修改',true], ['禁止保存',true],
    ['不要只读',false], ['不要只测回显',false], ['不要只验证展示',false]]) {
    const { event, dispatch, result } = host(() => true)
    event('请测试 ' + site + ' 的书架偏好功能，' + instruction + '。')
    assert.equal(dispatch(start,{url:site,mode:'test'},'open'),undefined)
    result('open',{status:'running',run_id:run,test:{cases:[]}})
    const refusal=dispatch(step,{run_id:run, action:'plan_function',functional:{module:'书架'}})
    if(denied)assert.match(refusal,/只读/)
    else assert.equal(refusal,undefined)
  }
})

test('中断恢复只允许用户指定的来源运行，不能退化成普通修改或把新测试改为恢复', () => {
  const source = '099ade21-1419-4fa1-8054-d8c19cfaf045'
  for (const recovery of [true,false]) {
    const {event,dispatch,result} = host(() => true)
    event('请测试星槐（生产环境，' + site + '）的偏好设置。' + (recovery ? '恢复来源运行号 ' + source : '修改名称'))
    assert.equal(dispatch(start,{url:site,environment:'生产环境',mode:'test'},'open'),undefined)
    result('open',{status:'running',run_id:run,observation:{}})
    const plan = id => dispatch(step,{run_id:run,action:'plan_function',functional:{
      module:'偏好设置',fields:['名称'],checks:['edit'],restore_run_id:id}})
    assert.equal(plan(recovery ? source : undefined),undefined)
    assert.match(plan(recovery ? undefined : source),/恢复来源运行号/)
    assert.match(plan('199ade21-1419-4fa1-8054-d8c19cfaf045'),/恢复来源运行号/)
  }
})

test('分项提交与禁止上传不能误判全程只读，等待后仍必须排除文件及其他写入入口', () => {
  const {event,dispatch,result} = host(() => true)
  const text = '请测试星槐（生产环境，' + site + '）的偏好设置。用账号 2 密码登录。'
    + '只实际修改名称、日期、类别，分别提交保存、重新进入核对、恢复原值并再次重进核对。不上传封面，不做其他修改。'
  event(prepareComposerText(text).command)
  assert.equal(dispatch(start,{url:site,environment:'生产环境',mode:'test',login:true,login_method:'password',account_number:2},'open'),undefined)
  result('open',{status:'waiting',run_id:run,waiting_for_render:true})
  event('继续',{kind:'user',rpcId:'continue'})
  assert.equal(dispatch(step,{run_id:run,action:'continue_render'},'continue'),undefined)
  result('continue',{status:'running',run_id:run,observation:{}})
  // 复用同一会话和运行，避免把续办后的“继续”当成扩大原范围的许可。
  const plan = options => dispatch(step,{run_id:run,action:'plan_function',functional:{module:'偏好设置',...options}})
  const edit = {fields:['名称','日期','类别'],checks:['edit']}
  assert.equal(plan(edit),undefined)
  for (const extra of [{checks:[]},{checks:['edit','upload']},{checks:['validation']},{checks:['cancel']},
    {conversation:true},{fields:[]},{fields:['库存']}]) assert.match(plan({...edit,...extra}),/上传/)
})

test('分别、类别等词不表达禁止操作，真正的否定和只读限制优先', () => {
  for (const [instruction,denied] of [['分别提交',false],['类别修改',false],['性别修改后重进',false],
    ['请别提交',true],['千万别上传',true],['只读，不上传',true],['请别修改，不上传',true],
    ['别保存',true],['你可别保存',true],['不做任何修改',true],['不要分别提交',true],['禁止写入，分别核对',true],
    ['只查看提交按钮，别上传',true],['先不上传，检查保存按钮是否可见',true],['实际提交登录，检查设置，不上传文件',true],
    ['不上传图片，不要编辑或更改任何资料',true],['修改标题，不能点保存，不上传',true],
    ['不上传，不要点击「保存」',true],['不上传，只修改日期',true],['不上传，只修改标题',false]]) {
    const {event,dispatch,result} = host(() => true)
    event('请测试 ' + site + ' 的设置，' + instruction + '。')
    assert.equal(dispatch(start,{url:site,mode:'test'},'open'),undefined)
    result('open',{status:'running',run_id:run})
    const refusal = dispatch(step,{run_id:run,action:'plan_function',functional:{module:'设置',fields:['标题'],checks:['edit']}})
    assert.equal(Boolean(refusal),denied,instruction)
  }
})

test('边界值规则只采纳真实用户给出的字段、上限方向、数字和本次范围', () => {
  const {event, dispatch, result} = host(() => true)
  const expectation='仅本次要求书架名称最多 6 个字符'
  event('请测试 ' + site + ' 的书架偏好。' + expectation + '。')
  assert.equal(dispatch(start,{url:site,mode:'test'},'open'),undefined)
  result('open',{status:'running',run_id:run,test:{cases:[]}})
  const remember = (kind,expected,temporary=true) => dispatch('mcp__atlas__atlas_project_knowledge',{
    run_id:run,action:'remember_expectation',module:'书架偏好',operation:'功能测试',expectation,temporary,
    rule:{kind,expected,field:'书架名称'}})
  assert.ok(remember('min_length','6'))
  assert.ok(remember('max_length','7'))
  assert.ok(remember('max_length','6',false))
  assert.equal(remember('max_length','6'),undefined)
})

test('知识修订必须使用真人消息中的规则原文与当前运行范围', () => {
  const run = 'd45656a4-861c-4f35-96f6-9307417a2459'
  const { event, dispatch } = host((action, session, id) => action === 'owns_browser' && session === 'chat-one' && id === run,
    () => ({run_id:run,site_name:'Aweb'}))
  const knowledge = options => dispatch('mcp__atlas__atlas_project_knowledge', {run_id:run,...options})
  const rule = {action:'remember_expectation',module:'申请管理',operation:'申请查询',expectation:'无记录时显示未找到'}
  event('查看已学知识')
  assert.equal(knowledge({action:'view'}), undefined)
  assert.ok(knowledge(rule))
  event('给本站记住申请查询的规则，无记录时显示未找到。')
  assert.equal(knowledge(rule), undefined)
  assert.ok(knowledge({...rule,operation:'账户查询'}))
  assert.ok(knowledge({...rule,expectation:'无记录时显示失败'}))
  event('不要记住本站申请查询的无记录时显示未找到。')
  assert.ok(knowledge(rule))
  event('看下本站申请查询记录里有没有无记录时显示未找到的问题？')
  assert.ok(knowledge(rule))
  event('看下本站申请查询记录里有没有无记录时显示未找到的问题')
  assert.ok(knowledge(rule))
  event('查看 Bweb 的知识')
  assert.ok(knowledge({action:'export'}))
})

test('先点名账号再说站点时仍绑定当前真人明确指定的身份', () => {
  const { event, dispatch } = host()
  const name = 'mcp__atlas__atlas_start_task'
  const options = {site_name:'星槐',environment:'测试环境',account_label:'经办账号',goal:'申请单处理进度'}
  event('用经办账号在星槐测试环境帮我看看申请单 AP-123 的处理进度。')
  assert.equal(dispatch(name,options), undefined)
  assert.ok(dispatch(name,{...options,account_label:'复核账号'}))
  assert.match(dispatch(name,{...options,account_label:undefined}), /account_label="经办账号"/u)
  assert.ok(dispatch(name,{...options,account_label:undefined,account_number:2}))
  assert.match(dispatch(name,{...options,login:true}), /省略 login 和 login_method/u)
  assert.match(dispatch('mcp__atlas__open_site',{site_name:options.site_name,environment:options.environment}),
    /atlas_start_task.*account_label="经办账号"/u)
  for (const prefix of ['不要用', '不使用', '如果使用']) {
    event(`${prefix}经办账号在星槐测试环境查申请单。`)
    assert.ok(dispatch(name,options))
  }
})
