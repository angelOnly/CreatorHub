"""工作区后台操作。Web 先校验入队，执行进程沿用原业务处理和状态判断。"""
import asyncio
from contextlib import ExitStack
from datetime import datetime, timedelta
import inspect
import json
import logging
from pathlib import Path
import shutil
import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.routing import request_response
from sqlalchemy import delete, update
from sqlalchemy.orm import load_only
from sqlmodel import select
from starlette.datastructures import Headers, UploadFile

from app.db import get_session
from app.models import WorkspaceJob
from app.progress_hub import progress_hub, TERMINAL_STATUSES

router = APIRouter(prefix="/api/jobs")
log = logging.getLogger(__name__)


def public(row, detail=False):
    data = dict(job_id=row.id, operation=row.operation, status=row.status, error=row.error,
                created_at=row.created_at, finished_at=row.finished_at)
    if detail and row.result:
        data["result"] = json.loads(row.result)
        if row.status == "running" and isinstance(data["result"], dict):
            key = data["result"].get("task_key")
            item = progress_hub.get(key) if key else None
            if item:
                data["stage"] = item.get("phase_label")
    return data


@router.get("")
def recent_jobs():
    with get_session() as db:
        return [public(row) for row in db.exec(select(WorkspaceJob).options(
            load_only(WorkspaceJob.id, WorkspaceJob.status, WorkspaceJob.operation, WorkspaceJob.error,
                      WorkspaceJob.created_at, WorkspaceJob.finished_at)).order_by(
            WorkspaceJob.created_at.desc()).limit(50))]


@router.get("/{job_id}")
def job_detail(job_id: str):
    with get_session() as db:
        row = db.get(WorkspaceJob, job_id)
        if not row:
            raise HTTPException(404, "后台任务不存在")
        return public(row, True)


@router.post("/{job_id}/cancel")
def cancel_job(job_id: str):
    # 和领取共用条件更新，已进入平台操作的任务不能假报取消。
    with get_session() as db:
        result = db.execute(update(WorkspaceJob).where(
            WorkspaceJob.id == job_id, WorkspaceJob.status == "queued"
        ).values(status="canceled", payload="", finished_at=datetime.utcnow()))
        db.commit()
        if not result.rowcount:
            raise HTTPException(409, "任务已开始或已结束，不能撤回")
    discard_files(job_id)
    return {"job_id": job_id, "status": "canceled"}


def insert(job):
    with get_session() as db:
        db.add(job)
        db.commit()


def staging():
    from app import runtime
    return Path(runtime.cfg.db_path).resolve().parent / "job-uploads"


def discard_files(job_id):
    shutil.rmtree(staging() / job_id, ignore_errors=True)


def stage_files(job_id, uploads):
    # 只保存文件引用。工作进程直接读取暂存文件，不必再解析一次大文件上传。
    folder = staging() / job_id
    folder.mkdir(parents=True)
    entries = []
    for index, part in enumerate(uploads):
        with (folder / str(index)).open("xb") as out:
            shutil.copyfileobj(part.file, out, length=1024 * 1024)
        entries.append([part.filename, part.content_type, part.size])
    return entries


def queue_route(route, pool, role, *, volatile=False):
    # 保留 FastAPI 原参数、文件、依赖验证；仅将通过验证后的调用替换为入队。
    dep = route.dependant
    async def submit(**values):
        job_id = uuid.uuid4().hex
        payload = {"module": route.endpoint.__module__}
        if dep.request_param_name:
            request = values.pop(dep.request_param_name)
            fields = ["idempotency-key"]
            if volatile:
                fields.extend(["x-creatorhub-admin-token", "x-creatorhub-actor"])
            payload["headers"] = {k: request.headers[k] for k in fields if k in request.headers}
            payload["client"] = request.scope.get("client")
        if dep.response_param_name:
            values.pop(dep.response_param_name)
        try:
            if values.get("file") or values.get("files"):
                uploads = values.pop("files") if "files" in values else [values.pop("file")]
                payload["files"] = await asyncio.to_thread(stage_files, job_id, uploads)
            # 保留 PATCH 未传字段的语义。只交接已通过校验的参数，不保存原请求或请求头全集。
            payload["values"] = jsonable_encoder(values, exclude_unset=True)
            job = WorkspaceJob(id=job_id, role=role, operation=route.name,
                               payload="" if volatile else json.dumps(payload))
            await asyncio.to_thread(insert, job)
        except Exception:
            await asyncio.to_thread(discard_files, job_id)
            raise
        # 含临时凭据的调用只经私有管道传递，故障后要求重新输入。
        pool.notify(role, ("job", job_id, payload if volatile else None))
        return JSONResponse({"job_id": job_id, "status": "queued"}, 202)

    dep.call = submit
    route.app = request_response(route.get_route_handler())


