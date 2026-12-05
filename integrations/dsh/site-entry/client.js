// 由 DSH 加载到本项目的原生会话，在可以打字的位置标出当前支持的输入。
window.__ModuleLoader__.load({
  id: 'webtest-atlas-site-entry',
  factory(require) {
    const { createElement, useEffect, useRef, useState } = require('react')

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
      }, notice || '发网址可查看首页。密码和验证码只填本机卡，完整手机号或邮箱请用私密点名。', id && createElement(PrivateCommand,{key:id,id,sendReceipt}))
    }

    return {
      inject: ['slots', 'sessions', 'conversation'],
      // 插槽出现时注册，其他会话组件继续使用宿主原有的编辑和发送逻辑。
      apply(ctx) {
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
