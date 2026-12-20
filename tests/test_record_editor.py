"""从真实浏览器覆盖脚本编辑器、异源数据接口和整表回传，独立核实改动与恢复。"""

import json
from contextlib import ExitStack, contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import sleep

import pytest

from test_functional_flow import approve, private, propose
from test_landing import website
from test_query_testing import running_test
from webtest_atlas import functional_tests
from webtest_atlas.action_evidence import field_image
from webtest_atlas.agent_browser import _Session
from webtest_atlas.report_evidence import private_evidence
from webtest_atlas.site_config import SiteConfigError


EDITOR = """<!doctype html><meta charset=utf-8><title>轮播管理</title>
<main><h1>编辑广告位</h1><form hidden>
<img alt="已选图片" width=20 height=20>
<label>标题<input id="headline"></label>
<label>到期日期<input id="dueDate" type="text" placeholder="日期"></label>
<div><span>排序</span><div id="weight">
<label><input type="radio" value="2">普通</label>
<label><input type="radio" value="4">优先</label>
</div></div>
<button>保存</button></form></main>
<script>
const service = '$API', form = document.querySelector('form'), fault = '$FAULT';
const controls = [...form.querySelectorAll('[type=radio]')];
for (const el of controls) el.onchange=()=>{ for(const other of controls) other.checked = other===el; };
const load = async () => {
  const result = await (await fetch(service, {credentials:fault==='cookie'?'include':'same-origin'})).json();
  const data = result.data || result.result || result;
  if (fault==='ambiguous') await (await fetch(service+'/copy')).json();
  if (fault.startsWith('cache')) {
    const different = data.headline !== '合成素材';
    const account = different && fault==='cache-account' ? 999 : data.id;
    const credential = different && fault==='cache-login' ? 'change' : 'unchanged';
    localStorage.setItem('auth-info', JSON.stringify({profile:{...data,id:account},credential}));
  }
  const title = document.getElementById('headline'), date = document.getElementById('dueDate');
  form.querySelector('img').src=data.poster;
  let chosen = data.dueDate;
  date.onkeydown = e => {
    if(e.key==='Enter'){
      e.preventDefault();
      chosen=date.value;
      if(fault==='enter-save') form.requestSubmit();
    }
  };
  date.onblur = () => {
    date.value=chosen;
    if(fault==='change-on-blur') title.value='不同的标题';
  };
  title.value=data.headline;
  date.value=chosen;
  for(const el of controls) el.checked=Number(el.value)===(data.weight===9 ? 4 : data.weight===8 ? 2 : data.weight);
  form.onsubmit=async e=>{
    e.preventDefault();
    const body = {headline:title.value,dueDate:chosen,weight:Number(controls.find(el=>el.checked).value),poster:data.poster};
    if(fault==='coded' && body.weight===4) body.weight=9;
    if(['same-origin','wrong-id','wrapped'].includes(fault)) body.id=data.id+(fault==='wrong-id'?1:0);
    if(fault==='extra' || fault==='proxy-reject') body.approve=true;
    if(fault==='poster') body.poster='/different';
    if(fault==='other') body.weight = body.weight===2 ? 4 : 2;
    const url = fault==='same-origin' ? form.action : service+(fault==='address'?'/copy':'');
    const response = await fetch(url, {method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(body)});
    if(fault==='consumed'){
      if(response.bodyUsed || !(await response.json()).success)throw Error('页面自己的回执被消耗');
      form.querySelector('output').innerText='保存成功';
    }
  };
  form.hidden=false;
};
if(fault==='same-origin'){
  form.action='/content/change';
  const panel=document.createElement('dialog');
  const open=document.createElement('button');
  open.setAttribute('aria-haspopup','dialog');
  open.textContent='修改排期';
  open.onclick=()=>{panel.showModal();load()};
  form.replaceWith(open,panel);
  panel.append(form);
} else load();
</script>"""


