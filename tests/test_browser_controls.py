"""用实际请求和页面变化核实浏览器的登录边界，不依赖站点固定文案。"""

from contextlib import ExitStack, contextmanager
import secrets

import pytest

from test_agent_browser import ref, running
from test_landing import website
from webtest_atlas.agent_browser import BrowserTaskError, _Session, browser_action
from webtest_atlas.agent_transport import ControlDenied
from webtest_atlas.browser_tasks import login_transport_feedback
from webtest_atlas.landing import PageFailure, login_controls, login_form_action, switch_password_mode

pytestmark = pytest.mark.browser
FIELDS = """<label>用户名<input autocomplete=username name=login></label>
<label>口令<input type=password autocomplete=current-password name=secret></label>"""


@contextmanager
def login_page(markup, *, explore=True, status=200):
    """建立本机合成站，返回填写后的当前观察和站点实收请求。"""
    routes = {"/": (200, {}, '<meta charset=utf-8><title>测试入口</title>' + markup),
              "/session": (status, {}, "<title>工作台</title><p>仅合成用户可见</p>")}
    with website(routes) as (origin, visits), ExitStack() as stack:
        worker = _Session(stack)
        first = worker.start(origin, login_method="password", explore=explore)
        fields = {"username_ref": ref(first, "用户名"), "password_ref": ref(first, "口令")}
        source = worker.inspect(**fields)
        filled = worker.fill_private("fixture-only", secrets.token_hex(14), source, **fields)
        yield worker, filled, visits


@pytest.mark.parametrize("override", [False, True])
def test_form_controls_named_like_native_properties(monkeypatch, override):
    """与原生属性同名的字段不能使合法提交报错，也不能掩盖实际跨站目标或覆盖按钮声明。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    hidden = "".join(f'<input type="hidden" name="{name}" value="wrong">'
                     for name in ("id", "action", "method", "target", "elements"))
    attrs = 'method=get action=/other target=_blank' if override else 'method=post action=/session'
    button = 'formmethod=post formaction=/session formtarget=_self' if override else ''
    markup = f'<form {attrs}>{hidden}{FIELDS}<button {button}>登录</button></form>'
    with login_page(markup) as (worker, filled, visits):
        page = worker._active()
        assert login_form_action(page) == page.url.rstrip("/") + "/session"
        result = worker.action("submit_login", ref(filled, "登录"))
        assert "仅合成用户可见" in result["snapshot"]
        assert [path for method, path in visits if method == "POST"] == ["/session"]
    with website({}) as (other, external):
        markup = markup.replace("/session", other + "/session")
        with login_page(markup) as (worker, filled, visits):
            with pytest.raises(PageFailure) as exc:
                login_form_action(worker._active())
            assert exc.value.code == "out_of_scope"
            with pytest.raises(ControlDenied):
                worker.action("submit_login", ref(filled, "登录"))
            assert not external and not any(method == "POST" for method, _ in visits)


@pytest.mark.parametrize(("label", "action"), [
    ("登 录", "click"), ("进入工作空间", "submit_login"), ("Iniciar sesión", "click"), ("Accéder", "press"),
])
def test_localized_submit_and_external_owner(monkeypatch, label, action):
    """异名、分字和表单外关联按钮支持相同登录流程；回车也要检查默认按钮。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = f"""<form id=auth method=post action=/session>{FIELDS}
        <label><input type=checkbox required>同意用户协议</label></form>
        <button form=auth>{label}</button>"""
    with login_page(markup) as (worker, filled, visits):
        assert filled["private_fields_visible"] and filled["login_form_active"]
        with pytest.raises(ControlDenied, match="必填"):
            worker.action("submit_login", ref(filled, label))
        checked = worker.action("click", ref(filled, "同意用户协议"))
        assert "[checked]" in checked["snapshot"]
        with pytest.raises(BrowserTaskError, match="变化"):
            worker.action("click", ref(filled, label))
        target = "口令" if action == "press" else label
        result = worker.action(action, ref(checked, target), "Enter" if action == "press" else None)
        assert "仅合成用户可见" in result["snapshot"]
        assert not result.get("login_form_active") and not result.get("private_fields_visible")
        assert visits.count(("POST", "/session")) == 1


