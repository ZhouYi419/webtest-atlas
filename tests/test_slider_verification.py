"""在本机 Chromium 核对业务滑块、本人验证和验证码共存时的分支。"""

from contextlib import ExitStack

import pytest

from test_agent_browser import ref
from test_landing import website
from webtest_atlas import agent_browser as browser


@pytest.mark.browser
def test_active_verification_precedes_otp_and_disappearance_resumes(monkeypatch):
    """发码后弹出本人验证时不再开卡；页面自行移除验证后，在同一窗口恢复原验证码流程。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_WAIT_VERIFICATION_SECONDS", 0.7)
    markup = """<meta charset=utf-8><title>合成登录</title><form onsubmit="return false">
      <input autocomplete=username placeholder=账号><input autocomplete=one-time-code placeholder=短信验证码>
      <button type=button onclick="window.sends=(window.sends||0)+1; gate.showModal()">获取验证码</button></form>
      <dialog id=gate><p>请拖动滑块完成验证</p><button type=button>辅助选项</button></dialog>"""
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site)
        uid = ref(first, "账号")
        origin = worker.inspect(username_ref=uid)
        selected = worker.fill_private("local-account", None, origin, username_ref=uid, login_method="verification_code")
        sent = worker.action("click", ref(selected, "获取验证码"))
        page = worker._active()
        assert sent["human_verification"] is True and sent["render"]["signal"] == "human_verification"
        assert sent["render"]["state"] == "loading" and "otp_input" not in sent and worker.code_fields() == []
        # 仅测试页安排一条“用户已通过”的站点状态变化；浏览器观察代码不操作验证组件。
        page.evaluate("setTimeout(() => gate.close(), 200)")
        resumed = worker.dispatch("wait_for_render", {})
        assert "human_verification" not in resumed and resumed["otp_input"]["state"] == "ready"
        assert resumed["otp_input"]["refs"] == [ref(resumed, "短信验证码")]
        assert page.evaluate("sends") == 1 and visits.count(("GET", "/")) == 1


@pytest.mark.browser
def test_named_frame_visibility_and_timeout_continue(monkeypatch):
    """识别可见的明确验证框并分段等待；帮助文字、普通数值控件、隐藏或通过的验证框不占用运行。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_RENDER_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(browser, "_WAIT_VERIFICATION_SECONDS", 0.05)
    markup = """<meta charset=utf-8><title>业务设置</title>
      <article>操作手册：<p>请拖动滑块完成验证</p></article>
      <form><label>播放速度<input type=range min=1 max=10></label><span>登录保护已启用</span></form>
      <iframe title=滑块验证 src=/verify hidden></iframe>"""
    frame = """<meta charset=utf-8><main id=surface><canvas width=150 height=50></canvas></main>"""
    with website({"/": (200, {}, markup), "/verify": (200, {}, frame)}) as (site, visits), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site)
        assert "human_verification" not in first and first["render"]["state"] == "ready"
        page = worker._active()
        page.evaluate("document.title='滑块验证使用指南'")
        assert "human_verification" not in worker.observe()
        page.locator("iframe").evaluate("el => el.hidden=false")
        assert worker.observe()["human_verification"] is True
        page.wait_for_timeout(1050)
        assert worker.dispatch("wait_for_render", {})["render"]["state"] == "timed_out"
        restarted = worker.dispatch("wait_for_render", {"restart": True})
        assert restarted["render"]["state"] == "loading" and restarted["render"]["waited_seconds"] == 0
        page.frame_locator("iframe").locator("main").evaluate("el => el.innerHTML='<p>验证通过</p>'")
        assert "human_verification" not in worker.dispatch("wait_for_render", {})
        page.locator("iframe").evaluate("el => el.title='安全验证'")
        page.frame_locator("iframe").locator("main").evaluate("el => el.textContent='请拖动滑块完成验证'")
        assert worker.observe()["human_verification"] is True
        page.frame_locator("iframe").locator("main").evaluate("el => el.textContent='已启用加密连接'")
        assert "human_verification" not in worker.observe()
        assert visits.count(("GET", "/")) == 1


