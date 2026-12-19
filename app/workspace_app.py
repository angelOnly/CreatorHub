"""组装单个用户的业务路由、进程内状态和后台调度。"""
from fastapi import FastAPI

from . import runtime
from .api.routes import register_routes
from .logging_setup import RequestLoggingMiddleware
from .services.lifecycle import lifespan


def member_route(route):
    """普通工作台只开放页面需要的接口；宿主目录、代理与浏览器内核由主账号管理。"""
    path = route.path
    if path == "/api/accounts/{account_id}":
        return "DELETE" in route.methods
    if path.startswith(("/api/jobs", "/api/drafts", "/api/studio/", "/api/login/", "/api/monitors",
                        "/api/research/", "/api/topic-runs", "/api/topics", "/api/agent/channels")):
        return True
    if path.startswith("/api/contents/"):
        return ("GET" in route.methods or path in {"/api/contents/batch-download", "/api/contents/batch-delete"})
    return path in {
        "/api/inbox", "/api/accounts", "/api/account-works/{work_id}/metrics",
        "/api/accounts/{account_id}/works/sync", "/api/accounts/{account_id}/open-browser",
        "/api/risk-control/accounts", "/api/risk-control/accounts/{account_id}/clear",
        "/api/me/positioning", "/api/contents", "/api/transcripts/extract",
        "/api/publish", "/api/progress/tasks/{task_key:path}/cancel",
        "/api/agent/settings", "/api/agent/tools", "/api/agent/tools/{name}", "/api/agent/context", "/api/agent/runs", "/api/agent/models", "/api/agent/test",
        "/api/thumb", "/api/ig-media-thumb", "/api/tw-media-thumb", "/api/fb-media-thumb",
        "/api/yt-media-thumb",
    } and (path not in {"/api/agent/runs", "/api/publish"} or "GET" in route.methods)


def create_workspace_app(*, member):
    app = FastAPI(lifespan=lifespan)
    app.state.member = member
    app.add_middleware(RequestLoggingMiddleware, cfg_getter=lambda: runtime.cfg)
    register_routes(app)
    from .workspace_jobs import router as jobs
    app.include_router(jobs)
    if member:
        app.router.routes[:] = [route for route in app.routes if member_route(route)]
    return app
