"""业务写请求的最后一道检查。页面必须真的发送与本轮对象和控件一致的内容。"""

import json
import re
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from urllib.parse import parse_qsl, unquote, urlsplit

from playwright.sync_api import Error

from .agent_transport import ControlDenied
from .auth_receivers import origin, private_pair
from .browser_controls import write_target
from .functional_dom import identity, restricted


_THREAD_PARAMETER = re.compile(r"(?:conversation|session|thread|chat|dialog|dialogue)[_-]?id", re.I)


def _pairs(pairs):
    """拒绝重复键，避免服务端按另一种取值顺序解释请求。"""
    result = {}
    for name, value in pairs:
        if not name or name in result:
            raise ValueError("请求字段重复或缺名")
        result[name] = value
    return result


def _payload(request):
    """只解析浏览器原生表单及简单 JSON，不将正文、路径参数或文件内容记入报告。"""
    body = request.post_data_buffer
    if not body or len(body) > 2_100_000:
        return None
    content_type = request.headers.get("content-type", "")
    mime = content_type.partition(";")[0].strip().lower()
    if mime == "application/json" or mime.endswith("+json"):
        data = json.loads(body, object_pairs_hook=_pairs)
        if isinstance(data, dict) and len(data) == 1 and isinstance(data.get("data"), dict):
            data = data["data"]
        return data if isinstance(data, dict) else None
    if mime == "application/x-www-form-urlencoded":
        return _pairs(parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=128))
    if mime == "multipart/form-data" and "\n" not in content_type and "\r" not in content_type:
        msg = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + body)
        parts = []
        for part in msg.iter_parts():
            key = part.get_param("name", header="content-disposition")
            if not key or part.is_multipart() or len(parts) > 128:
                return None
            value = part.get_payload(decode=True)
            if value is None:
                return None
            filename = part.get_filename()
            if filename is not None:
                value = (filename, part.get_content_type(), value)
            else:
                value = value.decode("utf-8")
            parts.append((key, value))
        return _pairs(parts)
    return None


def _matches(raw, value, item):
    """单选允许页面用 JSON 整数发送规范数字，不能把布尔、前导零编号或多选组转换为同一个值。"""
    if item["type"] == "file":
        if not isinstance(value, dict):
            return raw == ("", "application/octet-stream", b"")
        return raw == (value["name"], value["mimeType"], value["buffer"])
    if isinstance(value, bool):
        return raw is value or (isinstance(raw, (int, str)) and str(raw).lower() in
                                ({"1", "true", "on", item.get("checkValue", "on")} if value else {"0", "false", "off"}))
    if isinstance(value, list):
        if len(value) == 1 and type(raw) is int and item["type"] in {"radio", "select"} and not item.get("multiple"):
            return str(raw) == value[0]
        return value == raw or len(value) == 1 and raw == value[0]
    return isinstance(raw, (str, int, float)) and str(raw) == value


def record_digest(value):
    """只为主键与附带图片作保留类型的相等性比较，不把原始标识传入报告。"""
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _matches_form(group, item, desired, data, chat, companion=None, restoring=None):
    """必须匹配本条用例授权的全部目标。相邻字段、隐藏主键与版本只可按实际表单原样随附。"""
    if not data or len(data) > 120 or group.get("version") and "version" not in data:
        return False
    controls = {}
    for c in group["controls"].values():
        if c["type"] == "button":
            continue
        name = c.get("binding") or c["name"] or c.get("id")
        if name:
            if name in controls:
                return False
            controls[name] = c
    name = item.get("binding") or item["name"] or item.get("id")
    targets = {name: desired}
    if companion:
        other, value = companion
        targets[group["controls"][other]["binding"]] = value
    if (companion and len(targets) != 2 or not all(k and k in data and k in controls
            and k not in group["ids"] and k not in group.get("hidden", {}) and k.lower() != "version" for k in targets)):
        return False
    record = group.get("record", {})
    # 与读取地址分开的异源操作必须按原类型回传主键，不能只凭相同字段名或路径推断目标记录。
    if key := record.get("save_key"):
        if key not in data or record_digest(data[key]) != record["echoes"].get(key):
            return False
    for key, raw in data.items():
        if key in group["ids"]:
            if str(raw) != group["ids"][key] or key in controls:
                return False
        elif key.lower() == "version" and group["version"]:
            if str(raw) != group["version"]:
                return False
        elif key in group.get("hidden", {}) and not restricted(key):
            if raw != group["hidden"][key]:
                return False
        elif chat and _THREAD_PARAMETER.fullmatch(key):
            if not isinstance(raw, (int, str, type(None))) or len(str(raw)) > 120:
                return False
        elif key in controls:
            c = controls[key]
            # 组件的原选项可能用不同整数回传。仅允许本次读取的原始编码随表单带回或原样恢复。
            original = (restoring or {}) if key in targets else record.get("selected", {})
            if key in original:
                if c["type"] != "radio" or type(raw) is not int or raw != original[key]:
                    return False
            elif not _matches(raw, targets.get(key, c["value"]), c):
                return False
        elif key in record.get("echoes", {}):
            if type(raw) not in {str, int} or record_digest(raw) != record["echoes"][key]:
                return False
        else:
            return False
    return True


def confirmed_target(group):
    """优先使用已核实的显式提交地址。未声明时，异源仅能提交到已读取原记录的完整地址。"""
    read_url = group.get("record", {}).get("url")
    if not group["target"] and read_url and origin(read_url) != origin(group["url"]):
        return read_url
    return group["target"]