@pytest.mark.browser
def test_verification_can_appear_after_card_was_bound(monkeypatch):
    """用户提交卡片前出现挑战时保留空输入框；恢复后重新绑定卡，防止写入遮挡表单。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>登录</title><form><input autocomplete=username placeholder=账号>
      <input autocomplete=one-time-code placeholder=短信验证码></form>
      <section hidden id=captcha><p>拖动滑块完成拼图验证</p></section>"""
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site)
        uid = ref(first, "账号")
        origin = worker.inspect(username_ref=uid)
        worker.fill_private("synthetic", None, origin, username_ref=uid, login_method="verification_code")
        refs = worker.code_fields()
        worker.inspect_code(refs, "local-card", origin)
        page = worker._active()
        page.locator("#captcha").evaluate("el => el.hidden=false")
        with pytest.raises(browser.BrowserTaskError, match="本人验证"):
            worker.fill_code("local-card", "123456", origin)
        assert page.locator("input[autocomplete=one-time-code]").input_value() == ""
        with pytest.raises(browser.BrowserTaskError, match="本人验证"):
            worker.inspect_code(refs, "new-card", origin)
        assert worker.observe()["human_verification"] is True
        page.locator("#captcha").evaluate("el => el.hidden=true")
        assert worker.observe()["otp_input"]["state"] == "ready"


@pytest.mark.browser
def test_verification_form_changes_and_resumes_without_another_site_action(monkeypatch):
    """点图变化成设备确认时连续观察，验证期间不动页面，只有站点结束验证后才续办。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_WAIT_VERIFICATION_SECONDS", 0.05)
    markup = """<meta charset=utf-8><title>申请登录</title>
      <form><input autocomplete=username placeholder=账号><input autocomplete=one-time-code placeholder=短信验证码>
      <button type=button onclick="counter++;gate.showModal()">获取验证码</button></form>
      <dialog id=gate aria-label=人机验证><h2>人机验证</h2><p>请本人按提示选择图片，验证完成后继续。</p>
      <button type=button onclick="touches++">选择图片<canvas></canvas></button></dialog>
      <script>let counter=0,touches=0</script>"""
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site)
        account = ref(first, "账号")
        origin = worker.inspect(username_ref=account)
        selected = worker.fill_private("local-test-account", None, origin, username_ref=account, login_method="verification_code")
        active = worker.action("click", ref(selected, "获取验证码"))
        assert active["human_verification"] is True and worker.code_fields() == []
        assert "performed" not in worker.action("click", ref(active, "选择图片"))
        page = worker._active()
        page.evaluate("gate.innerHTML='<h2>登录确认</h2><p>请在手机上批准登录请求</p>'")
        assert worker.dispatch("wait_for_render", {})["human_verification"] is True
        page.evaluate("gate.close()")
        resumed = worker.dispatch("wait_for_render", {})
        assert resumed["otp_input"]["state"] == "ready" and "human_verification" not in resumed
        assert page.evaluate("[counter,touches]") == [1, 0] and visits.count(("GET", "/")) == 1


@pytest.mark.browser
def test_only_active_challenge_or_device_confirmation_blocks_business_choices(monkeypatch):
    """普通图片、扫码方式按钮、隐藏内嵌页和短信字段不会挡住任务，实际扫码和人机勾选才等待。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>登录</title><section id=zone><h2>封面素材</h2>
      <p>请选择一张图片</p><button>正面照<canvas></canvas></button><button>请用手机扫码登录</button></section>
      <form aria-label=安全验证><label>请输入短信验证码<input name=captcha></label></form>
      <iframe hidden src=/widget title=人机验证></iframe>"""
    frame = """<meta charset=utf-8><main><label><input type=checkbox>我不是机器人</label></main>"""
    with website({"/": (200, {}, markup), "/widget": (200, {}, frame)}) as (site, _), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site)
        assert "human_verification" not in first
        page = worker._active()
        page.locator("iframe").evaluate("el => el.hidden=false")
        assert worker.observe()["human_verification"] is True
        page.frame_locator("iframe").locator("input").evaluate("el => el.checked=true")
        assert "human_verification" not in worker.observe()
        page.evaluate("zone.innerHTML='<p>请用手机扫描二维码确认登录</p><canvas aria-label=登录二维码></canvas>'")
        assert worker.observe()["human_verification"] is True
        page.evaluate("zone.innerHTML='<p>二维码已过期，请刷新</p><button>刷新二维码</button>'")
        assert "human_verification" not in worker.observe()


@pytest.mark.browser
def test_model_can_bind_a_unique_current_verification_hint(monkeypatch):
    """站点自定义本人步骤可以用其当前短提示绑定；普通指令、重复文案或旧引用不能发起等待。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    monkeypatch.setattr(browser, "_WAIT_VERIFICATION_SECONDS", 0.05)
    hint = "请把随附卡片放到桌面感应区"
    markup = f"""<meta charset=utf-8><title>登录站</title><div><h2>身份核验</h2>
      <p id=prompt>{hint}</p><p id=extra>{hint}</p></div>
      <div><p id=business>请确认封面大小</p><button>封面</button></div>"""
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site)
        assert "human_verification" not in first
        assert "human_verification" not in worker.action("wait_for_user", value=hint)
        page = worker._active()
        page.locator("#extra").evaluate("el => el.remove()")
        assert "human_verification" not in worker.action("wait_for_user", value="请确认封面大小")
        assert "human_verification" not in worker.action("wait_for_user", ref=ref(first, "封面"))
        assert worker.action("wait_for_user", value=hint)["human_verification"] is True
        page.evaluate("document.getElementById('prompt').after(Object.assign(document.createElement('p'),{innerText:'验证通过'}))")
        assert "human_verification" not in worker.dispatch("wait_for_render", {})


