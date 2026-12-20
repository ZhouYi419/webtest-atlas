import assert from 'node:assert/strict'
import test from 'node:test'
import {prepareComposerText,publicDraftScope} from '../integrations/dsh/site-entry/account-command.mjs'

const entry = 'http://127.0.0.1:3032/case'
const identifier = 'synthetic-local-user'
const password = 'synthetic-local-password'

test('明确的数字用户名、联系方式和带密码的账号仍走私密输入，编号不放行其他秘密', () => {
  for (const [label,value] of [['用户名 2','2'],['账号：2','2'],['账号“2”','2'],['用账号 02','02'],
    ['用账号 13800001234','13800001234'],['用账号 2a','2a']]) {
    const parsed = prepareComposerText('登录星槐，' + label + ' 密码登录')
    assert.equal(parsed.identifier,value)
    assert.ok(parsed.publicText.includes('〔本机账号〕'))
  }
  const login = prepareComposerText('登录星槐，使用账号 2 密码 synthetic-pass')
  assert.equal(login.identifier,'2')
  assert.equal(login.password,'synthetic-pass')
  assert.ok(!login.publicText.includes('synthetic-pass'))
  assert.ok(prepareComposerText('用账号 2 密码登录，token:private').reason)
  const restored = '请测试偏好设置，使用账号 2 的已验证会话，恢复来源运行号 099ade21-1419-4fa1-8054-d8c19cfaf045'
  assert.equal(prepareComposerText(restored).command,restored)
  for (const other of ['使用账号 74105929','用账号 sample_qa','另用 ops@example.test']) {
    assert.ok(prepareComposerText('用账号 2 密码登录星槐，' + other + ' 登录青河').reason)
  }
  const scoped = prepareComposerText('登录星槐（生产环境，https://example.test/login）的个人中心。账号 2 密码 synthetic-pass')
  assert.equal(scoped.entry_url,'https://example.test/login')
  assert.equal(scoped.identifier,'2')
  for (const suffix of ['', '，账号 demo 密码 synthetic-pass']) {
    assert.ok(prepareComposerText('登录 https://example.test/订单（旧）?session=synthetic-session' + suffix).reason)
  }
})

test('口令与任务边界不明时留在本机，明确分隔或引用后保留原值和目标', () => {
  const prefix = '登录 ' + entry + ' 账号demo001 密码'
  const task = '然后看看【个人中心】'
  const ambiguous = prepareComposerText(prefix + password + task)
  assert.ok(ambiguous.reason)
  assert.equal(ambiguous.publicText,undefined)
  for (const raw of [password + ' ', '“' + password + '” ']) {
    const parsed = prepareComposerText(prefix + raw + task)
    assert.equal(parsed.password,password)
    assert.ok(parsed.publicText.endsWith(task))
  }
  assert.equal(prepareComposerText(prefix + '“合成口令Test”').password,'合成口令Test')
})

test('同一组私密字段放在问题、否定、倒装或操作要求中时只替换原位置，不合成登录命令', () => {
  for (const text of [
    '先别登录。' + entry + '，账号demo 密码sample7，这句话是要做什么？',
    '为什么要改密码？\n密码sample7 账号demo，用这组信息帮我进青河。',
    '麻烦捋一捋【个人中心】里的设置！\n' + entry + '，账号demo 密码sample7',
    '门店侧和买家侧啥关系？密码sample7，' + entry + '，使用账号demo',
    '账号demo 密码sample7',
  ]) {
    const result = prepareComposerText(text)
    assert.equal(result.identifier,'demo')
    assert.equal(result.password,'sample7')
    assert.equal(result.publicText,text.replace('账号demo','〔本机账号〕').replace('密码sample7','〔本机密码〕'))
  }
})

test('手机号和邮箱可直接在普通消息里指定，只在原位置遮蔽联系方式', () => {
  for (const account of ['ops@example.test', '13800001234']) {
    const result = prepareComposerText('用 ' + account + ' 的密码登录青河，测试环境')
    assert.deepEqual(result, {
      identifier: account,
      publicText: '用 〔本机账号〕 的密码登录青河，测试环境',
    })
  }
})

test('站名与环境紧接时只绑定标准环境，明确指名的自定义环境按原话保留', () => {
  for (const [prefix,expected] of [['带我逛逛青河测试环境','测试环境'],['青河，环境：集成测试环境','集成测试环境']]) {
    const result = prepareComposerText(prefix + '，账号demo 密码sample7')
    assert.equal(result.environment,expected)
    assert.equal(result.publicText,prefix + '，〔本机账号〕 〔本机密码〕')
  }
})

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
      assert.ok(result.publicText.includes(task))
      assert.ok(!result.publicText.includes(identifier) && !result.publicText.includes(password))
    }
  }
  const scope = '登录 ' + entry + '，账号：' + identifier + '，密码：' + password + '，任务：'
  const custom = '把本月列表和上周放在一起，按优先级给我一个表格。'
  assert.ok(prepareComposerText(scope + custom).publicText.includes(custom))
  assert.ok(prepareComposerText(scope + '另联系 https://other.example/doc').reason)
})

