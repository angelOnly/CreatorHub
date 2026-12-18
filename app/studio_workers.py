"""在单个 Web 入口下运行按用户分开的采集、浏览器与发布引擎。"""
import asyncio
from contextlib import suppress
import logging
import marshal
import multiprocessing
import os
from pathlib import Path
import socket
import struct

from anyio.from_thread import start_blocking_portal
from starlette.responses import JSONResponse

log = logging.getLogger(__name__)
SCOPE_FIELDS = ("type", "asgi", "http_version", "method", "scheme", "path", "raw_path",
                "creatorhub_api_key_authenticated", "query_string", "root_path", "headers", "server", "client")


async def write_event(writer, event):
    # 私有套接字只传 ASGI 基础类型；长度分帧支持上传、媒体和流式事件。
    data = marshal.dumps(event)
    writer.write(struct.pack("!I", len(data)))
    writer.write(data)
    await writer.drain()


async def read_event(reader):
    size, = struct.unpack("!I", await reader.readexactly(4))
    return marshal.loads(await reader.readexactly(size))


async def serve_request(app, sock):
    reader, writer = await asyncio.open_connection(sock=sock)
    try:
        scope = await read_event(reader)
        async def receive():
            try:
                await write_event(writer, {"type": "workspace.receive"})
                return await read_event(reader)
            except asyncio.IncompleteReadError:
                if scope["type"] == "websocket":
                    return {"type": "websocket.disconnect", "code": 1006}
                return {"type": "http.disconnect"}

        await app(scope, receive, lambda message: write_event(writer, message))
    except (BrokenPipeError, ConnectionResetError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


def _studio_request(scope):
    # 只把不操作浏览器的工作台请求分离出来。页面、账号锁和调度仍归同一引擎。
    path = scope["path"]
    return scope["type"] == "http" and (
        path == "/api/drafts" or path.startswith("/api/drafts/") or path == "/api/inbox"
        or (scope["method"] == "GET" and path in {
            "/api/publish", "/api/accounts", "/api/risk-control/accounts", "/api/monitors", "/api/topics",
        })
    )


async def _serve_workspace(control, app, engine_loop):
    tasks = set()
    control.send(True)
    try:
        while True:
            message = await asyncio.to_thread(control.recv)
            if message is None:
                break
            sock, studio = message
            request = serve_request(app, sock)
            if studio:
                task = asyncio.create_task(request)
            else:
                # 提交到浏览器所在的循环，不等待该循环空闲才接收下一次网页请求。
                task = asyncio.wrap_future(asyncio.run_coroutine_threadsafe(request, engine_loop))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    except EOFError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def worker_main(control, workspace):
    if workspace is not None:
        workspace.mkdir(parents=True, exist_ok=True)
        os.chdir(workspace)
        os.environ["CREATORHUB_MEMBER_ROOT"] = str(workspace)
        # 普通账号从空库和独立浏览器资料开始，不读取主账号配置或平台凭据。
        for key in ("DY_CONFIG_PATH", "CREATORHUB_CONFIG_PATH", "CREATORHUB_LOG_DIR",
                    "CREATORHUB_CHANNELS_CDP_ENDPOINT", "CREATORHUB_CHANNELS_CDP_ENDPOINT_FILE",
                    "DEEPSEEK_API_KEY"):
            os.environ.pop(key, None)
    from app.workspace_app import create_workspace_app
    app = create_workspace_app(member=workspace is not None)

    try:
        with start_blocking_portal() as engine:
            with engine.wrap_async_context_manager(app.router.lifespan_context(app)):
                asyncio.run(_serve_workspace(control, app, engine.call(asyncio.get_running_loop)))
    finally:
        control.close()


class Workspaces:
    def __init__(self, directory):
        self.root = Path(directory)
        self.workers = {}
        self.locks = {}

    async def worker(self, uid):
        async with self.locks.setdefault(uid, asyncio.Lock()):
            existing = self.workers.get(uid)
            if existing and existing[0].is_alive():
                return existing[1]
            if existing:
                existing[1].close()
                existing[0].join()
            ctx = multiprocessing.get_context("spawn")
            parent, child = ctx.Pipe()
            folder = None if uid == 1 else self.root / "workspaces" / str(uid)
            proc = ctx.Process(target=worker_main, args=(child, folder), name=f"Studio-{uid}")
            proc.start()
            child.close()
            try:
                if not await asyncio.to_thread(parent.poll, 90) or not parent.recv():
                    raise RuntimeError("工作区启动超时")
            except BaseException:
                parent.close()
                if proc.is_alive():
                    proc.terminate()
                await asyncio.to_thread(proc.join)
                raise
            self.workers[uid] = proc, parent
            return parent

    async def close(self):
        for proc, control in self.workers.values():
            with suppress(OSError):
                control.send(None)
            control.close()
        for proc, _ in self.workers.values():
            await asyncio.to_thread(proc.join, 30)
            if proc.is_alive():
                proc.terminate()
                await asyncio.to_thread(proc.join)

    async def dispatch(self, uid, scope, receive, send):
        started = False
        try:
            control = await self.worker(uid)
            local, remote = socket.socketpair()
            try:
                control.send((remote, _studio_request(scope)))
            except BaseException:
                local.close()
                raise
            finally:
                remote.close()
            reader, writer = await asyncio.open_connection(sock=local)
            demand = asyncio.Event()
            async def upload():
                while True:
                    await demand.wait()
                    demand.clear()
                    event = await receive()
                    await write_event(writer, event)
                    if event["type"] in {"http.disconnect", "websocket.disconnect"}:
                        return
            sender = None
            try:
                request = {k: scope[k] for k in SCOPE_FIELDS if k in scope}
                request["root_path"] = scope.get("root_path", "").removesuffix("/api")
                request["headers"] = [(k, v) for k, v in scope["headers"]
                                      if k.lower() not in {b"authorization", b"cookie"}]
                await write_event(writer, request)
                sender = asyncio.create_task(upload())
                while True:
                    event = await read_event(reader)
                    if event["type"] == "workspace.receive":
                        demand.set()
                        continue
                    await send(event)
                    started = True
                    if event["type"] == "websocket.close":
                        break
                    if event["type"] == "http.response.body" and not event.get("more_body"):
                        break
            finally:
                if sender:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
                writer.close()
        except (EOFError, OSError, RuntimeError):
            if scope["type"] == "websocket":
                with suppress(RuntimeError, OSError):
                    await send({"type": "websocket.close", "code": 1011})
                return
            if started:
                raise
            log.exception("用户工作区暂时不可用")
            await JSONResponse({"detail": "工作区未就绪，请检查服务日志后重试；提交结果请先核对"},
                               503)(scope, receive, send)
