"""文件用例只使用内存样本和当前控件明确关联的原件，不给模型提供读取磁盘的入口。"""

import base64
import binascii
import hashlib
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error

from .agent_transport import ControlDenied
from .auth_receivers import origin
from .browser_controls import write_target

_LIMIT = 1_400_000
_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "text/plain": "txt", "text/csv": "csv"}


def _original_bytes(page, src):
    """只备份已定位的原件。跨来源、重定向、签名参数或未知类型都不能变成恢复文件。"""
    if src.startswith("data:"):
        match = re.fullmatch(r"data:(image/(?:png|jpeg|webp)|text/(?:plain|csv));base64,([A-Za-z0-9+/=]+)", src)
        if not match:
            return None
        data = base64.b64decode(match[2], validate=True)
        mime = match[1]
    else:
        if (not src or origin(src) != origin(page.url) or write_target(src)
                or urlsplit(src).query or urlsplit(src).username):
            return None
        response = page.context.request.get(src, max_redirects=0, max_retries=0, timeout=3000)
        try:
            if response.status != 200:
                return None
            mime = response.headers.get("content-type", "").partition(";")[0].lower()
            if mime not in _TYPES or not 0 < int(response.headers.get("content-length", "0")) <= _LIMIT:
                return None
            data = response.body()
        finally:
            response.dispose()
    if not data or len(data) > _LIMIT:
        return None
    return mime, data


def _accepts(item, mime):
    """按页面标明的 MIME、通配符或扩展名筛选可恢复的样本。"""
    extensions = {".jpg", ".jpeg"} if mime == "image/jpeg" else {"." + _TYPES[mime]}
    accept = {s.strip().lower() for s in item["accept"].split(",") if s.strip()}
    return not accept or bool(accept & {mime, mime.split("/")[0] + "/*", "*/*", *extensions})


def capture_original(page, group):
    """要求唯一原件。比较内容而非文件名，下载型附件还需确切文件名以便还原。"""
    files = [c for c in group["controls"].values() if c["type"] == "file"]
    if len(files) != 1:
        return
    item = files[0]
    src = item["value"]
    item["preview_source"] = hashlib.sha256(src.encode()).hexdigest()
    item["value"] = ""
    if item["ambiguous"]:
        return
    try:
        image = _original_bytes(page, src)
    except (Error, ValueError, binascii.Error):
        return
    if not image:
        return
    mime, data = image
    item["value"] = hashlib.sha256(data).hexdigest()
    if (not _accepts(item, mime) or len(data) > _limit(item, "maxBytes", _LIMIT)
            or item["width"] > _limit(item, "maxWidth", item["width"])
            or item["height"] > _limit(item, "maxHeight", item["height"])):
        # 原件可能早于当前限制。保留其摘要用于验证，不冒险替换已经无法按现行限制传回的文件。
        return
    if item.get("download"):
        name = item["download"]
        if (not mime.startswith("text/") or not re.fullmatch(r"[\w.-]{1,90}\." + _TYPES[mime], name, re.I)
                or b"\0" in data):
            return
    elif not item["width"] or not item["height"] or not mime.startswith("image/"):
        # 非法文件被错误接受时仍可核对合成字节，但不能拿不可解码的图片作为可恢复原件。
        return
    item["mime"] = mime
    group["attachment"] = {"label": item["label"], "name": item.get("download") or "atlas-original." + _TYPES[mime],
                           "mimeType": mime, "data": base64.b64encode(data).decode("ascii")}


def original_file(group):
    """仅在原字段恢复时解码首轮保存的不可变材料。"""
    source = group["attachment"]
    return {"name": source["name"], "mimeType": source["mimeType"],
            "buffer": base64.b64decode(source["data"], validate=True)}


def _limit(item, key, fallback):
    """把页面声明当作上界，拒绝超出本地安全大小的用例。"""
    value = item.get(key, "")
    if not value.isdecimal() or len(value) > 9:
        return fallback
    return int(value)


def file_sample(page, item, check, marker):
    """生成合成文本或图案。反例只超一项限制，不引用用户资料或任何本地路径。"""
    if check == "file_type":
        for kind in ("text/plain", "text/csv"):
            if not _accepts(item, kind):
                return {"name": f"atlas-{marker}." + _TYPES[kind], "mimeType": kind,
                        "buffer": f"Atlas file check {marker}".encode()}
        raise ControlDenied("页面允许合成文本类型，未找到已明确排除的安全文件。")
    mime = item.get("mime") or next((kind for kind in _TYPES if _accepts(item, kind)), None)
    if not mime:
        raise ControlDenied("没有符合页面声明且可恢复的安全文件格式。")
    limit = _limit(item, "maxBytes", _LIMIT)
    if mime.startswith("text/"):
        data = f"content\nAtlas-{marker}\n".encode()
        if len(data) > limit or check == "file_size" and limit >= _LIMIT:
            raise ControlDenied("无法在安全大小内构造符合要求的单项边界文件。")
        if check == "file_size":
            data = data.ljust(limit + 1, b"A")
        return {"name": f"atlas-{marker}." + _TYPES[mime], "mimeType": mime, "buffer": data}
    width_limit = _limit(item, "maxWidth", 0)
    height_limit = _limit(item, "maxHeight", 0)
    width = min(96, width_limit or 96)
    height = min(96, height_limit or 96)
    if check == "dimensions":
        if width_limit:
            width = width_limit + 1
        elif height_limit:
            height = height_limit + 1
        if max(width, height) > 4096 or not (width_limit or height_limit):
            raise ControlDenied("声明的尺寸边界超出合成样本范围。")
    data_url = page.evaluate("""([width,height,mime,color]) => {
        const canvas=document.createElement('canvas');
        canvas.width=width; canvas.height=height;
        const pen=canvas.getContext('2d');
        pen.fillStyle='#'+color;pen.fillRect(0,0,width,height);
        pen.fillStyle='#fff';pen.fillRect(width/4,height/4,width/2,height/2);
        return canvas.toDataURL(mime);
    }""", [width, height, mime, marker[:6]])
    if not data_url.startswith(f"data:{mime};base64,"):
        raise ControlDenied("浏览器未生成约定格式的图片。")
    data = base64.b64decode(data_url.split(",", 1)[1], validate=True)
    if check == "file_size":
        if not len(data) <= limit < _LIMIT:
            raise ControlDenied("无法在本机安全范围内只超出文件上限一个字节。")
        data = data.ljust(limit + 1, b"\0")
    elif len(data) > limit:
        raise ControlDenied("合法图片样本已超过页面声明大小，未尝试写入。")
    return {"name": f"atlas-{marker}." + _TYPES[mime], "mimeType": mime, "buffer": data}
