// 在 DSH 原生会话中接入 Atlas 消息输入、站点选择和本机登录卡。
window.__ModuleLoader__.load({
  id: 'webtest-atlas-site-entry',
  factory(require) {
    const { createElement, useEffect, useId, useRef, useState, useSyncExternalStore } = require('react')

    const questionDrafts = new WeakMap()
    const questionKinds = new Map([
      ['Atlas 站点', {id:'site', type:'site'}],
      ['Atlas 环境', {id:'environment', type:'environment'}],
      ['Atlas 首次环境', {id:'environment', type:'first-environment'}],
    ])
    const environmentFormat = /^[\p{L}\p{N}_ -]{1,40}$/u

    // 宿主守卫为当前阻塞问答核对 header 和候选；其他交互由 DSH 原生问答处理。
    function selectAtlasQuestion({sessionId,pendingInteraction}) {
      const pending = pendingInteraction
      if (pending?.kind !== 'question' || pending.sessionId !== sessionId || pending.callId !== undefined
          || pending.review !== undefined || pending.dismissal !== 'cancel' || !Array.isArray(pending.questions)
          || pending.questions.length !== 1 || typeof pending.getSnapshot !== 'function'
          || typeof pending.subscribe !== 'function' || typeof pending.answer !== 'function'
          || typeof pending.dismiss !== 'function') return null
      const [question] = pending.questions
      const kind = questionKinds.get(question?.header)
      if (!kind || question.id !== kind.id || question.intent || question.multiSelect
          || typeof question.question !== 'string' || !question.question.trim() || !Array.isArray(question.options)
          || question.options.length < 2 || question.options.some(option => typeof option?.label !== 'string' || !option.label)) return null
      return pending
    }

    // 使用同一个 DSH 待答对象完成选择、跳过与关闭。切换会话时草稿随原对象保留在本页内存。
    function AtlasQuestion({pending}) {
      const [question] = pending.questions
      const {type} = questionKinds.get(question.header)
      const icon = type === 'site' ? 'site' : 'environment'
      const allowOther = type === 'first-environment'
      const id = useId()
      const [draft,setDraft] = useState(() => questionDrafts.get(pending) ?? {index:-1,environment:''})
      const [busy,setBusy] = useState(false)
      const [feedback,setFeedback] = useState('')
      const locked = useRef(false), otherField = useRef(null)
      const current = useSyncExternalStore(pending.subscribe,pending.getSnapshot)
      const ready = current.channel === 'waterfall' && !current.closed
      const custom = allowOther && draft.index === question.options.length
      const hasAnswer = draft.index >= 0 && (!custom || Boolean(draft.environment.trim()))
      const error = feedback === 'environment' ? '环境名称可填写 1 至 40 个文字、数字、空格、下划线或连字符。'
        : feedback === 'submit' ? '对话未能接收本次选择，请重试。' : ''
      const parts = question.options.map(({label}) => icon === 'site' ? /^(.+)（([^（）]+)）$/u.exec(label) : null)
      const commonEnvironment = parts.every(part => part?.[2] === parts[0]?.[2]) ? parts[0]?.[2] : undefined

      useEffect(() => { if (custom) otherField.current?.focus() },[custom])

      // 更新时只保留本题的公开选择，关闭或提交后清除同一份草稿。
      function update(next) {
        questionDrafts.set(pending,next)
        setDraft(next)
        setFeedback('')
      }

      // 选择仍传原选项标签。空批项表示跳过，关闭则走 DSH 的取消路径。
      async function finish(action) {
        const live = pending.getSnapshot()
        if (locked.current || live.closed || live.channel !== 'waterfall') return
        if (action === 'answer' && !hasAnswer) return
        const environment = draft.environment.trim()
        if (action === 'answer' && custom && !environmentFormat.test(environment)) {
          setFeedback('environment')
          otherField.current?.focus()
          return
        }
        locked.current = true
        setBusy(true)
        setFeedback('')
        try {
          if (action === 'close') await pending.dismiss()
          else {
            const result = {id:question.id,selected:action === 'answer' && !custom ? [question.options[draft.index].label] : []}
            if (action === 'answer' && custom) result.custom = environment
            await pending.answer({answers:[result]})
          }
          questionDrafts.delete(pending)
        } catch {
          locked.current = false
          setBusy(false)
          setFeedback('submit')
        }
      }

      // 整行可点击；原选项为单选控件的可访问名称，键盘沿用浏览器原生单选行为。
      function option(label,title,note,index) {
        return createElement('label',{className:'option',key:index},
          createElement('input',{type:'radio',name:id,value:index,checked:draft.index === index,
            'aria-label':label,onChange:() => update({...draft,index})}),
          createElement('span',{className:'option-icon','data-icon':icon,'aria-hidden':true}),
          createElement('span',{className:'option-copy'},createElement('strong',null,title),
            note && createElement('small',null,note)))
      }

      return createElement('div',{'data-atlas-question-seat':''},
        createElement('form',{className:'atlas-card atlas-question','data-atlas-question':type,'aria-labelledby':id+'-title',
          'aria-busy':busy,onSubmit:event => { event.preventDefault(); void finish('answer') }},
          createElement('header',{className:'card-head'},
            createElement('span',{className:'card-emblem','data-icon':icon,'aria-hidden':true}),
            createElement('div',{className:'card-heading'},
              createElement('h2',{id:id+'-title'},question.question),
              commonEnvironment && createElement('div',{className:'card-context'},createElement('span',{className:'environment'},commonEnvironment))),
            createElement('button',{type:'button',className:'quiet question-close','aria-label':'关闭追问',title:'关闭追问',
              disabled:busy || !ready,onClick:() => { void finish('close') }},'×')),
          createElement('div',{className:'card-body'},
            createElement('div',{className:'question-options'},
              createElement('fieldset',{className:'choices',disabled:busy || !ready},
                createElement('legend',{className:'sr-label'},icon === 'site' ? '站点' : '环境'),
                ...question.options.map(({label,description},index) => option(label,parts[index]?.[1] ?? label,
                  typeof description === 'string' && description.trim() ? description : !commonEnvironment && parts[index]?.[2],index)),
                allowOther && option('其他环境','其他环境',undefined,question.options.length))),
            custom && createElement('label',{className:'field'},'环境名称',
              createElement('input',{ref:otherField,id:id+'-environment','data-atlas-environment-name':'',value:draft.environment,maxLength:40,
                placeholder:'如：预发环境',autoComplete:'off',disabled:busy || !ready,spellCheck:false,
                'aria-invalid':feedback === 'environment','aria-describedby':feedback === 'environment' ? id+'-feedback' : undefined,
                onChange:event => update({...draft,environment:event.currentTarget.value})})),
            createElement('output',{id:id+'-feedback',className:'alert',role:'status','data-tone':error ? 'error' : 'info'},
              error || (current.closed ? '这条追问已更新。' : !ready && !busy ? '正在连接对话…' : ''))),
          createElement('footer',{className:'card-footer'},
            createElement('span',{className:'footer-note'},'选择后继续原任务'),
            createElement('div',{className:'card-actions'},
              createElement('button',{type:'button',className:'quiet',disabled:busy || !ready,onClick:() => { void finish('skip') }},'跳过'),
              createElement('button',{type:'submit',className:'primary',disabled:busy || !ready || !hasAnswer},busy ? '正在提交…' : '继续')))))
    }

    // 插槽复用时按原生请求编号重新绑定状态，旧卡状态不能串入下一张。
    function AtlasQuestionSlot({matched}) {
      return createElement(AtlasQuestion,{pending:matched,key:matched.key})
    }

    // 仅在当前会话的受保护正文中保留未发送文字。刷新只从本标签的公开范围恢复。
    function AtlasComposer({id,input,block,uploads,settings,useAccess,useSession}) {
      const key = 'atlas.public-scope.' + id
      const [value,setValue] = useState(() => sessionStorage.getItem(key) || '')
      const [status,setStatus] = useState('正在连接本机输入服务…')
      const [ready,setReady] = useState(false)
      const [busy,setBusy] = useState(false)
      const scopeFor = useRef(null), field = useRef(null), token = useRef(null), prepared = useRef(null)
      const active = useRef(false), locked = useRef(false), unsubscribe = useRef(null)
      const state = useSyncExternalStore(input.state.subscribe,input.state.getSnapshot)
      const blocker = useSyncExternalStore(block.subscribe,block.getSnapshot)
      const uploadState = useSyncExternalStore(uploads.subscribe,uploads.getSnapshot)
      const running = useSession(s => s.running), removed = useSession(s => s.removed)
      const subagent = useSession(s => s.subagent)
      const denied = useAccess('session/prompt') === false
      const held = state.attachmentIds.some(id => uploadState[id] && uploadState[id].status !== 'ready')
      const frozen = ['sending','submitting','adjudicating'].includes(state.phase)
      const disabled = !ready || removed || denied || Boolean(blocker) || busy || frozen
      const hasText = Boolean(value.trim())

      useEffect(() => {
        // 桌面新会话可直接打字；用户已把焦点放在工具栏或卡片时保留原选择。
        if (ready && !disabled && document.activeElement === document.body && matchMedia('(pointer:fine)').matches) {
          field.current?.focus({preventScroll:true})
        }
      },[ready,disabled])

      useEffect(() => {
        active.current = true
        let timer
        const abort = new AbortController()
        // 客户端和本机运行库都可用后才接收键入；未就绪就留在原处等待重连。
        async function connect() {
          try {
            const [helpers,reply] = await Promise.all([import('/atlas-private/account-command.mjs'),
              fetch('/atlas-private/input',{method:'POST',cache:'no-store',signal:abort.signal,
                headers:{'content-type':'application/json'},body:JSON.stringify({action:'composer_ready',session:id})})])
            if (!reply.ok || !(await reply.json()).ready) throw new Error()
            if (!active.current || abort.signal.aborted) return
            scopeFor.current = helpers.publicDraftScope
            setReady(true); setStatus('')
          } catch {
            if (!abort.signal.aborted) {
              setStatus('本机输入服务未就绪，正在重连…')
              timer = setTimeout(connect,2000)
            }
          }
        }
        connect()
        return () => { active.current = false; abort.abort(); clearTimeout(timer); unsubscribe.current?.() }
      },[id])

      // 只保存明确已结束的公开部署字段。未提交的账号、口令和自由文本只存在本组件内存。
      function change(event) {
        const text = event.currentTarget.value
        token.current = null; prepared.current = null; setValue(text); setStatus('')
        const scope = scopeFor.current(text)
        if (scope) sessionStorage.setItem(key,scope)
        else sessionStorage.removeItem(key)
      }

      // 等宿主接纳同一条公开指令，上传、命令及停止等仍由绑定在本会话的原生输入机协调。
      function dispatch(command,source,accelerated) {
        input.setDraft(command)
        // 原生输入机的确认后会清空公开草稿；拒收时保留同一指令供重试。
        function settle() {
          if (!active.current || ['sending','submitting','adjudicating'].includes(input.state.getSnapshot().phase)) return
          const current = input.state.getSnapshot()
          unsubscribe.current?.(); unsubscribe.current = null
          locked.current = false; setBusy(false)
          if (!current.draft && !current.attachmentIds.length) {
            prepared.current = null; token.current = null; setValue(''); setStatus(''); sessionStorage.removeItem(key)
          } else setStatus('对话尚未确认接收。请核对提示后重试。')
        }
        unsubscribe.current = input.state.subscribe(() => queueMicrotask(settle))
        const preferred = settings?.getSnapshot().value?.busyEnter || 'queue'
        const mode = !running || (subagent && subagent.address.mode !== 'continuable') ? 'queue'
          : accelerated ? (preferred === 'queue' ? 'steer' : 'queue') : preferred
        input.submit(mode,source)
        queueMicrotask(settle)
      }

      // 第一次提交先交回环私有端。收到密封引用后清掉本机明文，重试只发送同一公开指令。
      async function submit(source,accelerated = false) {
        if (locked.current || disabled || (!hasText && !state.attachmentIds.length)) return
        if (held) { setStatus('请等待附件上传完成，或在附件栏重试。'); return }
        locked.current = true; setBusy(true); setStatus('正在发送…')
        try {
          let command = prepared.current
          if (command === null && hasText) {
            token.current ??= crypto.randomUUID()
            const reply = await fetch('/atlas-private/input',{method:'POST',cache:'no-store',headers:{'content-type':'application/json'},
              body:JSON.stringify({action:'compose',session:id,instruction:value,request_id:token.current})})
            if (!reply.ok) throw new Error()
            const result = await reply.json()
            if (!active.current) return
            if (typeof result.command !== 'string') {
              locked.current = false; setBusy(false); setStatus(result.reason || '本机未能识别这条指令。'); return
            }
            command = result.command; prepared.current = command; setValue(command)
          }
          if (active.current) {
            sessionStorage.removeItem(key)
            dispatch(command || '',source,accelerated)
          }
        } catch {
          if (active.current) { locked.current = false; setBusy(false); setStatus('本机或对话连接中断，请重试。') }
        }
      }

      return createElement('div',{'data-atlas-input':'','data-atlas-native-safe': ready && !hasText && !state.draft ? '' : undefined},
        createElement('textarea',{ref:field,'data-atlas-composer':'','aria-label':'消息',placeholder:blocker?.reason || '发送消息',
          rows:1,disabled,value,onChange:change,autoComplete:'off',spellCheck:false,'data-1p-ignore':'','data-lpignore':'true',
          onPaste:event => {
            // 只接收用户粘贴到本输入框的文件，沿当前 DSH 卡原有上传路径处理；粘贴文字直接进入本地 textarea。
            const files = event.clipboardData?.files
            if (!files?.length) return
            event.preventDefault()
            const picker = event.currentTarget.closest('[data-composer-card]')?.querySelector('input[type=file]')
            if (!disabled && picker && !picker.disabled) {
              picker.files = files; picker.dispatchEvent(new Event('change',{bubbles:true}))
            }
          },onKeyDown:event => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
              event.preventDefault(); submit('enter',event.ctrlKey || event.metaKey)
            }
          }}),
        createElement('output',{'aria-live':'polite'},status),
        hasText && !denied && createElement('button',{type:'button','data-atlas-send':'','aria-label':'发送',
          title:'发送',disabled:disabled || held,onClick:() => submit('click')},createElement('span',{'aria-hidden':true},'↑')))
    }

    // 会话切换或由空态进入已有会话时重新绑定，迟到的接收回执不能送往另一个会话。
    function ComposerSlot(props) { return createElement(AtlasComposer,{...props,key:props.id}) }

    // 原对话只显示其使用过的授权。撤销直接走本机接收端，不经过模型或聊天文本。
    function ReceiverAccess({id}) {
      const [rules,setRules] = useState([])
      const [status,setStatus] = useState('')
      const [busy,setBusy] = useState(false)
      const summary = useRef(null)
      // 服务端重算作用域，客户端仅持有待撤销规则的标识。
      async function request(rule) {
        const response = await fetch('/atlas-private/input',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({session:id,action:rule ? 'revoke_receiver' : 'receivers',rule_id:rule}),cache:'no-store'})
        if (!response.ok) throw new Error()
        const data = await response.json()
        if (!Array.isArray(data.receivers)) throw new Error()
        return data.receivers
      }
      useEffect(() => {
        let generation = 0
        // 跨会话沿用授权时不会再次挂载卡片。报告登记完成后，从当前会话重新取可撤销的范围。
        function refresh(event) {
          if (event && event.detail !== id) return
          const version = ++generation
          request().then(items=>{ if (version === generation) setRules(items) }).catch(()=> {
            if (version === generation) setStatus('暂时无法读取本机授权。')
          })
        }
        refresh()
        window.addEventListener('atlas-access-updated',refresh)
        return () => {
          ++generation
          window.removeEventListener('atlas-access-updated',refresh)
        }
      },[id])
      // 撤销只影响后续授权，处理后把键盘焦点移回列表说明。
      async function revoke(rule) {
        if (busy) return
        setBusy(true)
        try {
          setRules(await request(rule.id))
          setStatus(rule.purpose === 'test_changes' ? '已撤销，后续修改需重新确认。已开始的恢复会继续。' : '已撤销，已有登录会话不受影响。')
          summary.current?.focus()
        } catch { setStatus('未能撤销，请重试。') }
        finally { setBusy(false) }
      }
      if (!rules.length && !status) return null
      return createElement('div',{'data-atlas-receivers':''},
        rules.length > 0 && createElement('details',{},
          createElement('summary',{ref:summary},(rules.some(r=>r.purpose==='test_changes') ? '本机授权（' : '登录授权（') + rules.length + '）'),
          rules.map(rule=>createElement('div',{key:rule.id},
            createElement('div',{},rule.environment + ' · ' + (rule.purpose === 'test_changes'
                ? rule.module + ' · ' + rule.object + ' · ' + rule.fields.join('、')
                : rule.purpose === 'issue' ? '发送验证码' : '登录'),
              createElement('code',{dir:'ltr'},rule.source + ' → ' + rule.target)),
            createElement('button',{type:'button',disabled:busy,onClick:()=>revoke(rule)},'撤销授权')))),
        status && createElement('output',{role:'status'},status,
          createElement('button',{type:'button',onClick:()=>setStatus('')},'关闭')))
    }

    // 输入框上方只显示当前会话的本机卡或任务通知，短屏为顶栏和输入区保留空间。
    function SiteEntryHint({ sessionId, session, sendReceipt }) {
      const id = sessionId ?? session?.sessionId
      const frame = useRef(null)
      const submitting = useRef(null)
      const lastCompletion = useRef(0)
      const [card, setCard] = useState(null)
      const [height, setHeight] = useState(200)
      const [scopeCard,setScopeCard] = useState(false)
      const [notice, setNotice] = useState('')
      useEffect(() => {
        if (!id) return
        let live = true
        let timer
        // 同一运行可能连续出现账号卡和验证码卡。版本变化时重载私有框，普通输入区仅读取编号。
        async function refresh() {
          const version = lastCompletion.current
          try {
            const response = await fetch('/atlas-private/input', {method:'POST', headers:{'Content-Type':'application/json'},
              body:JSON.stringify({session:id, action:'status'}), cache:'no-store'})
            if (response.ok) {
              const {run,revision} = await response.json()
              if (live && submitting.current?.session !== id && version === lastCompletion.current) setCard(old => {
                if (old?.session === id && run === old.run && revision === old.revision) return old
                return run ? {run, revision, session:id} : null
              })
            }
          } catch { /* 短暂断线后继续从原会话查询，卡片中的明文不会写入草稿。 */ }
          if (live) timer = setTimeout(refresh, 1800)
        }
        refresh()
        return () => { live = false; clearTimeout(timer) }
      }, [id])
      useEffect(() => {
        // 只接受当前私有卡的回执；凭据填写后唤回原任务，跳过或已结束时查回结果。
        async function completed(event) {
          if (event.origin !== location.origin || !frame.current || event.source !== frame.current.contentWindow
              || card?.session !== id || event.data?.run !== card.run) return
          if (event.data.type === 'atlas-detail-size' && Number.isInteger(event.data.height)) {
            setScopeCard(event.data.testing === true)
            setHeight(Math.max(event.data.testing === true ? 270 : 80, Math.min(680, event.data.height)))
            return
          }
          // 本地提交返回前保留当前 iframe；其他标签页结束的旧任务则正常随轮询关闭。
          if (event.data.type === 'atlas-input-busy') {
            submitting.current = event.data.busy === true ? {session:id, run:card.run} : null
            return
          }
          if (event.data.type !== 'atlas-detail-complete') return
          const run = card.run
          submitting.current = null
          lastCompletion.current++
          setCard(null)
          setNotice('站点任务已更新。运行 ' + run)
          try {
            await sendReceipt((event.data.resumeBrowser === true ? '继续浏览器任务 ' : '查询运行 ') + run)
            setNotice('')
          } catch { setNotice((event.data.resumeBrowser === true ? '请发送“继续浏览器任务 ' : '请发送“查询运行 ') + run + '”。') }
        }
        window.addEventListener('message', completed)
        return () => window.removeEventListener('message', completed)
      }, [id, card?.run, card?.session])
      if (card?.session === id && card?.run) return createElement('iframe', {
        key:card.run + '-' + card.revision, ref:frame, title:'当前站点的本机确认卡',
        src:'/atlas-private/card#' + new URLSearchParams({session:id,run:card.run}),
        style:{width:'100%',height:height+'px',maxHeight:scopeCard ? 'min(73dvh, max(205px, 100dvh - 232px), 680px)' : 'min(78dvh, 680px)',border:0,colorScheme:'inherit'},
      })
      if (!notice) return id ? createElement(ReceiverAccess,{key:id,id}) : null
      return createElement('div', {
        'data-atlas-site-entry-hint': '',
        style: {
          boxSizing: 'border-box', width: '100%', maxWidth: 'var(--dsh-composer-card-max-width)',
          marginInline: 'auto', padding: '0.35em 1em', fontSize: '0.85em', lineHeight: 1.5,
        },
      }, notice)
    }

    // 原回复持有的开场序号决定证据位置，浏览器只按数字序号取图，不接收本机路径。
    async function reportRequest(body, signal) {
      const response = await fetch('/atlas-private/input',{method:'POST',headers:{'content-type':'application/json'},
        body:JSON.stringify(body),cache:'no-store',signal})
      if (!response.ok) throw new Error('本机证据暂不可用')
      return response
    }

    // 只在用例展开后读取现场。离开会话或折叠时回收临时地址，失败的图片仍保留原步骤说明。
    function EvidenceGallery({session,turn,run,number,captions}) {
      const [items,setItems] = useState([])
      const [position,setPosition] = useState(0)
      const [attempt,retry] = useState(0)
      const viewer = useRef(null)
      useEffect(() => {
        const controller = new AbortController()
        const urls = []
        setItems([])
        // 图片依照证据顺序定位，返回顺序不影响标题对应关系。
        async function readPhoto(caption,index) {
          try {
            const response = await reportRequest({action:'report_image',session,turn,run,number,index}, controller.signal)
            const image = await response.blob()
            if (controller.signal.aborted) return
            if (image.type !== 'image/png') throw new Error()
            const url = URL.createObjectURL(image)
            urls.push(url)
            setItems(old=>Object.assign([...old],{[index]:{caption,url}}))
          } catch {
            if (!controller.signal.aborted) setItems(old=>Object.assign([...old],{[index]:{caption,failed:true}}))
          }
        }
        captions.forEach(readPhoto)
        return () => {
          controller.abort()
          for (const url of urls) URL.revokeObjectURL(url)
        }
      },[session,turn,run,number,captions,attempt])
      const file = items[position]
      const available = items.filter(item=>item?.url)
      // 跳过不可读取的文件，方向键和可见按钮共用同一翻页顺序。
      function move(direction) {
        if (available.length < 2) return
        const next = (available.indexOf(file) + direction + available.length) % available.length
        setPosition(items.indexOf(available[next]))
      }
      // 原生模态框保留 Esc、焦点约束和关闭后的焦点恢复。
      function open(index) {
        setPosition(index)
        viewer.current.showModal()
      }
      return createElement('div',{className:'atlas-gallery'},
        captions.map((caption,i)=>createElement('button',{key:i,type:'button',disabled:!items[i],
          onClick:()=>items[i]?.failed ? retry(n=>n+1) : open(i)},
          items[i]?.url && createElement('img',{src:items[i].url,alt:'用例 '+number+' · '+caption}),
          caption, !items[i] ? ' · 加载中…' : items[i].failed ? ' · 缺图，重试' : '')),
        createElement('dialog',{ref:viewer,'aria-label':'查看测试现场',onKeyDown:event=>{
          if(event.key==='ArrowLeft') move(-1)
          if(event.key==='ArrowRight') move(1)
        }}, file?.url && createElement('header',{},createElement('b',{},file.caption),
          createElement('a',{href:file.url,target:'_blank',rel:'noopener noreferrer'},'查看原图'),
          createElement('button',{type:'button',onClick:()=>viewer.current.close()},'关闭')),
        file?.url && createElement('img',{src:file.url,alt:file.caption}),
        available.length>1 && createElement('footer',{},createElement('button',{type:'button',onClick:()=>move(-1)},'上一张'),
          (available.indexOf(file)+1)+' / '+available.length,createElement('button',{type:'button',onClick:()=>move(1)},'下一张'))))
    }

    // 每项展示真实预期和实际结果。断言失败、报错、阻塞或恢复异常时默认展开。
    function ResultCase({row,problem,session,turn,run}) {
      const critical = ['failed','conflict','pending'].includes(row.recovery)
      const [open,setOpen] = useState(critical || ['failed','error','blocked'].includes(row.verdict))
      const status = row.verdict === 'failed' || row.verdict === 'error' ? 'bad' : row.verdict === 'passed' ? 'good' : 'warn'
      const facts = [['预期',row.expected],['实际',row.actual],['依据',row.basis],
        ['步骤',[row.operation_step,row.step].filter(Boolean).join(' → ')],...row.evidence]
      return createElement('details',{open,onToggle:event=>setOpen(event.currentTarget.open)},
        createElement('summary',{},createElement('code',{},'TC'+String(row.number).padStart(2,'0')),
          createElement('b',{},row.title),createElement('strong',{className:status},row.label),
          critical && createElement('strong',{className:'warn'},'恢复待核实')),
        open && createElement('div',{className:'atlas-check'},
          createElement('dl',{},facts.filter(([,v])=>v).flatMap(([key,value],i)=>[
            createElement('dt',{key:'k'+i},key),createElement('dd',{key:'v'+i},value)])),
          problem && createElement('div',{className:'atlas-trace'},
            createElement('b',{},problem.id+'　'+problem.title),
            createElement('p',{className:'context'},'建议严重程度'+problem.severity+' · 观察到 '+problem.occurrences+' 次 · '+problem.precondition)),
          row.images?.length > 0 && createElement(EvidenceGallery,{session,turn,run,number:row.number,captions:row.images}),
          row.image_note && createElement('p',{className:'context'},row.image_note)))
    }

    // 以实际步骤、问题和数据恢复状态组织一条原生会话结果，内容全部以纯文本交给 React。
    function ResultReport({session,turn,report}) {
      const info = report.overview
      return createElement('section',{'data-atlas-report':report.run,'aria-label':report.module+'测试结果'},
        createElement('header',{},createElement('h2',{},report.module),createElement('strong',{},info.summary)),
        createElement('p',{className:'context'},[report.environment,
          info.display_count > 0 && '展示 '+info.display_count+' 项',
          info.exercise_count > 0 && '实际操作 '+info.exercise_count+' 项'].filter(Boolean).join(' · ')),
        createElement('p',{className:'context'},info.path.join(' → ')),
        info.validation?.length > 0 && createElement('p',{className:'context'},info.validation.join('。')),
        info.notes.length > 0 && createElement('p',{className:'warn'},info.notes.join('。')),
        report.rows.length > 0 ? createElement('h3',{},'测试用例') : createElement('p',{},'没有已登记的测试用例。'),
        report.rows.map(row=>createElement(ResultCase,{key:row.number,row,run:report.run,session,turn,
          problem:info.issues.find(bug=>bug.case===row.number)})),
        createElement('h3',{},'未覆盖与数据恢复'),
        info.uncovered.length > 0 && createElement('p',{},info.uncovered.join('、')),
        createElement('p',{},(report.active ? '用例 '+report.active+' · ' : '')+(report.recovery || '没有已登记的业务修改。')),
        createElement('p',{className:'context'},'运行号　',createElement('code',{},report.run)))
    }

    // 只给已结束且宿主核实过工具回执的轮次提供报告。切换对话后丢弃原会话的迟到响应。
    function ResultTail({id,turn}) {
      const seq = turn?.start?.seq
      const ready = turn?.status === 'closed'
      const [state,setState] = useState(null)
      useEffect(()=>{
        if (!ready || !id || !Number.isSafeInteger(seq)) return
        const controller = new AbortController()
        reportRequest({action:'reports',session:id,turn:seq},controller.signal)
          .then(response=>response.json()).then(data=>{
            if (!controller.signal.aborted && data.reports?.length) {
              setState({id,seq,reports:data.reports})
              if (data.reports.some(r=>r.reused_access)) {
                window.dispatchEvent(new CustomEvent('atlas-access-updated',{detail:id}))
              }
            }
          }).catch(()=>{ /* 普通对话无报告，离线时仍可阅读已保存的文字结论。 */ })
        return ()=>controller.abort()
      },[id,seq,ready])
      if (!ready || state?.id !== id || state?.seq !== seq) return null
      return state.reports.map(report=>createElement(ResultReport,{key:report.run,session:id,turn:seq,report}))
    }

    return {
      inject: ['slots', 'sessions', 'conversation'],
      // 插槽出现时注册，其他会话组件继续使用宿主原有的编辑和发送逻辑。
      apply(ctx) {
        ctx.slots.inject('conversation.chat.turnTail', () => ctx.slots.register({
          name:'conversation.chat.turnTail',id:'atlas-test-report',order:10,
          inject:id=>({id}),
        }, ResultTail))
        ctx.slots.inject('conversation.composer', () => ctx.slots.register({
          name:'conversation.composer',priority:-1,select:selectAtlasQuestion,
        }, AtlasQuestionSlot))
        ctx.slots.inject('conversation.input.overlay', () => ctx.slots.register({
          name:'conversation.input.overlay',id:'atlas-local-composer',order:0,
          inject:id => {
            const scope = ctx.sessions.scope(id)
            const conversation = scope.get('conversation')
            return {id,input:conversation.input.for(scope),block:conversation.blocks.storeFor(id),
              uploads:conversation.fileUploads,settings:ctx.get('configForms')?.get('ui-conversation')}
          },
        }, ComposerSlot))
        ctx.slots.inject('conversation.input.dock', () => ctx.slots.register({
          name: 'conversation.input.dock', id: 'atlas-site-entry-hint', order: 10,
          // 使用宿主绑定在该会话上的发送接口，保留普通消息草稿和其他会话的输入。
          inject: sessionId => ({
            sendReceipt: text => ctx.sessions.scope(sessionId).get('conversation').send(text),
          }),
        }, SiteEntryHint))
      },
    }
  },
})