@pytest.mark.parametrize("explore", [True, False])
def test_spa_submit_only_once(monkeypatch, explore):
    """无原生表单时按局部容器核对，单独的显隐按钮、重复观察和切换动作名不能重复提交。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = f"""<div role=form>{FIELDS}<button aria-pressed=false onclick="window.eye=1">开关</button>
        <div role=button tabindex=0 onclick="fetch('/session',{{method:'POST'}})">Weiter</div></div>"""
    with login_page(markup, explore=explore) as (worker, filled, visits):
        with pytest.raises(ControlDenied):
            worker.action("submit_login", ref(filled, "开关"))
        worker.action("submit_login", ref(filled, "Weiter"))
        current = worker.observe()
        with pytest.raises(ControlDenied, match="已尝试"):
            worker.action("click", ref(current, "Weiter"))
        with pytest.raises(ControlDenied) as twice:
            worker.action("submit_login", ref(worker.observe(), "Weiter"))
        assert twice.value.repeated and not worker._active().evaluate("window.eye")
        assert visits.count(("POST", "/session")) == 1


def test_wrong_owner_and_unsafe_controls_do_not_submit(monkeypatch):
    """同页不同表单、伪装查询、另一个来源、改密、混合协议及被替换的字段均不能授权提交。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    with website({}) as (foreign, outside):
        markup = f"""<form id=auth method=post action=/session>{FIELDS}
            <button formaction="{foreign}/session">访问账户</button>
            <button>保 存资料</button><button>注册</button><button>重置密码</button>
            <button formaction="/save">查询</button>
            <label><input type=checkbox required>同意用户协议并订阅营销短信</label>
            <button>继续</button></form>
            <form method=post action=/session><button>登录</button></form>"""
        with login_page(markup) as (worker, filled, visits):
            with pytest.raises(ControlDenied, match="协议"):
                worker.action("click", ref(filled, "同意用户协议并订阅营销短信"))
            for name in ("访问账户", "保 存资料", "注册", "重置密码", "查询", "登录"):
                with pytest.raises(ControlDenied):
                    worker.action("submit_login", ref(filled, name))
            with pytest.raises(ControlDenied):
                worker.action("press", ref(filled, "口令"), "Enter")
            with pytest.raises(ControlDenied):
                worker.action("reopen_entry")
            worker._active().locator("[type=password]").evaluate("el => el.replaceWith(el.cloneNode())")
            with pytest.raises(ControlDenied, match="变化"):
                worker.action("submit_login", ref(worker.observe(), "继续"))
            assert not outside and all(method != "POST" for method, _ in visits)


def test_same_origin_fields_in_different_forms_are_not_filled(monkeypatch):
    """同源的两个表单不能拼成一组可填写的身份字段。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = "<form>" + FIELDS.replace("</label>\n", "</label></form><form>") + "</form>"
    with pytest.raises(ControlDenied, match="同一登录区域"), login_page(markup):
        pytest.fail("不应向跨表单字段填写身份")


def test_submit_without_binding_denied_across_worker(monkeypatch):
    """真实 IPC 返回可恢复的拒绝，不泄露控件信息或让重复观察重置拒绝计数。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = f"<form method=post>{FIELDS}<button>登录</button></form>"
    with website({"/": (200, {}, markup)}) as (site, visits), running(site, explore=True) as (handle, page):
        for repeated in (False, True):
            with pytest.raises(ControlDenied) as error:
                browser_action(handle, "submit_login", ref=ref(page, "登录"))
            assert error.value.repeated is repeated
            page = browser_action(handle, "observe")
        assert all(method != "POST" for method, _ in visits)


def test_search_landmark_and_localized_button(monkeypatch):
    """搜索结构允许非中文按钮触发只读查询，同一区域的保存操作仍拦截。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<form role=search method=post action=/lookup><input type=search aria-label=条件>
        <button type=button>保存</button><button>Rechercher</button></form>
        <form method=post action=/unknown><button>其他操作</button></form>"""
    with website({"/": (200, {}, markup), "/lookup": (200, {}, "<p>已查到结果</p>")}) as (site, visits):
        with running(site, explore=True) as (handle, page):
            with pytest.raises(ControlDenied):
                browser_action(handle, "click", ref=ref(page, "保存"))
            with pytest.raises(ControlDenied):
                browser_action(handle, "click", ref=ref(page, "其他操作"))
            assert ("POST", "/unknown") not in visits
            result = browser_action(handle, "click", ref=ref(page, "Rechercher"))
            assert "已查到结果" in result["snapshot"] and visits.count(("POST", "/lookup")) == 1


def test_read_filter_reset_and_unsafe_business_actions(monkeypatch):
    """状态筛选允许带有审批术语。真正的驳回、保存和重置密码仍在派发前拒绝。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<form action=/list method=get><label>状态<select name=state>
        <option value="">全部</option><option value="rejected">已驳回</option></select></label>
        <button>查询</button><button type=reset>重置</button></form>
        <form action=/decision method=post><button>驳回</button><button>保存</button>
        <button>重置密码</button></form>
        <form action=/save><select aria-label=修改审批结果 onchange="fetch('/save')">
        <option>通过</option><option>驳回</option></select><button>查询</button></form>"""
    with website({"/": (200, {}, markup)}) as (origin, visits), running(origin, explore=True) as (handle, page):
        page = browser_action(handle, "select", ref=ref(page, "状态"), value="已驳回")
        assert "已驳回" in page["snapshot"]
        page = browser_action(handle, "click", ref=ref(page, "重置"))
        for name in ("驳回", "保存", "重置密码", "修改审批结果"):
            with pytest.raises(ControlDenied):
                if name == "修改审批结果":
                    browser_action(handle, "select", ref=ref(page, name), value="驳回")
                else:
                    browser_action(handle, "click", ref=ref(page, name))
            page = browser_action(handle, "observe")
        assert not any(method == "POST" or path.startswith(("/decision", "/save")) for method, path in visits)


