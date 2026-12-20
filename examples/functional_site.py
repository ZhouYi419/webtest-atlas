"""隔离的功能验收站。只保留进程内合成数据，以真实浏览器操作和独立服务端记录交叉核对。"""

import base64
import json
import os
import re
import threading
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


# 透明 1×1 PNG，只用于验证能否准确还原原始字节。
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
ORIGINAL = {"alias": "合成小松鼠", "category": "B", "day": "2024-02-29", "badge": PNG,
            "title": "荔枝茶", "price": "8", "notify": False, "zone": "south", "shelf": "散文",
            "attachment": base64.b64encode(b"original reference").decode(), "filename": "notes.txt"}
TITLES = {"profile": "个人中心", "product": "商品编辑", "settings": "通知设置", "chat": "智能对话",
          "reading": "书架偏好", "panel": "偏好设置", "library": "资料附件", "badge": "立即上传",
          "linked": "商品目录", "native": "原生编辑"}
STYLE = """<style>body{margin:40px auto;width:min(92vw,640px);font:16px system-ui;color:#233349}
label,fieldset,output{display:block;margin:14px 0}input,textarea,select,button{font:inherit;padding:8px;margin:5px}
input,button,select,fieldset,textarea{border:1px solid #9aa3b9;border-radius:6px}
button{background:#f0f4fc}img{display:block;max-width:110px}output{color:#91422f}</style>"""


class FunctionSite(ThreadingHTTPServer):
    """支持在同一页面切换故障，记录每个真实收到的请求，防止只按前端文案误判。"""

    def __init__(self, address, fault=""):
        """每个测试服务独立保存对象、版本、调用及对话状态。"""
        self.state = ORIGINAL.copy()
        self.version = 1
        self.fault = fault
        self.calls = []
        self.reads = []
        self.history = []
        self.reference = ""
        self.thread = "chat-synthetic-72"
        self.entered = threading.Event()
        self.release = threading.Event()
        super().__init__(address, Handler)

    def form(self, name):
        """用不同的命名、表单绑定、提交时机和 DOM 布局提供相同业务能力。"""
        state = self.state
        if name == "native":
            return f"""<form method="post" action="/update-title" data-item-id="B-51">
                <label>书名<input name="title" value="{escape(state['title'])}"></label><button>保存</button></form>"""
        if name == "profile":
            return f"""<form method=post action="/save" data-user-id="MEM-42">
              <label>昵称<input name=alias minlength=2 maxlength=18 required value="{escape(state['alias'])}"></label>
              <fieldset><legend>类别</legend>
              <label><input type=radio name=category value=A {'checked' if state['category']=='A' else ''}>甲</label>
              <label><input type=radio name=category value=B {'checked' if state['category']=='B' else ''}>乙</label></fieldset>
              <label>生日<input type=date name=day value="{escape(state['day'])}"></label>
              <fieldset><legend>头像</legend><img alt="当前图片" src="data:image/png;base64,{state['badge']}">
              <input type=file name=badge aria-label="头像" accept="image/png" data-max-size=16384
              data-max-width=128 data-max-height=128></fieldset>
              <button type=reset>取消</button><button type=submit>提 交</button><output></output></form>"""
        if name == "library":
            return f"""<form data-task-id="TX-81" action="/document">
              <fieldset><legend>资料</legend><a download="{escape(state['filename'])}" href="/manual.txt">原件</a>
              <input type=file name=attachment aria-label="资料" accept=".txt" data-max-size=4096 data-strict-type>
              </fieldset><button type=reset>取消</button><button>保存</button><output></output></form>"""
        if name == "badge":
            return f"""<div role=form data-autosave data-member-id="P-68">
              <img alt="标识" src="data:image/png;base64,{state['badge']}">
              <label for="badge">修改标识</label>
              <input hidden type=file id=badge name=badge accept="image/png" data-max-size=16384>
              <output></output></div>"""
        if name == "linked":
            title = ORIGINAL["title"] if self.fault == "stale" else state["title"]
            return f"""<article data-product-id="P-81"><h2 data-field="title">{escape(title)}</h2></article>
              <article data-product-id="P-77"><h2 data-field="title">别的商品</h2></article>
              <form data-product-id="P-81"><label>商品名称<input data-field="title" value="{escape(state['title'])}"></label>
              <button type=button>删除</button><button>保存</button><output></output></form>"""
        if name == "product":
            return f"""<form id="editItem" data-version="{self.version}" data-product-id="SKU-27">
              <label for=p>单价</label><input id=p type=number name=price min=1 max=20 value="{escape(state['price'])}">
              <label for=t>品名</label><input id=t name=title required maxlength=16 value="{escape(state['title'])}">
              <button type=reset>放弃修改</button><button>保存更改</button><span role=status></span></form>"""
        if name == "settings":
            return f"""<div role=form data-autosave data-rule-id="R-46">
              <label>通知开关<input name=notify type=checkbox {'checked' if state['notify'] else ''}></label>
              <label>区域<select name=zone><option value=south>南</option>
              <option value=north {'selected' if state['zone']=='north' else ''}>北</option></select></label>
              <output></output></div>"""
        if name == "chat":
            return """<div role=log aria-label="本次对话"></div><form action="/reply">
              <textarea name="question" aria-label="消息"></textarea><button>发送</button></form>"""
        form = f"""<form aria-label="阅读器" data-record-id="LIB-11" action="/preferences">
            <div><span>书架名称</span><input name=shelf value="{escape(state['shelf'])}" required maxlength=12></div>
            <button type=reset>取消</button><button>应用</button><output></output></form>"""
        if name == "panel":
            return '<button onclick="document.querySelector(\'dialog\').showModal()">打开偏好</button><dialog>' + form + '</dialog>'
        return form

    def html(self, name):
        """客户端显示真实响应；故障只改变本实例，页面没有专为执行器提供的测试入口。"""
        script = SCRIPT.replace("$FAULT", json.dumps(self.fault)) if name != "native" else ""
        if self.fault == "late-form" and len(self.reads) > 1:
            script += "form.hidden=true;setTimeout(()=>{form.hidden=false;},350);"
        return (f'<!doctype html><html lang="zh"><meta charset=utf-8><title>{TITLES[name]}</title>{STYLE}'
                f'<main><h1>{TITLES[name]}</h1>{self.form(name)}</main><script>{script}</script></html>')