test('混输账密后无需固定动词或任务标签，原话、标点及换行均保留，公开草稿只有网址', () => {
  const login = '登录 ' + entry + ' 账号 13800001234 密码 ' + password
  for (const task of ['去理解下【个人中心】功能','这个页面我有点懵，左边那排是干啥的？',
    '先别动数据！\n个人中心 → 偏好设置；把这两块的区别讲给我听。','What happens if I click “Profile”? 🤔',
    '【个人中心','一段没有标签的文字','登录后密码怎么修改？','这页好多东西，'.repeat(30) + '挑重点说。']) {
    const text = login + ' ' + task
    assert.deepEqual(prepareComposerText(text), {
      identifier:'13800001234', password, entry_url:entry,
      publicText:'登录 ' + entry + ' 〔本机账号〕 〔本机密码〕 ' + task,
    })
    assert.equal(publicDraftScope(text),'登录 ' + entry)
  }
})

test('账号和密码标签可独立省略空格，手机号和字母账号都完整拆出，业务原话保持不变', () => {
  const task = '去理解下【个人中心】功能'
  for (const account of ['13800001234',identifier,'ops@example.test']) {
    for (const accountGap of ['',' ','：']) {
      for (const passwordGap of ['',' ','：']) {
        const text = '登录 ' + entry + '  账号' + accountGap + account + ' 密码' + passwordGap + 'demoPass7 ' + task
        assert.deepEqual(prepareComposerText(text), {
          identifier:account, password:'demoPass7', entry_url:entry,
          publicText:'登录 ' + entry + '  〔本机账号〕 〔本机密码〕 ' + task,
        })
        assert.equal(publicDraftScope(text),'登录 ' + entry)
      }
    }
  }
  const compact = '登录 ' + entry + ' 账号' + identifier + ' 密码' + password
  assert.deepEqual(prepareComposerText(compact), {
    identifier,password,entry_url:entry,publicText:'登录 ' + entry + ' 〔本机账号〕 〔本机密码〕',
  })
})

test('紧贴标签的凭据仍要核对边界、目标和重复内容，普通中文词语不触发填密', () => {
  const login = '登录 ' + entry + ' 账号' + identifier + ' 密码' + password
  for (const text of [login + ' 还有验证码123456', login + ' ' + password, login + ' 再去 https://other.example/',
    login + ' 密码another', '登录 ' + entry + ' 密码demoPass7']) {
    assert.deepEqual(Object.keys(prepareComposerText(text)),['reason'])
  }
  const chat = '账号管理里的密码设置在哪里？'
  assert.deepEqual(prepareComposerText(chat),{command:chat})
})

test('业务要求可以在账密前，含逗号、空格的密码加引号后仍整体移除', () => {
  const task = '我想知道「订单」跟“收件”有什么关系？'
  const text = task + '\n登录青河，测试环境，账号：' + identifier + '，密码：“some, long password”'
  assert.deepEqual(prepareComposerText(text), {
    environment:'测试环境', identifier, password:'some, long password',
    publicText:task + '\n登录青河，测试环境，〔本机账号〕，〔本机密码〕',
  })
})

test('直接用邮箱指定账号时也能附带自由描述，额外的隐私字段留在本机', () => {
  const task = '看不懂这个弹窗，哪一步会保存？'
  const account = 'ops@example.test'
  for (const login of ['用 ' + account + ' 的密码登录青河，测试环境', '登录青河，测试环境，用 ' + account + ' 的密码']) {
    assert.deepEqual(prepareComposerText(login + '，' + task), {
      identifier:account,publicText:login.replace(account,'〔本机账号〕') + '，' + task,
    })
    assert.ok(prepareComposerText(login + '，' + task + '，验证码 123456').reason)
  }
})

test('混输消息的自由描述不能夹带重复凭据、额外网址、验证码或其他密钥', () => {
  const login = '登录 ' + entry + ' 账号 ' + identifier + ' 密码 ' + password + ' '
  for (const task of ['去理解下【' + password + '】功能', '去理解下【' + identifier + '】功能',
    '去理解下【验证码123456】', '去理解下【个人中心】 https://other.example/', '顺便看看，密码：second',
    '带上验证码 123456', '发给 ops@example.test', 'token: local-test', 'Authorization: Bearer local-test',
    '别忘了使用本机身份引用 073fb8ed-52c7-4a05-8868-1de166bb4399']) {
    const result = prepareComposerText(login + task)
    assert.deepEqual(Object.keys(result), ['reason'])
    assert.ok(!result.reason.includes(password) && !result.reason.includes(identifier))
  }
})

test('恢复草稿仅取已结束的公开入口，拒绝私有 URL 和含义不明确的输入',() => {
  assert.equal(publicDraftScope('登录 ' + entry + '，账号：' + identifier + '，密码：' + password),'登录 ' + entry)
  assert.equal(publicDraftScope('打开 ' + entry + '，测试环境，账号：' + identifier),entry + '，环境：测试环境')
  assert.equal(publicDraftScope('账号：https://private.example/，登录站点'),'')
  assert.equal(publicDraftScope('登录 https://private.example/?token=x，'),'')
  assert.equal(publicDraftScope('登录 https://private.example/?sig=x，'),'')
  assert.equal(publicDraftScope('登录 https://private.example'),'')
  for (const text of ['登录 ' + entry + ' 账号' + identifier + '密码' + password,
    '打开 https://some:private@public.example/', '打开 https://public.example/?token=private',
    '登录 ' + entry + '，密码：' + password,
    '{"username":"example","password":"private"}','登录 https://public.example/?%74oken=private',
    '登录 ' + entry + '，账号：' + identifier + '，密码：' + password + '，查询 ' + password]) {
    assert.ok(prepareComposerText(text).reason)
  }
  for (const text of ['用密码登录小鹿','怎么切到验证码登录？','查询上一次运行。','登录后怎么修改密码？','为什么登录页没有忘记密码的入口？']) {
    assert.deepEqual(prepareComposerText(text),{command:text})
  }
})
