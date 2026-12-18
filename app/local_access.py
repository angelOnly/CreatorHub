"""工作台的回环访问和浏览器同源限制。"""
from __future__ import annotations

from ipaddress import ip_address
import os
from urllib.parse import urlsplit

from starlette.requests import HTTPConnection as Request
from fastapi.responses import JSONResponse


def loopback(host: str) -> bool:
    host = str(host or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        address = ip_address(host)
        return address.is_loopback or bool(
            getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def local_request(request: Request) -> bool:
    # Both the peer and Host matter: a DNS-rebinding Host or a local reverse
    # proxy does not turn an arbitrary remote page into the local workbench.
    return bool(request.client and loopback(request.client.host)
                and loopback(request.url.hostname or ""))


def _same_origin(target_url: str, value: str) -> bool:
    try:
        origin, target = urlsplit(value), urlsplit(target_url)
        def identity(url):
            return (url.scheme, (url.hostname or "").lower(),
                    url.port or (443 if url.scheme == "https" else 80))
        return (not origin.username and not origin.password
                and origin.scheme in {"http", "https"}
                and origin.path in {"", "/"} and not origin.query and not origin.fragment
                and identity(origin) == identity(target))
    except ValueError:
        return False


class LocalAccessMiddleware:
    """先检查访问来源，再进入用户认证和业务路由。"""
    def __init__(self, app):
        self.app = app
        self.public_url = os.environ.get("CREATORHUB_PUBLIC_URL", "").rstrip("/")
        self.trusted_proxy = os.environ.get("CREATORHUB_TRUSTED_PROXY", "")

    async def __call__(self, scope, receive, send):
        ws = scope["type"] == "websocket"
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = scope.get("path", "")
        api = path == "/api" or path.startswith("/api/")
        error = None
        try:
            valid_local = local_request(request) and len(request.headers.getlist("host")) == 1
            # 仅接受指定代理转发给指定域名的请求，不信任客户端传来的转发地址。
            public = urlsplit(self.public_url)
            valid_proxy = bool(
                self.trusted_proxy and request.client
                and request.client.host == self.trusted_proxy
                and public.scheme == "https" and public.netloc
                and not public.username and not public.password
                and not public.path and not public.query and not public.fragment
                and len(request.headers.getlist("host")) == 1
                # Nginx 的 $host 默认不携带外部端口，Origin 仍包含端口。
                and request.url.hostname == public.hostname
                and request.url.port in (None, public.port)
            )
            request.url.port
        except ValueError:
            valid_local = valid_proxy = False
        if not (valid_local or valid_proxy):
            error = "请通过本机地址或已配置的工作台域名访问"
        elif ws and len(request.headers.getlist("origin")) != 1:
            error = "缺少工作台来源"
        elif api and (request.headers.get("sec-fetch-site", "") in {"cross-site", "same-site"}
                      or ("origin" in request.headers and not _same_origin(
                          self.public_url if valid_proxy else str(request.url).replace("ws:", "http:", 1), request.headers["origin"]))):
            error = "请从 CreatorHub 同源页面发起请求"
        if error:
            if ws:
                await send({"type": "websocket.close", "code": 1008})
                return
            await JSONResponse({"detail": error}, status_code=403,
                               headers={"Cache-Control": "no-store"})(scope, receive, send)
            return

        async def secure_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers += [(b"x-content-type-options", b"nosniff"),
                            (b"x-frame-options", b"DENY"),
                            (b"referrer-policy", b"no-referrer")]
                if not path.startswith("/static/"):
                    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)
        # Pure ASGI: do not buffer media, exports or SSE streams.
        await self.app(scope, receive, secure_send)