def test_linked_authentication_panel_and_legacy_submit(monkeypatch):
    """两条入口都能识别未翻译的关联面板，旧入口也不把资料保存当成登录。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = f"""<button role=tab aria-controls=panel onclick="panel.hidden=false">Accéder</button>
        <form method=post action=/session id=panel hidden>{FIELDS}<button>Weiter</button></form>"""
    with website({"/": (200, {}, markup)}) as (site, visits), ExitStack() as stack:
        worker = _Session(stack)
        worker.start(site, explore=True)
        assert worker.login_options()["methods"] == ["password"]
        page = worker._active()
        assert switch_password_mode(page) and login_controls(page)
        page.locator("form button").evaluate("el => el.textContent = '保 存资料'")
        assert not login_controls(page)
        assert all(method != "POST" for method, _ in visits)


def test_code_issuer_is_distinct_from_submitter(monkeypatch):
    """不同语言的脚本发码和提交并排，必须选定验证码方式并且只发一次。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = """<section><input autocomplete=username aria-label=Cuenta>
        <input autocomplete=one-time-code aria-label=Clave>
        <button onclick="fetch('/issue',{method:'POST'})">Enviar</button>
        <button onclick="fetch('/session',{method:'POST'})">Validar</button></section>"""
    routes = {"/": (200, {}, markup), "/issue": (200, {}, ""), "/session": (200, {}, "")}
    with website(routes) as (site, visits), ExitStack() as stack:
        worker = _Session(stack)
        first = worker.start(site, login_method="verification_code", explore=True)
        with pytest.raises(ControlDenied):
            worker.action("send_code", ref(first, "Enviar"))
        user = ref(first, "Cuenta")
        origin = worker.inspect(username_ref=user)
        filled = worker.fill_private("fixture-only", None, origin, username_ref=user)
        with pytest.raises(ControlDenied):
            worker.action("submit_login", ref(filled, "Validar"))
        sent = worker.action("send_code", ref(filled, "Enviar"))
        with pytest.raises(ControlDenied, match="已操作发码"):
            worker.action("click", ref(sent, "Enviar"))
        worker.inspect_code([ref(sent, "Clave")], "fixture", origin)
        worker.fill_code("fixture", "023419", origin)
        worker.action("click", ref(worker.observe(), "Validar"))
        assert visits.count(("POST", "/issue")) == visits.count(("POST", "/session")) == 1


@pytest.mark.parametrize("status", [200, 401])
def test_delayed_fetch_after_login_click(monkeypatch, status):
    """模拟表单保持可见、按钮先进入加载状态，随后异步发出 POST。页面没报错时不推断密码错误。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    markup = f"""<form onsubmit="return false">{FIELDS}
        <button onclick="this.innerText='加载中';setTimeout(() => fetch('/session',{{method:'POST'}})
            .then(r => {{if (r.ok) document.body.innerHTML='已进工作台';else this.innerText='登 录'}}),850)">登 录</button></form>"""
    with login_page(markup, status=status) as (worker, filled, visits):
        result = worker.action("submit_login", ref(filled, "登 录"))
        assert result["login_transport"] == {"state":"response", "http_status":status}
        assert "action_network" not in result
        assert f"HTTP {status}" in login_transport_feedback(result["login_transport"])
        latest = worker.action("observe")
        if status == 200:
            assert "已进工作台" in latest["snapshot"]
        else:
            assert latest["login_form_active"] and latest["last_login_transport"] == result["login_transport"]
            with pytest.raises(ControlDenied, match="已尝试"):
                worker.action("click", ref(latest, "登 录"))
        assert visits.count(("POST", "/session")) == 1


def test_script_login_reports_blocked_post_without_forwarding(monkeypatch):
    """脚本临时选择另一来源时，记录执行端的拦截，不能透出接口、查询参数或请求体。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    with website({}) as (other, outside):
        markup = f"""<form onsubmit="return false">{FIELDS}
            <button type=button onclick="fetch('{other}/session?probe=hidden',{{method:'POST'}}).catch(()=>{{}})">进入</button></form>"""
        with login_page(markup) as (worker, filled, visits):
            result = worker.action("submit_login", ref(filled, "进入"))
            assert result["login_transport"] == {"state":"blocked_origin"}
            assert "未送达" in login_transport_feedback(result["login_transport"])
            assert not outside and all(method != "POST" for method, _ in visits)