def _address(group, url):
    """同源沿用原表单及脚本校验，异源要求唯一记录的完整地址与一次性授权相符。"""
    source, target = origin(group["url"]), origin(url)
    if group.get("record_error"):
        return False
    pinned = group.get("record", {}).get("url")
    if pinned and origin(pinned) != source:
        if (origin(pinned) != target or not private_pair(source, target) or url != confirmed_target(group)
                or url == pinned and write_target(url) or url != pinned and not group["record"].get("save_key")):
            return False
    elif source != target:
        return False
    parts = urlsplit(url)
    path = unquote(parts.path)
    if (parts.username or parts.password or restricted(unquote(url)) or "\\" in path or "%" in path
            or re.search(r"(?:^|/)(?:auth|login|accounts?/create|register|create|destroy|new|invite|order|sendcode)(?:/|$)",
                         path, re.I)):
        return False
    if group["target"]:
        return url.split("#")[0] == group["target"].split("#")[0]
    if parts.query:
        return False
    allowed = {*group["ids"].values(), *unquote(urlsplit(group["url"]).path).split("/")}
    return not any(re.search(r"\d", part) and not re.fullmatch(r"v\d{1,2}", part) and part not in allowed
                   for part in path.split("/"))


class ActionGate:
    """一次真实操作最多放行一个相符的请求。输入、失焦、上传和提交共享同一配额。"""

    def __init__(self, group, item, desired, log, *, chat=False, lease=None, companion=None, restoring=None):
        """绑定原页面、目标和输入。恢复只取本轮修改前已核实的选项编码。"""
        self.group, self.item, self.desired, self.log = group, item, desired, log
        self.chat = chat
        self.lease = lease
        self.companion = companion
        self.restoring = restoring
        self.stopped = False
        self.denied = False
        self.reason = ""
        self.checking = False
        self.identity_changed = False
        self.closed = False

    def permits(self, request):
        """按次数、页面、地址、数据和身份依次检查，区分实际拦截阶段，禁止重放。"""
        if self.denied:
            return False
        if self.closed or self.checking or self.log.requests or request.redirected_from:
            self.reason = "出现额外、延迟或重定向提交，已拦截。"
            return False
        if (request.method not in {"POST", "PUT", "PATCH"} or request.resource_type not in {"xhr", "fetch", "document"}
                or self.group.get("record", {}).get("save_key") and request.method != self.group["method"].upper()
                or request.is_navigation_request() and origin(request.url) != origin(self.group["url"])
                or request.frame != self.log.page.main_frame or request.frame.url != self.group["url"]
                or not _address(self.group, request.url)):
            self.reason = "请求方式、来源或接收地址不在本次授权范围内，已拦截。"
            return False
        if not self.item["binding"]:
            self.reason = "切换触发了提交，但控件没有可核对的字段名，已拦截。"
            return False
        data = _payload(request)
        if not _matches_form(self.group, self.item, self.desired, data, self.chat, self.companion, self.restoring):
            self.reason = "实际提交的字段、值、对象编号或版本与原表单不符，已拦截。"
            return False
        # 选择文件、开关或失焦可能在输入事件中立刻发起请求。检查期间不接受另一笔嵌套提交。
        self.checking = True
        try:
            # 原生表单发送前已核对页面存储。导航冻结时只复检随请求传递的 Cookie 上下文。
            live = identity(self.log.page, self.group, navigating=request.is_navigation_request())
            self.identity_changed = any(self.group["identity"].get(k) != value for k, value in live.items())
            if self.identity_changed or self.denied or not self.active():
                return False
            if self.chat:
                # 仅在这笔消息实际获准时交给工作进程做脱敏，绝不保留消息正文。
                self.log.thread_parameters = {k: v for k, v in data.items()
                                              if _THREAD_PARAMETER.fullmatch(k) and k != self.item["binding"]}
            return True
        except ControlDenied:
            self.identity_changed = True
            return False
        finally:
            self.checking = False

    def active(self):
        """已开始的恢复不需要新写入许可。其他操作必须由当前宿主继续持有原用例。"""
        if self.lease is not None:
            from .functional_access import can_continue
            self.stopped = self.stopped or not can_continue(self.lease)
        return not self.stopped

    def intercept(self, route):
        """核实写请求及其衍生读取。允许原页面重新读取同一记录，其他来源不接收动作数据。"""
        request = route.request
        if request.method in {"GET", "HEAD", "OPTIONS"} and not write_target(request.url):
            if (request.url == self.group.get("record", {}).get("url")
                    and request.resource_type in {"xhr", "fetch"} and request.frame == self.log.page.main_frame
                    and not request.redirected_from):
                return False
            # 原生 GET 提交会把资料落入 URL。只允许已核实的无参数同源回跳，不向新来源发送动作数据。
            if request.resource_type in {"document", "fetch", "xhr"} and request.method != "OPTIONS" and (
                    origin(request.url) != origin(self.group["url"]) or
                    request.is_navigation_request() and (not request.redirected_from or urlsplit(request.url).query)):
                self.denied = True
                route.abort()
                return True
            return False
        try:
            allowed = self.permits(request)
        except (Error, ValueError, RecursionError, TypeError, UnicodeError):
            allowed = False
        if allowed:
            self.log.requests.append(request)
            route.continue_()
        else:
            self.denied = True
            route.abort()
        return True
