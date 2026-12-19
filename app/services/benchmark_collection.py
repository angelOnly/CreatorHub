"""对标工作台的手动采集批次，具体读取由已有监控引擎负责。"""
import asyncio
import logging
from datetime import datetime, timezone
from time import monotonic_ns

from app import runtime
from app.db import get_session
from app.models import MonitorTarget
from app.progress_hub import progress_hub
from app.services.login_sessions import has_active_open_browser

_PREFIX = "studio_benchmark_collection:"
_LOG = logging.getLogger(__name__)


def collection_status():
    # 页面查最近一批，后台任务始终按自己提交时的完整编号读取。
    batches = progress_hub.active_by_prefix(_PREFIX)
    if not batches:
        return None
    row = batches[max(batches)]
    return {**row["extra"], "task_key": row["task_key"], "status": row["status"], "current": row["current"],
            "total": row["total"], "next_allowed_at": row["next_allowed_at"]}


def start_collection(engine, targets):
    key = f"{_PREFIX}{monotonic_ns():020d}"
    progress_hub.upsert(key, category="monitor_scan", title="采集对标作品",
                        source_tab="monitors", status="running", phase="scanning",
                        phase_label="正在采集对标作品", current=0, total=len(targets),
                        extra={"active_id": None, "target_ids": targets, "results": []})
    job = asyncio.create_task(_collect(engine, targets, key))
    runtime._background_tasks.add(job)
    job.add_done_callback(runtime._background_tasks.discard)
    return collection_status()


def is_collectable(target):
    return bool(target and target.target_kind == "creator" and target.enabled
                and target.account_id and target.sec_uid)


async def _read_target(engine, target_id):
    with get_session() as session:
        target = session.get(MonitorTarget, target_id)
        if not is_collectable(target):
            return {"skipped": True, "reason": "目标已暂停、删除或取消绑定"}
        account_id = target.account_id
    if await has_active_open_browser(account_id):
        return {"skipped": True, "reason": "抓取账号浏览器正在使用，请完成操作并关闭窗口"}
    return await engine.scan_target(target_id)


async def _collect(engine, targets, key):
    results = []
    state = "completed"
    try:
        for target_id in targets:
            progress_hub.upsert(key, next_allowed_at=None, extra={"active_id": target_id})
            try:
                result = await _read_target(engine, target_id)
                # 只等待项目自身的最小读取间隔。平台验证、冷却和网络异常仍由原风控处理。
                local_deadline = result.get("next_allowed_at")
                if result.get("signal") == "kind_gap" and local_deadline:
                    deadline = datetime.fromisoformat(local_deadline).replace(tzinfo=timezone.utc)
                    progress_hub.upsert(key, immediate=True, next_allowed_at=deadline.isoformat())
                    await asyncio.sleep(max(0, (deadline - datetime.now(timezone.utc)).total_seconds()))
                    progress_hub.upsert(key, next_allowed_at=None)
                    result = await _read_target(engine, target_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.exception("对标采集目标 %s 执行异常", target_id)
                result = {"error": "采集执行异常，请稍后重新提交"}
            skip = result.get("skipped")
            error = result.get("error")
            if skip:
                status = "skipped"
                reason = result.get("reason") or (skip if isinstance(skip, str) else error) or "本次跳过"
            elif result.get("partial"):
                status = "partial"
                reason = f"部分完成，{result.get('failed', 0)} 条作品详情读取失败"
            elif error or not result.get("ok"):
                status = "failed"
                reason = error or "未能读取作品"
            else:
                status = "completed"
                reason = ""
            results.append({"target_id": target_id, "status": status, "reason": str(reason)[:400],
                            "ai_filtered": result.get("ai_filtered", 0),
                            "screening_note": result.get("screening_note", ""),
                            "new": result.get("new") or 0, "signal": result.get("signal"),
                            "next_allowed_at": result.get("next_allowed_at")})
            progress_hub.upsert(key, current=len(results), extra={"results": list(results)})
    except asyncio.CancelledError:
        state = "canceled"
        raise
    finally:
        progress_hub.upsert(key, immediate=True, status=state, phase=state,
                            phase_label="本轮采集已结束" if state == "completed" else "采集已取消",
                            next_allowed_at=None, extra={"active_id": None})