INVENTORY = """<!doctype html><meta charset=utf-8><title>仓库配置</title><main>
<section role="form" data-id="81" data-autosave hidden>
<label>容量<input name="capacity" type="number"></label>
<label>储区<select name="zone"><option value="A">常温</option><option value="B">冷藏</option></select></label>
<label>缺货提醒<input type="checkbox" name="reminder"></label>
</section></main><script>
const endpoint='$API', section=document.querySelector('section');
async function load(){
    const {record}=await (await fetch(endpoint)).json();
    for (const el of section.querySelectorAll('input,select')) {
        if(el.type==='checkbox')el.checked=record[el.name];
        else el.value=record[el.name];
        el.onchange=()=>{
            const next=el.type==='checkbox'?el.checked:el.type==='number'?el.valueAsNumber:el.value;
            return fetch(endpoint,{method:'PATCH',headers:{'Content-Type':'application/json'},
                body:JSON.stringify({id:record.id,[el.name]:next})});
        };
    }
    section.hidden=false;
}
load();
</script>"""


STOCK = """<!doctype html><meta charset=utf-8><title>补货配置</title><main>
<form method="post" hidden><input type="hidden" name="id" value="81">
<label>补货数量<input name="capacity" type="number"></label>
<button type="submit">保存</button></form></main><script>
const endpoint='$API', fault='$FAULT', form=document.querySelector('form');
async function load(){
    const {record}=await (await fetch(endpoint)).json();
    form.elements.capacity.value=record.capacity;
    form.action=new URL(fault==='stock-resource'?'/unrelated/update':'/warehouse/config/update',endpoint);
    form.onsubmit=async e=>{
        e.preventDefault();
        const change={capacity:form.elements.capacity.valueAsNumber};
        if (fault!=='stock-missing') change.id=record.id+(fault==='stock-object'?1:0);
        const address=fault==='stock-route'?form.action.replace('update','save'):form.action;
        return fetch(address,{method:fault==='stock-method'?'PATCH':'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify(change)});
    };
    form.hidden=false;
}
load();
</script>"""


