"""正式工作台入口。会话决定业务工作区，个人 API Key 可投稿、核对草稿和执行白名单查询。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import mimetypes
from pathlib import Path
import re

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .agent.mcp_server import ALLOWED_TOOLS
from .config import load_config
from .local_access import LocalAccessMiddleware
from .studio_identity import COOKIE, SESSION_SECONDS, Identities
from .studio_workers import Workspaces
from .api.pages import router as pages

WEB_DIR = Path(__file__).resolve().parent / "web"


class Credentials(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


def create_app():
    @asynccontextmanager
    async def lifespan(app):
        legacy_db = Path(load_config().db_path).resolve()
        directory = legacy_db.parent
        store = app.state.users = Identities(directory)
        workers = app.state.workspaces = Workspaces(directory)
        async def restore(uid):
            try:
                await workers.worker(uid)
            except (EOFError, OSError, RuntimeError):
                logging.getLogger(__name__).exception("恢复工作区失败，访问时将重试")
        # 即使用户没有打开网页，已有账号的预约发布与监控仍要恢复。
        registered = store.users()
        if not registered and legacy_db.is_file():
            registered = [1]  # 首次设置期间，已排期的原工作区任务仍按原计划运行。
        restores = [asyncio.create_task(restore(uid)) for uid in registered]
        try:
            yield
        finally:
            await asyncio.gather(*restores)
            await workers.close()

    app = FastAPI(title="CreatorHub", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(LocalAccessMiddleware)
    app.include_router(pages)
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    def user(request):
        identity = app.state.users.identify(request.cookies.get(COOKIE))
        if identity is None:
            raise HTTPException(401, "请先登录 CreatorHub")
        return identity

    @app.get("/api/auth/me")
    def me(request: Request):
        identity = app.state.users.identify(request.cookies.get(COOKIE))
        return {"user": identity, "setup": not app.state.users.users()}

    def login_response(body):
        raw = app.state.users.login(body.name, body.password)
        response = JSONResponse({"ok": True})
        response.set_cookie(COOKIE, raw, httponly=True, samesite="strict", max_age=SESSION_SECONDS)
        return response

    @app.post("/api/auth/setup")
    def setup(body: Credentials):
        app.state.users.create(body.name, body.password, first=True)
        return login_response(body)

    @app.post("/api/auth/login")
    def login(body: Credentials):
        return login_response(body)

    @app.post("/api/auth/users", status_code=201)
    def add_user(request: Request, body: Credentials):
        if user(request)["id"] != 1:
            raise HTTPException(403, "仅主账号可以添加用户")
        return {"id": app.state.users.create(body.name, body.password)}

    @app.post("/api/auth/logout")
    def logout(request: Request):
        app.state.users.logout(request.cookies.get(COOKIE, ""))
        response = Response(status_code=204)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/api/auth/api-key")
    def key_status(request: Request):
        return app.state.users.key_status(user(request)["id"])

    @app.post("/api/auth/api-key")
    @app.put("/api/auth/api-key")
    def issue_key(request: Request):
        result = app.state.users.issue_key(user(request)["id"], rotate=request.method == "PUT")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.delete("/api/auth/api-key")
    def revoke_key(request: Request):
        return app.state.users.revoke_key(user(request)["id"])

    async def dispatch(scope, receive, send):
        if scope["type"] == "websocket":
            socket = WebSocket(scope, receive, send)
            identity = await run_in_threadpool(app.state.users.identify, socket.cookies.get(COOKIE))
            if not identity or scope["path"] != "/api/login/browser/view":
                await socket.close(code=1008)
                return
            await app.state.workspaces.dispatch(identity["id"], scope, receive, send)
            return
        request = Request(scope)
        auth = request.headers.get("authorization")
        bearer = auth is not None
        secret = auth[7:] if auth and auth.lower().startswith("bearer ") else ""
        if not bearer:
            secret = request.cookies.get(COOKIE)
        identity = await run_in_threadpool(app.state.users.identify, secret, bearer=bearer)
        method, path = request.method, scope["path"]
        if not identity:
            response = JSONResponse({"detail": "请登录工作台或配置有效的 CREATORHUB_API_KEY"}, 401,
                                    headers={"X-CreatorHub-Login": "required"})
        elif bearer and not (
            (method, path) in {("POST", "/api/inbox"), ("GET", "/api/accounts"), ("GET", "/api/agent/tools")}
            or method == "GET" and re.fullmatch(r"/api/drafts/[0-9a-f]{32}", path)
            or method == "POST" and path in {"/api/agent/tools/" + name for name in ALLOWED_TOOLS}
        ):
            response = JSONResponse({"detail": "个人 API Key 不能执行此操作"}, 403)
        else:
            # 仅传递鉴权结果，工作区进程不会收到密钥。
            scope["creatorhub_api_key_authenticated"] = bearer
            await app.state.workspaces.dispatch(identity["id"], scope, receive, send)
            return
        await response(scope, receive, send)

    app.mount("/api", dispatch)
    return app


# Windows 注册表常被第三方编辑器改写为非标准 Content Type（如 .css -> application/x-css、
# .js -> text/plain），配合 nosniff 会被浏览器拒载；启动时显式锁定标准 Web/媒体 MIME 映射。
_STANDARD_MIME_TYPES: tuple[tuple[str, str], ...] = (
    (".css", "text/css"),
    (".js", "text/javascript"),
    (".mjs", "text/javascript"),
    (".html", "text/html"),
    (".htm", "text/html"),
    (".json", "application/json"),
    (".svg", "image/svg+xml"),
    (".ico", "image/x-icon"),
    (".png", "image/png"),
    (".jpg", "image/jpeg"),
    (".jpeg", "image/jpeg"),
    (".gif", "image/gif"),
    (".webp", "image/webp"),
    (".avif", "image/avif"),
    (".woff", "font/woff"),
    (".woff2", "font/woff2"),
    (".ttf", "font/ttf"),
    (".wasm", "application/wasm"),
    (".txt", "text/plain"),
    (".mp4", "video/mp4"),
    (".webm", "video/webm"),
    (".mov", "video/quicktime"),
    (".mp3", "audio/mpeg"),
    (".m4a", "audio/mp4"),
)


def _ensure_standard_mime_types() -> None:
    for ext, media_type in _STANDARD_MIME_TYPES:
        mimetypes.add_type(media_type, ext, strict=True)


_ensure_standard_mime_types()
app = create_app()
