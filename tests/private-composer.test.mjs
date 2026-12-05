import assert from 'node:assert/strict'
import test from 'node:test'
import {prepareComposerText,publicDraftScope} from '../integrations/dsh/site-entry/account-command.mjs'

const entry = 'http://127.0.0.1:3032/case'
const identifier = 'synthetic-local-user'
const password = 'synthetic-local-password'

test('普通对话提交混合网址、环境、显式用户名、密码及业务任务',() => {
  const task = '查看财务交接详情，告诉我交接状态和本次核验回执'
  for (const [environment,expected] of [['测试环境','测试环境'],['环境：开发','开发环境'],['环境：QA','QA']]) {
    for (const label of ['密码为：','密码是','密码：']) {
      const result = prepareComposerText('登录 ' + entry + '，' + environment + '，账户：' + identifier +
        '，' + label + password + '，' + task + '。')
      assert.equal(result.identifier,identifier)
      assert.equal(result.password,password)
      assert.equal(result.entry_url,entry)
      assert.equal(result.environment,expected)
      assert.ok(result.commandPrefix.includes(task))
      assert.ok(!result.commandPrefix.includes(identifier) && !result.commandPrefix.includes(password))
    }
  }
  const scope = '登录 ' + entry + '，账号：' + identifier + '，密码：' + password + '，任务：'
  const custom = '把本月列表和上周放在一起，按优先级给我一个表格。'
  assert.ok(prepareComposerText(scope + custom).commandPrefix.includes(custom))
  assert.ok(prepareComposerText(scope + '另联系 https://other.example/doc').reason)
})

test('恢复草稿仅取已结束的公开入口，拒绝私有 URL 和含义不明确的输入',() => {
  assert.equal(publicDraftScope('登录 ' + entry + '，账号：' + identifier + '，密码：' + password),'登录 ' + entry)
  assert.equal(publicDraftScope('打开 ' + entry + '，测试环境，账号：' + identifier),entry + '，环境：测试环境')
  assert.equal(publicDraftScope('账号：https://private.example/，登录站点'),'')
  assert.equal(publicDraftScope('登录 https://private.example/?token=x，'),'')
  assert.equal(publicDraftScope('登录 https://private.example/?sig=x，'),'')
  assert.equal(publicDraftScope('登录 https://private.example'),'')
  for (const text of ['登录 ' + entry + ' 账号' + identifier + ' 密码' + password,
    '打开 https://some:private@public.example/', '打开 https://public.example/?token=private',
    '登录 ' + entry + '，密码：' + password,'账号：' + identifier + '，密码：' + password,
    '{"username":"example","password":"private"}','登录 https://public.example/?%74oken=private',
    '登录 ' + entry + '，账号：' + identifier + '，密码：' + password + '，查询 ' + password]) {
    assert.ok(prepareComposerText(text).reason)
  }
  for (const text of ['用密码登录小鹿','怎么切到验证码登录？','查询上一次运行。']) {
    assert.deepEqual(prepareComposerText(text),{command:text})
  }
})