@pytest.mark.browser
def test_late_gate_precedes_selected_private_credentials(monkeypatch):
    """身份卡确认后才出现验证时保持原表单，站点在前台撤下提示后可用同一身份继续。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>登录</title><form><input autocomplete=username placeholder=账号>
      <input type=password placeholder=密码></form><dialog id=gate><p>请在手机上确认登录请求</p></dialog>"""
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = browser._Session(resources)
        initial = worker.start(site)
        uid, pwd = ref(initial, "账号"), ref(initial, "密码")
        origin = worker.inspect(username_ref=uid, password_ref=pwd)
        page = worker._active()
        page.evaluate("gate.showModal()")
        paused = worker.fill_private("fixture", "fixture-only", origin, username_ref=uid, password_ref=pwd, login_method="password")
        assert paused["human_verification"] and "performed" not in paused
        assert all(field.input_value() == "" for field in page.locator("input").all())
        page.evaluate("gate.close()")
        latest = worker.observe()
        uid, pwd = ref(latest, "账号"), ref(latest, "密码")
        origin = worker.inspect(username_ref=uid, password_ref=pwd)
        done = worker.fill_private("fixture", "fixture-only", origin, username_ref=uid, password_ref=pwd)
        assert done["performed"]["action"] == "fill_private"


@pytest.mark.browser
def test_default_qr_panel_leaves_password_choice_available(monkeypatch):
    """默认已画出二维码时仍允许切换密码，强制扫码弹层不会被其背后的密码页签误消除。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<meta charset=utf-8><title>登录</title><main>
      <button role=tab>扫码登录</button><button role=tab onclick="qr.hidden=true;pwd.hidden=false">密码登录</button>
      <section id=qr aria-label=扫码登录><p>请使用手机扫描二维码确认登录</p><canvas></canvas></section>
      <form hidden id=pwd><input type=password placeholder=账户密码></form></main>
      <dialog id=gate aria-label=安全验证><p>请使用手机扫描二维码确认登录</p><canvas></canvas></dialog>"""
    with website({"/": (200, {}, markup)}) as (site, _), ExitStack() as resources:
        worker = browser._Session(resources)
        first = worker.start(site, login_method="password")
        assert "human_verification" not in first
        page = worker._active()
        page.evaluate("""() => { const child = document.createElement('iframe'); child.title='扫码登录';
            child.srcdoc='<main><p>请使用手机扫描二维码确认登录</p><canvas></canvas></main>'; qr.replaceChildren(child) }""")
        page.frame_locator("iframe").locator("canvas").wait_for()
        available = worker.observe()
        assert "human_verification" not in available
        selected = worker.action("click", ref(available, "密码登录"))
        assert ref(selected, "账户密码") and "human_verification" not in selected
        page.evaluate("gate.showModal()")
        assert worker.observe()["human_verification"] is True
        page.evaluate("gate.close()")
        assert "human_verification" not in worker.observe()