def delivery_failed(job_id):
    # 只有尚未领取的消息能确认没有执行，已领取的结果由原进程或恢复流程处理。
    with get_session() as db:
        changed = db.execute(update(WorkspaceJob).where(WorkspaceJob.id == job_id,
            WorkspaceJob.status == "queued").values(status="failed", payload="", finished_at=datetime.utcnow(),
                                                  error="未能送达后台进程，任务未执行，请重新提交"))
        db.commit()
    if changed.rowcount:
        discard_files(job_id)


def finish(job_id, status, *, result="", error=""):
    with get_session() as db:
        db.execute(update(WorkspaceJob).where(
            WorkspaceJob.id == job_id, WorkspaceJob.status == "running"
        ).values(status=status, payload="", result=result, error=error, finished_at=datetime.utcnow()))
        db.commit()


def recover_web():
    # Web 进程重启时回收传输中断留下的文件，保留尚未领取的任务。
    with get_session() as db:
        if staging().is_dir():
            pending = set(db.exec(select(WorkspaceJob.id).where(WorkspaceJob.status == "queued")))
            for folder in staging().iterdir():
                if (folder.is_dir() and len(folder.name) == 32 and folder.name not in pending
                        and all(c in "0123456789abcdef" for c in folder.name)):
                    discard_files(folder.name)
    interrupt_private()


def interrupt_private(role=None):
    # 私有参数没有落盘，进程丢失后不能让任务一直停在排队中。
    with get_session() as db:
        query = update(WorkspaceJob).where(WorkspaceJob.status == "queued", WorkspaceJob.payload == "")
        if role:
            query = query.where(WorkspaceJob.role == role)
        db.execute(query.values(status="interrupted", finished_at=datetime.utcnow(),
                                error="执行进程中断，请重新提交连接或验证请求"))
        db.commit()


def recover(role):
    now = datetime.utcnow()
    with get_session() as db:
        stale = list(db.exec(select(WorkspaceJob.id).where(WorkspaceJob.role == role, WorkspaceJob.status == "running")))
        db.execute(delete(WorkspaceJob).where(WorkspaceJob.finished_at < now - timedelta(days=7)))
        db.execute(update(WorkspaceJob).where(WorkspaceJob.role == role,
            WorkspaceJob.status == "running"
        ).values(status="interrupted", payload="", result="", finished_at=now,
                 error="执行进程中断，请先核对操作结果，未自动重试"))
        db.commit()
        for job_id in stale:
            discard_files(job_id)
        return list(db.exec(select(WorkspaceJob.id).where(
            WorkspaceJob.role == role, WorkspaceJob.status == "queued", WorkspaceJob.payload != ""
        ).order_by(WorkspaceJob.created_at)))


def claim(role, job_id):
    with get_session() as db:
        changed = db.execute(update(WorkspaceJob).where(WorkspaceJob.id == job_id,
            WorkspaceJob.role == role, WorkspaceJob.status == "queued").values(status="running"))
        if not changed.rowcount:
            return None
        row = db.get(WorkspaceJob, job_id)
        data = row.operation, row.payload
        row.payload = ""
        db.commit()
        return data


def save_receipt(job_id, receipt):
    with get_session() as db:
        db.execute(update(WorkspaceJob).where(WorkspaceJob.id == job_id).values(result=receipt, payload=""))
        db.commit()


