// DSH 把实际选中的主题写入父页 html 的 color-scheme。同源私有卡只读取该值。
{
  const host = window.frameElement?.ownerDocument.documentElement
  if (host) {
    // 改变主题时直接更新颜色，保留当前表单内容与焦点。
    function syncTheme() {
      const scheme = host.style.colorScheme
      document.documentElement.style.colorScheme = scheme === 'dark' || scheme === 'light' ? scheme : ''
    }

    const observer = new MutationObserver(syncTheme)
    // 页面恢复时重新订阅，退出 iframe 时不保留宿主观察器。
    function watchTheme() {
      syncTheme()
      observer.observe(host, {attributes:true, attributeFilter:['style']})
    }

    watchTheme()
    window.addEventListener('pageshow', watchTheme)
    window.addEventListener('pagehide', () => observer.disconnect())
  }
}
