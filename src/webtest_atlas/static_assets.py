"""仅在本次浏览器上下文中复用站点明确声明可公开缓存的不可变脚本与样式。"""

import re
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import Error

from .auth_receivers import origin


_TYPES = {"script": ("application/javascript", "text/javascript"), "stylesheet": ("text/css",)}
_HASH = re.compile(r"[a-f0-9]{8,}", re.I)
_FILE_LIMIT = 6 * 1024 * 1024
_TOTAL_LIMIT = 32 * 1024 * 1024


def _key(request):
    """严格匹配主框架实际请求的同源、无参数、带版本的静态文件。绝不拦截文档、XHR 或 fetch。"""
    if request.method != "GET" or request.resource_type not in _TYPES or request.redirected_from:
        return None
    url = urlsplit(request.url)
    suffix = ".js" if request.resource_type == "script" else ".css"
    if (url.query or url.fragment or url.username or url.password or not url.path.endswith(suffix)
            or not _HASH.search(url.path) or "%" in url.path
            or url.scheme != "https" and url.hostname not in {"localhost", "127.0.0.1", "::1"}):
        return None
    headers = request.headers
    if ({"authorization", "range", "if-match", "if-none-match", "if-modified-since", "if-unmodified-since"} & headers.keys()
            or "no-store" in headers.get("cache-control", "").lower()):
        return None
    try:
        frame = request.frame
        if frame.parent_frame is not None or origin(frame.url) != origin(request.url):
            return None
    except Error:
        # 预加载可能早于主框架创建，无法证明归属时沿用原请求。
        return None
    return request.url


class StaticAssets:
    """不落盘、不跨任务的有限缓存。只记录完整响应，候选文件丢失或超限时保留浏览器原路径。"""

    def __init__(self, context):
        """跟踪已通过请求守卫且确实开始下载的文件，失败或取消的请求不留正文。"""
        self.files = {}
        self.pending = {}
        self.size = 0
        context.on("requestfinished", self._finish)
        context.on("requestfailed", lambda request: self.pending.pop(request, None))

    def serve(self, route):
        """只在原守卫允许的 GET 上复用同一完整网址。过期后由浏览器重新读取。"""
        key = _key(route.request)
        if not key:
            return False
        if asset := self.files.get(key):
            expires, headers, body = asset
            if monotonic() < expires:
                route.fulfill(status=200, headers=headers, body=body)
                return True
            self.size -= len(body)
            del self.files[key]
        if len(self.pending) < 128 and len(self.files) < 256 and self.size < _TOTAL_LIMIT:
            self.pending[route.request] = key
        return False

    def _finish(self, request):
        """仅接收明确 public、immutable 和正有效期的响应，排除身份设置、内容协商及不完整文件。"""
        key = self.pending.pop(request, None)
        if not key or key in self.files:
            return
        try:
            response = request.response()
            if not response or response.url != key or response.status != 200:
                return
            headers = response.headers
            directives = {part.strip().lower() for part in headers.get("cache-control", "").split(",")}
            age = headers.get("age", "0")
            ages = [d[8:] for d in directives if d.startswith("max-age=")]
            if (not {"immutable", "public"} <= directives or len(ages) != 1 or not ages[0].isdigit()
                    or not age.isdigit() or any(d.startswith(("private", "no-cache", "no-store")) for d in directives)
                    or headers.get("vary", "").strip().lower() not in {"", "accept-encoding"}
                    or headers.get("content-type", "").split(";")[0].strip().lower() not in _TYPES[request.resource_type]
                    or response.header_value("set-cookie") is not None or "content-range" in headers):
                return
            ttl = min(3600, int(ages[0]) - int(age))
            if ttl <= 0 or not 0 < request.sizes()["responseBodySize"] <= _FILE_LIMIT:
                return
            body = response.body()
        except (Error, ValueError):
            # 文档切换时驱动可能已回收正文。缺失的缓存不影响页面原请求的成功与否。
            return
        if not body or len(body) > _FILE_LIMIT or self.size + len(body) > _TOTAL_LIMIT or key in self.files:
            return
        # 驱动返回解压后的原始内容。重新计算长度，忽略传输头和任何站点副作用头。
        safe = {k: v for k, v in headers.items() if k in {
            "content-type", "content-security-policy", "cross-origin-resource-policy",
            "x-content-type-options", "referrer-policy", "access-control-allow-origin"}}
        self.files[key] = (monotonic() + ttl, safe, body)
        self.size += len(body)