@contextmanager
def record_editor(fault=""):
    """按场景切换同来源弹窗或分离接口，服务端记录真实读取、整表提交和恢复。"""
    with website({"/cover.svg": (200, {"Content-Type": "image/svg+xml"},
                                  '<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18"/>')}) as (assets, _):
        original = dict(headline="合成素材", dueDate="2027-03-02", weight=9 if fault == "coded" else 4,
                        poster=assets + "/cover.svg")
        stock = fault.startswith("stock-")
        inventory = fault in {"inventory", "rest"} or stock
        if inventory:
            original = dict(capacity=125, zone="A", reminder=True)
        path = "/warehouse/config" if inventory else "/content/slot"
        if stock or fault == "rest":
            path += "/82" if fault == "stock-number" else "/81"
        state, calls, reads = dict(original), [], []

        class Receiver(BaseHTTPRequestHandler):
            """合成数据服务只允许浏览器测试页面跨来源读写。"""

            def respond(self, body):
                """回应浏览器预检和实际请求，跨来源的调用也须走浏览器正常 CORS。"""
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", editor)
                if fault == "cookie":
                    self.send_header("Access-Control-Allow-Credentials", "true")
                    self.send_header("Set-Cookie", f"member={int(len(reads)>1)}; Path=/content; HttpOnly")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                split = self.command == "POST" and fault in {"unread", "consumed", "truncated"}
                if split:
                    self.send_header("Cache-Control", "no-store")
                if split and fault == "truncated":
                    self.send_header("Content-Length", "4096")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
                if split:
                    # 响应头和首段先到，稍后才关闭连接。页面可能根本不消费 fetch 的响应体。
                    self.wfile.flush()
                    sleep(.15)

            def do_OPTIONS(self):
                """允许合成编辑器的 JSON 预检。"""
                self.respond({})

            def do_GET(self):
                """同一可见字段可属于不同记录，切换记录时只更改服务端编号。"""
                if self.path == "/editor" and fault == "same-origin":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(page.encode())
                    return
                if self.path not in {path, path + "/copy"}:
                    self.send_error(404)
                    return
                reads.append(dict(state))
                key = 82 if fault == "object" and len(reads) > 1 else 81
                row = {"id": key, **state}
                wrapper = "record" if inventory else "result" if fault == "wrapped" else "data"
                self.respond({wrapper: row})

            def do_POST(self):
                """独立记下真正抵达的地址、请求体和次数，包括不应放行的意外地址。"""
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, data))
                if fault == "proxy-ignored":
                    self.respond({"success": True, "requestId": "SCHED-IGNORED"})
                    return
                state.update({k: v for k, v in data.items() if k in original})
                if fault == "changed-code":
                    state["weight"] = 8
                self.respond({"success": True, "requestId": "SCHED-" + str(len(calls))})

            do_PATCH = do_POST

            def log_message(self, *args):
                """仅用内存调用记录验证，不输出请求。"""

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
            host = f"http://127.0.0.1:{server.server_port}"
            api = host + path
            template = STOCK if stock else INVENTORY if inventory else EDITOR
            page = template.replace("$API", api).replace("$FAULT", fault)
            if fault == "consumed":
                page = page.replace("</form>", "<output></output></form>")
            if fault in {"proxy-reject", "proxy-ignored"}:
                page = page.replace('<input type="radio"', '<i></i><input type="radio"')
                page += """<style>input[type=radio]{opacity:0;pointer-events:none}
                  i{display:inline-block;width:14px;height:14px;border:1px solid black;border-radius:50%}
                  label:has(:checked) i::after{content:'';display:block;margin:2px;width:10px;height:10px;
                    border-radius:50%;background:blue}</style>"""
            source = nullcontext((host, None)) if fault == "same-origin" else website({"/editor": (200, {}, page)})
            with source as (editor, _):
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
                thread.start()
                try:
                    yield editor, api, original, state, calls, reads
                finally:
                    server.shutdown()
                    thread.join()


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["unread", "consumed", "truncated"])
def test_fetch_receipt_must_finish_without_consuming_site_response(tmp_path, monkeypatch, fault):
    """只等响应头和主动解析的页面都应取得完整回执。真正截断的响应不能判成功，也不能重发。"""
    with record_editor(fault) as (url, _, original, state, calls, _):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播管理", checks=["edit"], fields=["标题"])
            approve(store, run)
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        assert state == original and len(calls) == 2
        if fault == "truncated":
            assert case["verdict"] == "error", case["actual"]
            assert "传输中断" in case["actual"] and "HTTP 200" in case["actual"]
            assert case["recovery"] == "restored" and "恢复请求出现异常" in case["recovery_note"]
        else:
            assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
            for index, action in enumerate(case["actions"], 1):
                request, = action["requests"]
                assert request["status"] == 200 and request["identifiers"]["requestId"] == f"SCHED-{index}"
                if fault == "consumed":
                    assert action["notice"] == "页面提示成功"


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["inventory", "rest"])
def test_autosaving_inventory_without_text_or_submit(tmp_path, monkeypatch, fault):
    """仅有数字、下拉和勾选时，固定地址和含原主键的地址均须每次只发一个 PATCH。"""
    with record_editor(fault) as (url, api, original, state, calls, reads):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "仓库配置")
            card = approve(store, run)
            assert not calls and card["automatic"] and card["receiver"] == api
            step("check_test")
            cases = step("finish_tests")["test"]["cases"]
        assert all(case["verdict"] == "passed" for case in cases), [case["actual"] for case in cases]
        assert {c["field"] for c in cases if c["recovery"] == "restored"} == {"容量", "储区", "缺货提醒"}
        assert len(calls) == 6 and state == reads[-1] == original
        for index, key in enumerate(original):
            (path, updated), (_, restored) = calls[index * 2:index * 2 + 2]
            assert path == ("/warehouse/config/81" if fault == "rest" else "/warehouse/config")
            assert set(updated) == {"id", key} and updated["id"] == 81
            assert updated[key] != original[key] and {**original, key: updated[key]} in reads
            assert restored == {"id": 81, key: original[key]}


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["stock-ok", "stock-route", "stock-object", "stock-missing", "stock-method",
                                   "stock-resource", "stock-number"])