SCRIPT = r"""
const form=document.querySelector('form,[role=form]'), notice=document.querySelector('output,[role=status]');
const fault=$FAULT;
if(fault==='change-account')form.addEventListener('input',()=>{document.cookie='account=second;path=/';});
if(fault==='private-thread')document.cookie='auth=private-session-value;path=/';
async function send(event) {
  event.preventDefault();
  if(fault==='swap-before-request')localStorage.setItem('account','another');
  if(fault==='delayed'){
    const area=form.querySelector('select');
    if(event.target.name==='notify')area.disabled=event.target.checked;
    form.setAttribute('aria-busy','true');
    await new Promise(resolve=>setTimeout(resolve,320));
    form.removeAttribute('aria-busy');
  }
  if(form.action?.endsWith('/reply')){
    const q=form.querySelector('textarea'), box=document.querySelector('[role=log]');
    const ask=document.createElement('p');ask.innerText=q.value;box.append(ask);
    const payload={question:q.value};
    if(fault==='sent-thread')payload.sessionId='chat-request-91';
    if(fault==='private-thread')payload.sessionId='private-session-value';
    const answer=await fetch(form.action,{method:'POST',body:JSON.stringify(payload),
      headers:{'Content-Type':'application/json'}});
    q.value='';
    const result=document.createElement('article');result.dataset.role='assistant';
    const log=await answer.text();
    result.innerText=JSON.parse(log.split('\n')[0].slice(5)).text;box.append(result);return;
  }
  const auto=form.hasAttribute('data-autosave'), file=form.querySelector('[type=file]')?.files[0];
  let data,headers={};
  if(file){
    data=new FormData();data.append(form.querySelector('[type=file]').name,file);
  } else {
    const fields=auto?{[event.target.name]:event.target.type==='checkbox'?event.target.checked:event.target.value}:
      Object.fromEntries([...new FormData(form)].filter(([k,v])=>typeof v==='string'));
    if(form.dataset.version)fields.version=form.dataset.version;
    if(form.querySelector('[data-field=title]'))fields.title=form.querySelector('[data-field=title]').value;
    if(fault==='omit-version')delete fields.version;
    if(fault==='wrong-id')fields.productId='OTHER-2';
    data=JSON.stringify(fields);headers['Content-Type']='application/json';
  }
  try{
    const response=await fetch(fault==='wrong-path'?'/delete':fault==='cross'?'http://127.0.0.1:1/api':
      form.getAttribute('action')||'/api/changes',{method:auto?'PATCH':'POST',headers,body:data});
    const info=await response.json();notice.innerText=info.success?'保存成功':'保存失败';
    if(fault==='double')await fetch('/api/changes',{method:'POST',headers,body:data});
  }catch(err){notice.innerText='请求失败';}
}
form.addEventListener(form.hasAttribute('data-autosave')?'change':'submit',send);
if(fault==='cancel')form.addEventListener('reset',send);
form.querySelector('[type=file]')?.addEventListener('change',e=>{
  const el=e.target;
  if(!el.files[0]||!form.querySelector('img'))return;
  form.querySelector('img').src=URL.createObjectURL(el.files[0]);
  if(fault==='crop'){
    const dialog=document.createElement('dialog');
    dialog.innerHTML='<canvas width=100 height=100></canvas><button type=button>确认裁剪</button>';
    dialog.querySelector('button').onclick=()=>{dialog.close();dialog.remove();form.dataset.cropped='yes';};
    document.body.append(dialog);dialog.showModal();
  }
});
if(fault==='crop')form.addEventListener('submit',event=>{
  if(form.dataset.cropped!=='yes'){event.preventDefault();event.stopImmediatePropagation();}
},true);
"""


