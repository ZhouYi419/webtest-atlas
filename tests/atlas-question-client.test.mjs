import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'

// 复用实际浏览器入口的插槽注册，只提供宿主在注册时调用的两项方法。
function composerEntry() {
  const slots = new Map()
  const context = {slots:{
    inject(_name,register) { register() },
    register(options) { slots.set(options.name,options) },
  }}
  const window = {__ModuleLoader__:{
    load({factory}) { factory(() => ({})).apply(context) },
  }}
  const entry = new URL('../integrations/dsh/site-entry/client.js',import.meta.url)
  runInNewContext(readFileSync(entry,'utf8'),{window})
  return slots.get('conversation.composer')
}

test('只接管当前会话内经过 Atlas 标记的阻塞单选追问', () => {
  const {priority,select} = composerEntry()
  const environment = {id:'environment',header:'Atlas 首次环境',question:'属于哪个环境？',
    options:[{label:'测试环境'},{label:'生产环境'}]}
  const pending = {key:'qa-question',sessionId:'qa-chat',kind:'question',dismissal:'cancel',questions:[environment],
    // 插槽只识别 DSH 可观察载体及其动作，不执行接口。
    getSnapshot:() => assert.fail(),subscribe:() => assert.fail(),answer:() => assert.fail(),dismiss:() => assert.fail()}

  assert.equal(priority,-1)
  assert.equal(select({sessionId:pending.sessionId,pendingInteraction:pending}),pending)
  for (const unsupported of [
    {...pending,sessionId:'foreign-chat'},
    {...pending,callId:'timed-request'},
    {...pending,review:[]},
    {...pending,kind:'plan-review'},
    {...pending,questions:[{...environment,header:'其他插件的环境'}]},
    {...pending,questions:[{...environment,intent:{kind:'approval'}}]},
    {...pending,questions:[{...environment,multiSelect:true}]},
    {...pending,questions:[environment,environment]},
  ]) assert.equal(select({sessionId:pending.sessionId,pendingInteraction:unsupported}),null)
})