def test_bound_record_with_separate_save_action(tmp_path, monkeypatch, fault):
    """跨来源读写分开时，卡片和请求必须绑定同一资源的保存地址、编号及数量，错误的请求不抵达服务端。"""
    with record_editor(fault) as (url, api, original, state, calls, reads):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            plan = propose(store, run, step, "补货配置", fields=["补货数量"], checks=["edit"])
            assert not calls
            if fault in {"stock-resource", "stock-number"}:
                assert not plan.get("needs_test_confirmation")
            else:
                card = approve(store, run)
                assert card["receiver"] == api.rsplit("/", 1)[0] + "/update"
                assert card["explicit_target"] and not card["remember"] and not calls
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        assert state == original == reads[-1]
        if fault != "stock-ok":
            assert case["verdict"] == "blocked" and not calls, case["actual"]
            return
        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
        (path, changed), (second, reverted) = calls
        assert path == second == "/warehouse/config/update" and changed["id"] == 81
        assert changed["capacity"] != original["capacity"] and {**original, "capacity": changed["capacity"]} in reads
        assert reverted == {"id": 81, "capacity": original["capacity"]}


@pytest.mark.browser
def test_changing_scope_cannot_replace_the_record_behind_the_same_form(tmp_path, monkeypatch):
    """保持登录和页面不变，模拟浏览器在调整计划时返回另一记录，旧授权卡不能被替换。"""
    with record_editor() as (url, _, original, state, calls, _):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播")
            first = private(store, run, "card")
            call = functional_tests.call_worker

            def replace_record(handle, operation, **kwargs):
                """在真实浏览器回传的快照中只替换私有的记录指纹，模拟后端对象切换。"""
                result = call(handle, operation, **kwargs)
                if operation == "functional_snapshot":
                    result["record"]["object"] = "other-record"
                return result

            with monkeypatch.context() as patch:
                patch.setattr(functional_tests, "call_worker", replace_record)
                with pytest.raises(SiteConfigError, match="不能替换原授权对象"):
                    step("plan_function", functional={"module": "轮播", "fields": ["标题"]})
            assert private(store, run, "card")["card_id"] == first["card_id"]
            approve(store, run, "readonly")
            step("check_test")
            step("finish_tests")
        assert state == original and not calls


@pytest.mark.browser
def test_same_origin_edit_dialog_uses_declared_save_target(tmp_path, monkeypatch):
    """通过表单外的真实修改按钮反复进入弹窗。同源读取和保存路径分离时，按授权卡的保存地址提交。"""
    with record_editor("same-origin") as (url, _, original, state, calls, reads):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("click", "修改排期")
            propose(store, run, step, "排期", fields=["标题"], checks=["edit"])
            assert not calls
            assert approve(store, run)["receiver"] == url + "/content/change"
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
        assert [(path, body["id"]) for path, body in calls] == [("/content/change", 81)] * 2
        assert calls[0][1]["headline"] != original["headline"] and state == original
        assert {**original, "headline": calls[0][1]["headline"]} in reads and reads[-1] == original


