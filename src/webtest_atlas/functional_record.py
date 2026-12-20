"""把当前页面由浏览器实际读到的单条业务记录与表单关联。仅供本机授权、校验和恢复。"""

import json
import re
from collections import deque
from urllib.parse import urlsplit

from playwright.sync_api import Error

from .auth_receivers import origin, private_pair
from .browser_controls import write_target
from .functional_dom import identity, restricted
from .functional_route import _matches, _pairs, record_digest


_LIMIT = 256_000
_KEY = re.compile(r"[A-Za-z_][A-Za-z_0-9-]{0,63}")
_ID = re.compile(r"(?:id|uuid|[a-zA-Z_]+(?:Id|ID|_id|Uuid|_uuid))")


def _plain_address(url):
    """保留候选读取或核对显式保存地址前，先排除带凭据、参数和敏感操作的地址。"""
    parts = urlsplit(url)
    return bool(origin(url) and not (parts.username or parts.password or parts.query or parts.fragment
                or "%" in parts.path or restricted(parts.path) or len(parts.path) > 180))


def _visible_address(worker, group, url):
    """卡片只能展示无敏感片段的地址。唯一动态段须是页面上已准许公开、随后还要和响应核对的主键。"""
    path, target = urlsplit(url).path, origin(url)
    if worker._text(target) != target or worker._text(path, semantic=True) != path:
        return False
    masked = worker._request_path(url)
    if masked == path:
        return True
    head, _, tail = path.rpartition("/")
    return bool(head and tail and masked == head + "/{value}" and re.fullmatch(r"[A-Za-z0-9_-]+", tail)
                and any(group["object_ids"].get(key) == tail for key in ("id", "uuid")))


def _save_key(worker, group, read_url):
    """异源表单分开读写时，只接受同一资源下明确声明的保存操作，返回请求中必需的原主键名。"""
    target = group["target"]
    if origin(target) != origin(read_url) or not _plain_address(target) or not _visible_address(worker, group, target):
        return ""
    parent, _, operation = urlsplit(target).path.rpartition("/")
    if not parent or operation.lower() not in {"save", "update", "edit"} or write_target(parent):
        return ""
    read = urlsplit(read_url).path
    for key in ("id", "uuid"):
        value = group["object_ids"].get(key)
        if value and read in {parent, parent + "/" + value}:
            return key
    return ""


class RecordReads:
    """按标签和真实文档跟踪近期已完成的读取，离开文档即清除，禁止旧响应补入新页面。"""

    def __init__(self, page):
        """只保留有限数量的候选请求引用，确认表单存在后才查看相关 JSON。"""
        self.page = page
        self.pending = deque(maxlen=32)
        self.finished = deque(maxlen=16)
        page.on("request", self._start)
        page.on("requestfinished", self._finish)

    def _start(self, request):
        """只接受主框架直接发出的无参数读取，排除跳转、敏感地址和子页面。"""
        try:
            frame = request.frame
        except Error:
            # 服务工作线程或尚未挂载的窗口没有可核实的主框架，不能用作记录来源。
            return
        if frame != self.page.main_frame:
            return
        if request.is_navigation_request():
            self.pending.clear()
            self.finished.clear()
            return
        if (request.method != "GET" or request.resource_type not in {"fetch", "xhr"}
                or request.redirected_from or write_target(request.url)):
            return
        if not _plain_address(request.url):
            return
        self.pending.append(request)

    def _finish(self, request):
        """与新文档或其他窗口无关的旧结果不可用于授权。"""
        if request in self.pending:
            self.pending.remove(request)
            self.finished.append(request)

    def candidates(self, worker, group):
        """每个端点只核对最近成功的单记录响应，路径必须能在本机卡完整展示。"""
        source = origin(group["url"])
        seen = set()
        for req in reversed(tuple(self.finished)):
            url = req.url
            if url in seen:
                continue
            seen.add(url)
            target = origin(url)
            if not (source == target or private_pair(source, target)) or not _visible_address(worker, group, url):
                continue
            try:
                response = req.response()
                if not response or response.status != 200 or response.url != url:
                    continue
                mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                if not (mime == "application/json" or mime.endswith("+json")):
                    continue
                if not 0 <= req.sizes()["responseBodySize"] <= _LIMIT:
                    continue
                body = response.body()
                if not body or len(body) > _LIMIT:
                    continue
                data = json.loads(body, object_pairs_hook=_pairs)
            except (Error, ValueError, RecursionError):
                # 浏览器已淘汰正文、非 JSON 或有重复键时，不可将该请求认作提交依据。
                continue
            if isinstance(data, dict) and data.get("success") is not False and data.get("ok") is not False:
                # 只认单记录及一层明确的响应包装。列表和任意深度子对象均不能证明当前对象。
                for row in (data, data.get("data"), data.get("result"), data.get("record")):
                    if not isinstance(row, dict) or len(row) > 160:
                        continue
                    yield url, row


def _selected(item, raw):
    """部分组件回显使用不同枚举值。只记录已回显的原始整数，不推算未选项目的服务端编码。"""
    choices = item.get("choices", [])
    return (item["type"] == "radio" and len(item["value"]) == 1 and len(choices) == 2
            and type(raw) is int and str(raw) not in {opt["value"] for opt in choices}
            and all(opt["value"].isdecimal() for opt in choices))


def _identifiers(row):
    """响应记录与浏览器缓存只按完整、同名、同类型的稳定编号关联。"""
    return {k: v for k, v in row.items() if _ID.fullmatch(k) and not restricted(k)
            and type(v) in {str, int} and 0 < len(str(v)) <= 128}


