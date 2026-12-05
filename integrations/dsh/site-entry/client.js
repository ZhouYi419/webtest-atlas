// 由 DSH 加载到本项目的原生会话，在可以打字的位置标出当前支持的输入。
window.__ModuleLoader__.load({
  id: 'webtest-atlas-site-entry',
  factory(require) {
    const { createElement, useEffect, useRef, useState, useSyncExternalStore } = require('react')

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

    // 普通输入框保留原生草稿、附件和发送功能；完整登录标识在独立 iframe 接收。
    function PrivateCommand({id,sendReceipt}) {
      const frame = useRef(null)
      const pending = useRef(false)
      const [open,setOpen] = useState(false)
      const [height,setHeight] = useState(164)
      useEffect(() => {
        if (!open) return
        // 仅处理本会话的私有 iframe 回执。送入 DSH 的字符串必须由本机端替换过身份标识。
        async function receive(event) {
          if (event.origin !== location.origin || !frame.current || event.source !== frame.current.contentWindow || event.data?.session !== id) return
          const {type,command,height} = event.data
          if (type === 'atlas-command-close') { if (!pending.current) setOpen(false); return }
          if (type === 'atlas-command-size' && Number.isInteger(height)) { setHeight(Math.min(Math.max(height,100),520)); return }
          if (type !== 'atlas-command-send' || pending.current || typeof command !== 'string'
              || !/本机身份引用 [\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/iu.test(command)) return
          pending.current = true
          try { await sendReceipt(command); setOpen(false) }
          catch { frame.current?.contentWindow?.postMessage({type:'atlas-command-failed',session:id},location.origin) }
          finally { pending.current = false }
        }
        window.addEventListener('message',receive)
        return () => window.removeEventListener('message',receive)
      },[open,id,sendReceipt])
      if (open) return createElement('iframe',{ref:frame,title:'本机私密点名',src:'/atlas-private/command#' + new URLSearchParams({session:id}),
        style:{width:'100%',height:height+'px',maxHeight:'60dvh',border:0,colorScheme:'inherit'}})
      return createElement('button',{type:'button','data-atlas-private-command':'',onClick:() => setOpen(true),
        style:{font:'inherit',color:'inherit',background:'transparent',border:'1px solid currentColor',borderRadius:6,padding:'1px 7px',marginInlineStart:6,cursor:'pointer'}},'私密点名')
    }

    // 空白及已有会话共用输入框上方的插槽，随宿主配色和字体显示。
    function SiteEntryHint({ sessionId, session, sendReceipt }) {
      const id = sessionId ?? session?.sessionId
      const frame = useRef(null)
      const submitting = useRef(null)
      const lastCompletion = useRef(0)
      const [card, setCard] = useState(null)
      const [height, setHeight] = useState(200)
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
            setHeight(Math.max(80, Math.min(680, event.data.height)))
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
        key:card.run + '-' + card.revision, ref:frame, title:'当前站点的本机登录卡',
        src:'/atlas-private/card#' + new URLSearchParams({session:id,run:card.run}),
        style:{width:'100%',height:height+'px',maxHeight:'min(60dvh, 680px)',border:0,colorScheme:'inherit'},
      })
      return createElement('div', {
        'data-atlas-site-entry-hint': '',
        style: {
          boxSizing: 'border-box', width: '100%', maxWidth: 'var(--dsh-composer-card-max-width)',
          marginInline: 'auto', padding: '0.35em 1em', fontSize: '0.85em', lineHeight: 1.5,
        },
      }, notice || '发网址可查看站点。登录时可在消息中标明账号和密码，验证码填本机卡。', id && createElement(PrivateCommand,{key:id,id,sendReceipt}))
    }

    return {
      inject: ['slots', 'sessions', 'conversation'],
      // 插槽出现时注册，其他会话组件继续使用宿主原有的编辑和发送逻辑。
      apply(ctx) {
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
