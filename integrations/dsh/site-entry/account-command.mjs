// 私有指令只输出重新组装的站点、明确方式和本机引用。原始文字不会写入 DSH 消息或草稿。
export function parseAccountCommand(value) {
  if (typeof value !== 'string' || value.length > 2000) return null
  const command = value.trim().replace(/^[\s]*(?:请帮我|请|帮我|麻烦)\s*/u,'').replace(/[。！!]+$/u,'')
  const matches = [...command.matchAll(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,63}|(?<![A-Z\d])(?:\+\d[\d -]{6,19}\d|1[3-9]\d{9})(?![A-Z\d])/giu)]
  if (matches.length !== 1) return null
  const identifier = matches[0][0]
  const cleaned = command.replace(identifier,'●')
  // 两种常用顺序均可，余下文字只接受一个明确的站名或 HTTP 网址及可选环境。
  const identity = '(?:用|使用|以)\\s*(?:手机号(?:码)?|邮箱|账号)?\\s*●\\s*(?:的)?\\s*'
  const mode = '(短信验证码|邮箱验证码|验证码|账号密码|密码)?(?:方式)?'
  const forward = cleaned.match(new RegExp('^' + identity + mode + '\\s*登[录陆]\\s*(.*)$','u'))
  const reverse = cleaned.match(new RegExp('^登[录陆]\\s*(.+?)[，,\\s]+' + identity + mode + '(?:登[录陆])?$','u'))
  if (!forward && !reverse) return null
  const method = forward ? forward[1] : reverse[2]
  const targetText = (forward ? forward[2] : reverse[1]).trim()
  const targetParts = targetText.split(/\s*[，,]\s*/u)
  let [target, environment] = targetParts
  if (targetParts.length > 2 || (environment && !/^[\p{L}\p{N}_ -]{1,35}环境$/u.test(environment))) return null
  if (/^https?:\/\//iu.test(target)) {
    try {
      const url = new URL(target)
      if (url.username || url.password || /[\s\\<>]/u.test(target)) return null
    } catch { return null }
    // 可访问地址本身会进入普通工具；含秘密的 URL 或附加口令不能伪装成公开目标。
    if (/[?&#](?:password|passwd|secret|token|key|otp|code)=/iu.test(target)) return null
  } else if (target && (!/^[\p{L}\p{N}_][\p{L}\p{N}_. -]{0,62}$/u.test(target)
      || /密码|口令|验证码|\b(?:password|passwd|secret|token|otp)\b/iu.test(target))) return null
  if (environment && /密码|口令|验证码/iu.test(environment)) return null
  const label = method?.includes('验证码') ? '验证码' : method?.includes('密码') ? '密码' : ''
  const scope = target ? '登录' + target : '登录上次站点'
  return {identifier, commandPrefix:scope + (environment ? '，' + environment : '') + (label ? '，使用' + label + '登录' : '') + '，使用本机身份引用 '}
}
