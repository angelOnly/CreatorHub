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


async def _serve_workspace(control, app, jobs=None):
    tasks = set()
    control.send(True)
    try:
        while True:
            message = await asyncio.to_thread(control.recv)
            if message is None:
                break
            if message[0] == "publish":
                from app import runtime
                runtime.engine.nudge_publish_queue()
            elif message[0] == "reload_settings":
                from app.services.lifecycle import reload_workspace_settings
                reload_workspace_settings()
            elif message[0] == "login_read":
                from app import runtime
                runtime.login_tasks.pop(message[1], None)
            elif message[0] == "job":
                jobs.put_nowait(message[1:])
            else:
                task = asyncio.create_task(serve_request(app, message[1]))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
    except (EOFError, OSError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _publish_progress(control):
    from app import runtime
    from app.progress_hub import progress_hub
    previous = {}
    logins = {}
    while True:
        current = {item["task_key"]: item for item in progress_hub.snapshot()}
        changed = [v for k, v in current.items() if previous.get(k) != v]
        removed = list(previous.keys() - current.keys())
        # 扫码状态仅在工作区内存内转发，不进入通用任务表和进度列表。
        login_updates = {k: v for k, v in runtime.login_tasks.items() if logins.get(k) != v}
        # 发送期间登录可能已完成，下一轮必须对照本次实际发送的状态。
        logins = runtime.login_tasks.copy()
        if changed or removed or login_updates:
            await asyncio.to_thread(control.send, (changed, removed, login_updates))
        previous = current
        await asyncio.sleep(.4)


async def _run(control, member, role):
    from app import runtime, workspace_jobs
    from app.db import init_db
    from app.workspace_app import create_workspace_app
    from app.services.lifecycle import content_lifespan
    from app.progress_hub import progress_hub
    app = create_workspace_app(member=member)
    if role == "web":
        from app.worker_routes import connect_routes
        from app.services.lifecycle import reload_workspace_settings
        init_db(runtime.cfg.db_path)
        workspace_jobs.recover_web()
        reload_workspace_settings()
        progress_hub.bind_loop(asyncio.get_running_loop())
        pool = Workspaces(Path.cwd(), member=member)
        app.state.workers = pool
        connect_routes(app, pool)
        pool.start()
        try:
            await _serve_workspace(control, app)
        finally:
            await pool.close()
        return

    lifespan = content_lifespan if role == "content" else app.router.lifespan_context
    async with lifespan(app):
        queue = asyncio.Queue()
        for job_id in workspace_jobs.recover(role):
            queue.put_nowait((job_id, None))
        consumers = [asyncio.create_task(workspace_jobs.consume(app, role, queue)) for _ in range(2)]
        reporter = asyncio.create_task(_publish_progress(control))
        try:
            await _serve_workspace(control, app, queue)
        finally:
            for task in [reporter, *consumers]:
                task.cancel()
            await asyncio.gather(reporter, *consumers, return_exceptions=True)


def worker_main(control, workspace, role, member):
    if workspace is not None:
        workspace.mkdir(parents=True, exist_ok=True)
        os.chdir(workspace)
        os.environ["CREATORHUB_MEMBER_ROOT"] = str(workspace)
        # 普通账号从空库和独立浏览器资料开始，不读取主账号配置或平台凭据。
        for key in ("DY_CONFIG_PATH", "CREATORHUB_CONFIG_PATH", "CREATORHUB_LOG_DIR",
                    "CREATORHUB_CHANNELS_CDP_ENDPOINT", "CREATORHUB_CHANNELS_CDP_ENDPOINT_FILE",
                    "DEEPSEEK_API_KEY"):
            os.environ.pop(key, None)
    try:
        asyncio.run(_run(control, member, role))
    finally:
        control.close()


class Workspaces:
    def __init__(self, directory, *, member=None):
        self.root = Path(directory)
        self.workers = {}
        self.locks = {}
        self.writes = {}
        self.member = member
        self.services = []
        self.progress_roles = {}

    def start(self):
        self.loop = asyncio.get_running_loop()
        for role in ("browser", "content"):
            self.services.append(asyncio.create_task(self._supervise(role)))

    async def _supervise(self, role):
        from app import runtime
        from app.progress_hub import progress_hub
        while True:
            keys = set()
            try:
                control = await self.worker(role)
                while True:
                    changed, removed, logins = await asyncio.to_thread(control.recv)
                    runtime.login_tasks.update(logins)
                    for item in changed:
                        key = item.pop("task_key")
                        keys.add(key)
                        self.progress_roles[key] = role
                        progress_hub.upsert(key, **item)
                    for key in removed:
                        keys.discard(key)
                        self.progress_roles.pop(key, None)
                        progress_hub.remove(key)
            except (EOFError, OSError, RuntimeError):
                log.warning("%s 进程已断开，将重新启动", role)
                from app.workspace_jobs import interrupt_private
                await asyncio.to_thread(interrupt_private, role)
            finally:
                if role == "browser":
                    runtime.login_tasks.clear()
                for key in keys:
                    self.progress_roles.pop(key, None)
                    progress_hub.remove(key)
            await asyncio.sleep(1)

    async def send(self, uid, message):
        # 进程管道有背压，同一管道串行写入，不能在 Web 事件循环内阻塞。
        async with self.writes.setdefault(uid, asyncio.Lock()):
            control = await self.worker(uid)
            await asyncio.to_thread(control.send, message)

    def notify(self, role, message):
        async def deliver():
            try:
                await self.send(role, message)
            except (OSError, EOFError, RuntimeError):
                log.exception("后台通知失败")
                if message[0] == "job":
                    from app.workspace_jobs import delivery_failed
                    await asyncio.to_thread(delivery_failed, message[1])
        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(deliver()))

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
            role = "web" if self.member is None else uid
            member = uid != 1 if role == "web" else self.member
            folder = self.root / "workspaces" / str(uid) if role == "web" and member else None
            proc = ctx.Process(target=worker_main, args=(child, folder, role, member),
                               name=f"Studio-{uid}")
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
        for task in self.services:
            task.cancel()
        await asyncio.gather(*self.services, return_exceptions=True)
        for proc, control in self.workers.values():
            with suppress(OSError):
                await asyncio.to_thread(control.send, None)
            control.close()
        for proc, _ in self.workers.values():
            await asyncio.to_thread(proc.join, 30)
            if proc.is_alive():
                proc.terminate()
                await asyncio.to_thread(proc.join)

    async def dispatch(self, uid, scope, receive, send):
        started = False
        try:
            local, remote = socket.socketpair()
            try:
                await self.send(uid, ("request", remote))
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