async def follow_progress(job_id, key, receipt):
    # 领域任务有自己的进度和取消入口，启动回执不能当作执行完成。
    await asyncio.to_thread(save_receipt, job_id, receipt)
    while True:
        item = progress_hub.get(key)
        if not item:
            await asyncio.to_thread(finish, job_id, "interrupted", error="未能获取最终进度，请核对业务记录")
            return
        if item["status"] in TERMINAL_STATUSES:
            final = json.loads(receipt)
            final.update(item.get("extra") or {})
            final.update(status=item["status"], current=item.get("current"), total=item.get("total"),
                         phase_label=item.get("phase_label"), error=item.get("error") or "")
            await asyncio.to_thread(finish, job_id, item["status"], result=json.dumps(final, ensure_ascii=False),
                                    error=final["error"])
            return
        await asyncio.sleep(.5)


async def invoke(app, operation, job_id, payload):
    # 只调用该成员工作区已经注册的处理函数。复用路由字段恢复业务模型。
    route = next(r for r in app.routes if r.name == operation and r.endpoint.__module__ == payload["module"])
    dep = route.dependant
    values = payload["values"]
    if dep.request_param_name:
        values[dep.request_param_name] = Request({"type": "http", "app": app, "client": payload["client"],
                                                 "headers": Headers(payload["headers"]).raw})
    if dep.response_param_name:
        values[dep.response_param_name] = Response()
    with ExitStack() as opened:
        if "files" in payload:
            uploads = []
            for i, (name, mime, size) in enumerate(payload["files"]):
                stream = opened.enter_context((staging() / job_id / str(i)).open("rb"))
                uploads.append(UploadFile(stream, filename=name, size=size,
                                          headers=Headers({"content-type": mime or "application/octet-stream"})))
            if any(field.name == "files" for field in dep.body_params):
                values["files"] = uploads
            else:
                values["file"] = uploads[0]
        for field in dep.body_params:
            if field.name in values and isinstance(values[field.name], dict):
                value, errors = field.validate(values[field.name], {}, loc=("body", field.name))
                if errors:
                    raise HTTPException(422, "任务参数已失效，请重新提交")
                values[field.name] = value
        if inspect.iscoroutinefunction(route.endpoint):
            return await route.endpoint(**values)
        return await asyncio.to_thread(route.endpoint, **values)


async def execute(app, role, job_id, volatile):
    claimed = await asyncio.to_thread(claim, role, job_id)
    if not claimed:
        return
    operation, saved = claimed
    payload = {}
    try:
        payload = volatile or json.loads(saved)
        result = await invoke(app, operation, job_id, payload)
        encoded = json.dumps(jsonable_encoder(result), ensure_ascii=False)
        failed = isinstance(result, dict) and (result.get("ok") is False or bool(result.get("execution_error")))
        if not failed and operation in {"collect", "sync_account_works", "run_now"}:
            from app import runtime
            watcher = asyncio.create_task(follow_progress(job_id, result["task_key"], encoded))
            runtime._background_tasks.add(watcher)
            watcher.add_done_callback(runtime._background_tasks.discard)
            return
        error = (result.get("execution_error") or result.get("detail") or result.get("error")) if isinstance(result, dict) else ""
        await asyncio.to_thread(finish, job_id, "failed" if failed else "completed",
                                result=encoded,
                                error=str(error or "操作未完成")[:600] if failed else "")
    except HTTPException as exc:
        await asyncio.to_thread(finish, job_id, "failed", error=str(exc.detail or "操作未完成")[:600])
    except Exception as exc:
        log.error("后台操作 %s 执行异常：%s", operation, type(exc).__name__)
        await asyncio.to_thread(finish, job_id, "interrupted",
                                error="执行异常，请核对操作结果后再决定是否重试")
    finally:
        if "files" in payload:
            await asyncio.to_thread(discard_files, job_id)


async def consume(app, role, queue):
    while True:
        job_id, volatile = await queue.get()
        try:
            await execute(app, role, job_id, volatile)
        except Exception:
            log.exception("工作区任务存取失败")