class Handler(BaseHTTPRequestHandler):
    """只处理本测试页面的 GET 及两种写请求，不接受磁盘路径和真实凭据。"""

    server: FunctionSite

    def log_message(self, format, *args):
        """关闭默认访问日志，测试自行核对读写次数。"""

    def response(self, status, body, mime):
        """同一响应携带可核实的关联号，避免用浏览器运行号冒充业务标识。"""
        raw = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Request-ID", f"REQ-{len(self.server.calls)}")
        if self.path == "/reply" and self.server.fault == "thread-header":
            self.send_header("X-Conversation-Id", self.server.thread)
            self.send_header("X-Session-Id", "private-session-value")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        """每次独立读取都根据服务端状态重新生成表单。"""
        name = urlsplit(self.path).path.lstrip("/") or "profile"
        if name == "manual.txt":
            return self.response(200, base64.b64decode(self.server.state["attachment"]).decode(), "text/plain")
        if name not in TITLES:
            return self.response(204, "", "text/plain")
        self.server.reads.append(name)
        if self.server.fault == "hold-read" and len(self.server.reads) == 2:
            self.server.entered.set()
            self.server.release.wait(8)
        self.response(500 if self.server.fault == "document" else 200, self.server.html(name), "text/html")

    def reply(self, data):
        """返回合成流，带同会话、消息、模型和错误归因用的干扰字段。"""
        site = self.server
        site.history.append(data["question"])
        if site.fault == "hold-chat" and len(site.history) == 1:
            site.entered.set()
            site.release.wait(8)
        marker = re.search(r"AT-[a-f0-9]{8}", data["question"])
        if marker:
            site.reference = marker[0]
        text = "已记住" if marker else "找不到" if site.fault == "forget" else site.reference
        field = "thread_id" if site.fault == "alias" else "sessionId"
        payload = {field: "chat-other" if not marker and site.fault == "switch" else site.thread,
                   "messageId": f"MSG-{len(site.history)}", "model": "fixture-1", "text": text,
                   "authorization": {"sessionId": "not-public"}, "token": "never-copy-this"}
        if site.fault in {"missing", "sent-thread", "thread-header", "private-thread"}:
            del payload[field]
        self.response(200, "data:" + json.dumps(payload) + "\n\ndata: [DONE]\n\n", "text/event-stream")

    def do_POST(self):
        """直接记录实际抵达的请求，模拟并发修改、假成功、连带错误、丢失响应和附件拒绝。"""
        site = self.server
        size = int(self.headers.get("Content-Length", "0"))
        if size <= 0 or size > 2_100_000:
            return self.response(400, "{}", "application/json")
        raw = self.rfile.read(size)
        if self.path == "/update-title":
            title = parse_qs(raw.decode())["title"][0]
            site.calls.append((self.command, self.path, {"title": title}))
            site.state["title"] = title
            self.send_response(303)
            self.send_header("Location", "/native")
            self.end_headers()
            return
        invalid_file = False
        if self.headers.get_content_type() == "multipart/form-data":
            msg = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + raw)
            part = next(msg.iter_parts())
            content = part.get_payload(decode=True)
            invalid_file = (part.get_content_type() != "image/png" or len(content) > 16384
                            or int.from_bytes(content[16:20], "big") > 128 or int.from_bytes(content[20:24], "big") > 128)
            data = {"badge": base64.b64encode(content).decode()}
            if self.path == "/document":
                invalid_file = part.get_content_type() != "text/plain" or len(content) > 4096
                data = {"attachment": base64.b64encode(content).decode(), "filename": part.get_filename()}
        else:
            data = json.loads(raw)
        site.calls.append((self.command, self.path, data))
        site.entered.set()
        if self.path == "/reply":
            return self.reply(data)
        if site.fault == "hold":
            site.release.wait(6)
        if site.fault == "redirect":
            self.send_response(307)
            self.send_header("Location", "/second")
            self.end_headers()
            return
        status = 200
        if site.fault == "throttle":
            status = 429
        elif site.fault == "error" or (site.fault == "restore" and len(site.calls) > 1):
            status = 503
        elif invalid_file and site.fault != "upload":
            status = 422
        elif str(data.get("version", site.version)) != str(site.version):
            status = 409
        elif site.fault != "fake":
            if site.fault == "partial" and len(site.calls) == 1:
                data = {k: v for k, v in data.items() if k != "price"}
            site.state.update({k: v for k, v in data.items() if k in ORIGINAL})
            site.version += 1
            if site.fault == "sibling":
                site.state["title"] = "连带变动"
            if site.fault == "conflict":
                site.state["price"] = "13"
                site.version += 1
        if site.fault == "lost" and len(site.calls) == 1:
            self.close_connection = True
            return
        payload = {"success": status == 200, "code": status, "data": {"recordId": "OBJ-25"},
                   "apiKey": "must-not-copy", "sessionId": "not-conversation"}
        self.response(status, json.dumps(payload), "application/json")

    do_PATCH = do_POST


@contextmanager
def functional_site(fault=""):
    """在独立回环端口运行，关闭时释放正在等待的测试请求。"""
    with FunctionSite(("127.0.0.1", 0), fault) as site:
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            yield site
        finally:
            site.release.set()
            site.shutdown()
            thread.join(4)


if __name__ == "__main__":
    with FunctionSite(("0.0.0.0" if os.getenv("ATLAS_COMPOSE") == "1" else "127.0.0.1", 8080),
                      os.getenv("ATLAS_FAULT", "")) as app:
        app.serve_forever()