def _match(group, url, row, images):
    """先核对全部可见字段和主键。纯数字或选项表单须在页面上有与响应一致的明确主键。"""
    ids = _identifiers(row)
    if not ids or any(str(ids.get(k, "")) != value for k, value in group["ids"].items()):
        return None
    keys, selected, exact = set(), {}, 0
    distinguishing = False
    for item in group["controls"].values():
        if item["type"] == "button":
            continue
        key = item["binding"]
        if (not key or key not in row or key in keys or key in ids or key.lower() == "version"
                or item["ambiguous"] or not _KEY.fullmatch(key) or restricted(key)):
            return None
        keys.add(key)
        raw = row[key]
        if _matches(raw, item["value"], item):
            if item["value"] not in ("", [], None):
                exact += 1
                if item["type"] in {"text", "date", "textarea"} and len(str(raw)) >= 3:
                    distinguishing = True
        elif _selected(item, raw):
            selected[key] = raw
        else:
            return None
    direct_id = any(key in group["ids"] and key in ids for key in ("id", "uuid"))
    if not exact or not direct_id and (exact < 2 or not distinguishing):
        return None
    # 整表回传只能原样带回已有主键、以及同时来自该记录和当前可见区域的图片。
    echoes = {k: record_digest(v) for k, v in row.items() if k not in keys and k not in ids and _KEY.fullmatch(k)
              and not restricted(k) and isinstance(v, str) and v in images}
    echoes.update({k: record_digest(v) for k, v in ids.items() if k in {"id", "uuid"}})
    codes = {k: row[k] for k in keys if type(row[k]) is int}
    return {"url": url, "object": record_digest(ids), "echoes": echoes, "selected": selected, "codes": codes}


def bind_record(worker, group, *, autosave=False):
    """为明确的保存入口或自动保存表单核实唯一数据来源，不依赖站点名、页面文案或登录授权。"""
    page = worker._active()
    reads = getattr(worker, "record_reads", {}).get(page)
    external = group["target"] and origin(group["target"]) != origin(group["url"])
    if external:
        group["record_error"] = "未能核实异源提交地址与当前记录的对应关系，未尝试写入。"
    if not reads or not (group["submit"] or group["autosave"] or autosave):
        return
    images = set(page.evaluate("""() => [...document.images].filter(img=>img.getClientRects().length &&
        img.checkVisibility({checkOpacity:true}) && img.src).slice(0,100)
        .flatMap(img=>[img.src,img.currentSrc]).filter(url=>/^https?:/.test(url) && url.length<=4096)"""))
    candidates = [record for url, row in reads.candidates(worker, group)
                  if not group["target"] or origin(url) == origin(group["target"])
                  if (record := _match(group, url, row, images))]
    if len(candidates) == 1:
        record, = candidates
        if external and record["url"] != group["target"]:
            if not (key := _save_key(worker, group, record["url"])):
                return
            record["save_key"] = key
        group.pop("record_error", None)
        group["record"] = record
    elif len(candidates) > 1:
        group["record_error"] = "多个读取结果同样符合当前表单，无法确定原记录及接收方，未尝试写入。"


def cached_edit_only(page, before, after, submitted):
    """只在确实已发出业务请求后，证明完整的身份指纹差异恰好来自本轮表单缓存的同步。"""
    previous, current = before.get("record"), after.get("record")
    if (not submitted or not previous or not current or previous["object"] != current["object"]
            or before["identity"]["cookies"] != after["identity"]["cookies"]):
        return False
    edits = {}
    for label, expected in submitted.items():
        old = before["controls"].get(label)
        new = after["controls"].get(label)
        if not old or not new or new["value"] != expected or old["binding"] != new["binding"]:
            return False
        key = old["binding"]
        if (old["type"] not in {"text", "date", "radio", "select", "number", "textarea"} or restricted(key)
                or _ID.fullmatch(key) or re.search(r"auth|role|account|credential|privilege|session|login|access", key, re.I)):
            return False
        edits[key] = (previous["codes"].get(key, old["value"]), current["codes"].get(key, expected))

    def compare(entries):
        """仅改内存中的 JSON 副本。保留编号、登录字段、键顺序和其他字节，绝不写回浏览器。"""
        for entry in entries:
            raw = entry[2]
            if not raw or not raw.startswith("{") or len(raw) > _LIMIT:
                continue
            try:
                root = json.loads(raw, object_pairs_hook=_pairs)
                if json.dumps(root, ensure_ascii=False, separators=(",", ":")) != raw:
                    continue
            except (ValueError, RecursionError):
                continue
            # 只检查单条记录及其直接包装，不从列表或多个候选中任选。
            matches = [node for node in (root, *root.values()) if isinstance(node, dict)
                       and record_digest(_identifiers(node)) == current["object"]]
            if len(matches) != 1:
                continue
            node, = matches
            for key, (old, expected) in edits.items():
                if type(node.get(key)) is type(expected) and node[key] == expected:
                    node[key] = old
            entry[2] = json.dumps(root, ensure_ascii=False, separators=(",", ":"))

    proof = identity(page, after, compare_cache=compare)
    return proof.pop("compared") == before["identity"]["storage"] and proof == after["identity"]


def selection_conflict(group, submitted):
    """原选项可按已读编码恢复，但新选择必须有对应的提交值。不能用相同的界面选项掩盖后台编码差异。"""
    selected = group.get("record", {}).get("selected", {})
    for label, value in (submitted or {}).items():
        item = group["controls"].get(label)
        if item and item["binding"] in selected and item["value"] == value:
            return True
    return False