@pytest.mark.browser
def test_full_record_on_separate_origin(tmp_path, monkeypatch):
    """只指定业务目标，执行器须识别三个可改项、真实接收方和不可误改的附带图片。"""
    with record_editor() as (url, api, original, state, calls, reads):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            plan = propose(store, run, step, "轮播管理", checks=["edit"])
            assert not calls and plan["needs_test_confirmation"]
            card = approve(store, run)
            assert card["source"] == url and card["receiver"] == api and card["explicit_target"]
            assert not card["remember"]
            assert not step("check_test")["test"]["pending"]
            cases = step("finish_tests")["test"]["cases"]
        assert [(x["verdict"], x["recovery"]) for x in cases] == [("passed", "restored")] * 3, [
            x["actual"] for x in cases]
        assert state == original and len(calls) == 6 and len(reads) >= 8
        for index, key in enumerate(("headline", "dueDate", "weight")):
            (path, updated), (restored, value) = calls[index * 2:index * 2 + 2]
            assert path == restored == "/content/slot" and value == original
            assert {k for k in updated if updated[k] != original[k]} == {key}
            assert updated in reads


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["address", "object", "extra", "poster", "other", "wrong-id", "cookie", "declined"])
def test_refuse_unconfirmed_record_changes(tmp_path, monkeypatch, fault):
    """接收地址、记录、其他字段变化、夹带新字段或拒绝授权时，服务端不得收到写入。"""
    with record_editor(fault) as (url, api, original, state, calls, _):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播管理", checks=["edit"], fields=["标题"])
            assert private(store, run, "card")["receiver"] == api
            approve(store, run, decision="readonly" if fault == "declined" else "once")
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        assert case["verdict"] == "blocked", case["actual"]
        if fault == "cookie":
            assert "身份" in case["actual"]
        assert not calls and state == original


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["enter-save", "change-on-blur"])
def test_date_keyboard_confirmation_is_one_operation(tmp_path, monkeypatch, fault):
    """回车已保存时不得再点按钮。失焦引起相邻值变化时，停止输入并独立确认未写入。"""
    with record_editor(fault) as (url, api, original, state, calls, _):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播管理", checks=["edit"], fields=["到期日期"])
            assert approve(store, run)["receiver"] == api
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        assert state == original
        if fault == "enter-save":
            assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
            assert len(calls) == 2 and calls[0][1]["dueDate"] != original["dueDate"]
            assert any("回车确认" in action for action in case["path"])
            assert not any("点击" in action for action in case["path"])
        else:
            assert case["verdict"] == "blocked" and "相邻字段" in case["actual"] and not calls


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["coded", "wrapped"])
def test_radio_in_record_editor(tmp_path, monkeypatch, fault):
    """服务端原选项编码与可见控件不同、响应有包装时，也须验证恢复到同一原始编码。"""
    with record_editor(fault) as (url, api, original, state, calls, reads):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播管理", checks=["edit"], fields=["排序"])
            assert approve(store, run)["receiver"] == api
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
        assert [body["weight"] for _, body in calls] == [2, original["weight"]]
        assert state == original and {**original, "weight": 2} in reads and reads[-1] == original
        if fault == "wrapped":
            assert [body["id"] for _, body in calls] == [81, 81]


@pytest.mark.browser
def test_different_server_code_despite_same_visible_choice(tmp_path, monkeypatch):
    """重读时返回了提交之外的枚举值，即使组件回显所选项，也不能误判成功或用恢复覆盖并发修改。"""
    with record_editor("changed-code") as (url, _, _, state, calls, _):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播管理", fields=["排序"], checks=["edit"])
            approve(store, run)
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        assert len(calls) == 1 and calls[0][1]["weight"] == 2 and state["weight"] == 8
        assert case["verdict"] == "undetermined" and case["recovery"] == "conflict"
        assert "编码" in case["actual"]


@pytest.mark.browser
def test_reject_hidden_radio_submission_includes_masked_evidence(tmp_path, monkeypatch):
    """隐藏单选框由可见标签代理，检测到夹带未知写入时仍要保留脱敏现场和准确的拦截原因。"""
    with record_editor("proxy-reject") as (url, _, original, state, calls, _):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播管理", fields=["排序"], checks=["edit"])
            approve(store, run)
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        assert not calls and state == original
        assert case["verdict"] == "blocked" and "实际提交" in case["actual"]
        assert case["images"] and Path(case["screenshot"]).read_bytes().startswith(b"\x89PNG")


@pytest.mark.browser
def test_proxy_false_success_shows_both_states_without_an_extra_write(tmp_path, monkeypatch):
    """自绘选项保存收到成功回执但重进未生效。原报告应能看到两幅不同的画面，且不追加恢复请求。"""
    with record_editor("proxy-ignored") as (url, api, original, state, calls, reads):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播管理", fields=["排序"], checks=["edit"])
            assert approve(store, run)["receiver"] == api
            step("check_test")
            report = step("finish_tests")["test"]
            case, = report["cases"]
            assert (case["verdict"], case["recovery"]) == ("failed", "unchanged")
            assert "仍是原值" in case["actual"] and "SCHED-IGNORED" in report["report_text"]
            assert len(calls) == 1 and calls[0][1]["weight"] == 2
            assert len(reads) >= 3 and reads[-1] == state == original
            view = {"session": "local", "turn": 12}
            assert private_evidence(store, {**view, "action": "bind_report"}, run)["status"] == "bound"
            entry, = private_evidence(store, {**view, "action": "report"}, run)["rows"]
            assert entry["images"] == ["操作后、重新进入前", "重新进入后、恢复前（原值已遮盖）"]
            images = [private_evidence(store, {**view, "action": "report_image", "number": 1, "index": i}, run)
                      for i in (0, 1)]
            assert all(image["status"] == "image" for image in images)
            assert images[0]["png"] != images[1]["png"]
        assert len(calls) == 1


@pytest.mark.browser
@pytest.mark.parametrize("depth", [1, 5, 7])
def test_proxy_picture_preserves_selection_but_not_private_labels(monkeypatch, depth):
    """标题和标记的距离由表单布局决定。遮盖选项和相邻文字，保留组件真实绘制的选中圆点。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    html = """<style>
        input{opacity:0;position:absolute}
        label{display:inline-block;width:110px}
        i{display:inline-block;width:16px;height:16px;border-radius:50%;border:1px solid}
        input:checked+i::after{content:'';display:block;width:12px;height:12px;margin:2px;background:#0466ee;border-radius:50%}
        b::before{content:attr(data-private)}
        </style>
        <main><form>
        <div><div><label>展示顺序</label></div>""" + "<div>" * depth + """
        <div role=radiogroup>
        <label><input type=radio name=rank checked><i></i><b data-private=A>选项甲</b></label>
        <label><input type=radio name=rank><i></i><b data-private=B>选项乙</b></label>
        </div>""" + "</div>" * depth + """</div>
        <label>相邻值<input value="hidden"></label></form></main>"""
    with website({"/": (200, {}, html)}) as (url, visits), ExitStack() as stack:
        worker = _Session(stack)
        worker.start(url, testing=True)
        page = worker._active()
        node = page.locator("input[type=radio]").first
        first = field_image(page, node, "展示顺序")
        assert first
        page.evaluate("""() => {
            document.querySelectorAll('b').forEach(el=>{el.textContent='隐藏值';el.dataset.private='C'});
            document.querySelector('input:not([type])').value='different';
        }""")
        assert field_image(page, node, "展示顺序") == first
        page.locator("label:has(input[type=radio])").last.click()
        second = field_image(page, node, "展示顺序")
        assert second and second != first
        assert field_image(page, node, "错误标题") is None
        page.locator("[role=radiogroup]").evaluate("el=>el.append(document.createElement('input'))")
        assert field_image(page, node, "展示顺序") is None
        assert all(method == "GET" for method, _ in visits)


@pytest.mark.browser
def test_two_matching_endpoints_never_offer_ambiguous_write(tmp_path, monkeypatch):
    """同一页面上两个接口都符合时，保留展示核对并直接说明歧义，不索要无法落实的授权。"""
    with record_editor("ambiguous") as (url, _, original, state, calls, _):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            plan = propose(store, run, step, "轮播管理", fields=["标题"])
            assert not plan.get("needs_test_confirmation")
            step("check_test")
            display, edit = step("finish_tests")["test"]["cases"]
        assert display["verdict"] == "passed" and edit["verdict"] == "blocked"
        assert "多个读取结果" in edit["actual"] and state == original and not calls


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["cache", "cache-login", "cache-account"])
def test_edit_evidence_distinguishes_login_from_cached_fields(tmp_path, monkeypatch, fault):
    """资料缓存嵌在登录记录时应完成保存恢复。更换登录信息或缓存编号须暂停，禁止冒用新身份恢复。"""
    with record_editor(fault) as (url, api, original, state, calls, _):
        with running_test(tmp_path, monkeypatch, url, path="/editor") as (store, run, step):
            step("observe")
            propose(store, run, step, "轮播管理", checks=["edit"], fields=["标题"])
            assert approve(store, run)["receiver"] == api
            step("check_test")
            case, = step("finish_tests")["test"]["cases"]
        if fault == "cache":
            assert (case["verdict"], case["recovery"]) == ("passed", "restored"), case["actual"]
            assert len(calls) == 2 and calls[0][1]["headline"] != original["headline"] and state == original
        else:
            assert len(calls) == 1 and state["headline"] != original["headline"]
            assert case["recovery"] == "pending" and "身份" in case["recovery_note"]
