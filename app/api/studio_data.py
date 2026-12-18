"""对标工作台的账号配置、批量绑定和只读作品事实。"""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, text
from sqlmodel import select
import yaml

from app.api.monitors import (
    MONITOR_PLATFORMS, TargetIn, TargetUpdate, build_monitor, douyin_number, resolve_monitor, save_monitor_update,
)
from app.api.account_works import _work_dict
from app import runtime
from app.db import get_session
from app.models import (
    AccountWork, BenchmarkMetricSnapshot, ContentRecord, ContentTranscript, DEFAULT_MONITOR_INTERVAL_SECONDS,
    DouyinAccount, MonitorTarget,
)
from app.progress_hub import progress_hub
from app.services.contents import local_video_url
from app.services.research_data import benchmark_metric_values, iso, work_link
from app.services.benchmark_collection import collection_status, is_collectable, start_collection
from app.transcript.proofread import corrected_text

router = APIRouter(prefix="/api/studio", tags=["对标工作台"])
PLATFORM_NAMES = {"douyin": "抖音", "xhs": "小红书", "shipinhao": "视频号",
                  "kuaishou": "快手", "tiktok": "TikTok", "rednote": "海外小红书",
                  "bilibili": "哔哩哔哩", "instagram": "Instagram", "twitter": "X",
                  "facebook": "Facebook", "youtube": "YouTube"}
PLATFORM_KEYS = {name: key for key, name in PLATFORM_NAMES.items()}
_BIND_TASK = "studio_douyin_binding"
_LOG = logging.getLogger(__name__)


class SourceRow(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    platform: str
    author: str = Field(default="", max_length=60)
    home: str = Field(min_length=1, max_length=4096)
    sec_uid: str | None = Field(default=None, pattern=r"^MS4w[\w-]{20,}$")
    reader: int | None = Field(default=None, ge=1)
    interval: float = Field(default=DEFAULT_MONITOR_INTERVAL_SECONDS / 60, gt=0, le=1440)
    enabled: bool = True


class SourcesDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sources: list[SourceRow] = Field(max_length=500)


class CollectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_ids: list[int] = Field(default_factory=list, max_length=500)


class BindSourcesIn(CollectIn):
    account_id: int = Field(gt=0)
    enable: bool = False


@router.get("/collect")
async def get_collection():
    return collection_status()


@router.post("/collect", status_code=202)
async def collect(body: CollectIn):
    existing = collection_status()
    if existing and existing["status"] == "running":
        raise HTTPException(409, "正在采集对标作品，请等待本轮结束")
    engine = runtime.engine
    if engine is None:
        raise HTTPException(503, "采集引擎未就绪")
    with get_session() as session:
        query = select(MonitorTarget).where(MonitorTarget.target_kind == "creator",
                                            MonitorTarget.platform.in_(MONITOR_PLATFORMS),
                                            MonitorTarget.enabled.is_(True))
        if body.target_ids:
            query = query.where(MonitorTarget.id.in_(body.target_ids))
        targets = [row.id for row in session.exec(query.order_by(MonitorTarget.id)).all()
                   if is_collectable(row)]
    if body.target_ids and set(targets) != set(body.target_ids):
        raise HTTPException(409, "部分对标未启用或未绑定抓取账号，请刷新后重试")
    if not targets:
        raise HTTPException(409, "请先绑定抓取账号并启用对标")
    return start_collection(engine, targets)


@router.get("/sources-binding")
async def get_sources_binding():
    task = progress_hub.get(_BIND_TASK)
    if not task:
        return None
    return {**task["extra"], **{key: task[key] for key in (
        "task_key", "status", "current", "total", "next_allowed_at", "error",
    )}}


@router.post("/sources-binding", status_code=202)
async def bind_sources(body: BindSourcesIn):
    existing = await get_sources_binding()
    if existing and existing["status"] == "running":
        raise HTTPException(409, "正在识别对标主页，请等待本轮结束")
    if runtime.engine is None:
        raise HTTPException(503, "采集引擎未就绪")
    with get_session() as session:
        reader = session.get(DouyinAccount, body.account_id)
        if not reader or reader.platform != "douyin" or reader.status != "active" or reader.account_role == "publish":
            raise HTTPException(409, "请选择已登录的抖音采集号或混合号")
        query = select(MonitorTarget).where(MonitorTarget.target_kind == "creator",
                                            MonitorTarget.platform == "douyin", MonitorTarget.sec_uid == "")
        if body.target_ids:
            query = query.where(MonitorTarget.id.in_(body.target_ids))
        targets = [(row.id, row.source_home) for row in session.exec(query.order_by(MonitorTarget.id))]
    if not targets:
        raise HTTPException(409, "当前没有待识别的抖音号")
    progress_hub.upsert(_BIND_TASK, category="monitor_binding", source_tab="monitors", title="识别抖音主页",
                        status="running", phase="binding", phase_label="等待识别", current=0, total=len(targets),
                        extra={"active_id": None, "active_home": "", "results": []})
    job = asyncio.create_task(_bind_sources(body, targets))
    runtime._background_tasks.add(job)
    progress_hub.register_cancel(_BIND_TASK, job.cancel)
    job.add_done_callback(_finish_binding_job)
    return await get_sources_binding()


def _finish_binding_job(job):
    runtime._background_tasks.discard(job)
    if job.cancelled():
        progress_hub.upsert(_BIND_TASK, status="canceled", phase="canceled", phase_label="已停止识别",
                            next_allowed_at=None, extra={"active_id": None, "active_home": ""})


async def _bind_source(body, target_id):
    # 只重试 CreatorHub 返回的账号读取间隔，平台验证与冷却会暂停本轮。
    deadline = datetime.now(timezone.utc) + timedelta(seconds=90)
    while True:
        try:
            return await save_monitor_update(target_id, TargetUpdate(account_id=body.account_id),
                                             enable_after_binding=body.enable)
        except HTTPException as error:
            retry = (error.headers or {}).get("Retry-After", "")
            seconds = int(retry) if error.status_code == 429 and retry.isdecimal() else 0
            next_at = datetime.now(timezone.utc) + timedelta(seconds=seconds + 1)
            if not seconds or next_at > deadline:
                raise
            progress_hub.upsert(_BIND_TASK, phase_label="等待账号读取间隔", next_allowed_at=next_at.isoformat())
            await asyncio.sleep(seconds + 1)
            progress_hub.upsert(_BIND_TASK, phase_label="正在识别主页", next_allowed_at=None)


async def _bind_sources(body, targets):
    results = []
    stop_reason = ""
    for target_id, home in targets:
        progress_hub.upsert(_BIND_TASK, phase_label="正在识别主页", extra={"active_id": target_id, "active_home": home})
        outcome = {"target_id": target_id, "home": home, "reason": "", "status": "bound"}
        try:
            saved = await _bind_source(body, target_id)
            outcome["enabled"] = saved["enabled"]
        except HTTPException as error:
            reason = str(error.detail)[:400]
            outcome.update(status="unmatched" if error.status_code in (404, 422) else "blocked", reason=reason)
            if outcome["status"] == "blocked":
                stop_reason = reason
        except Exception:
            _LOG.exception("识别对标主页异常，目标编号 %s", target_id)
            stop_reason = "识别暂时不可用，请稍后继续"
            outcome.update(status="blocked", reason=stop_reason)
        results.append(outcome)
        progress_hub.upsert(_BIND_TASK, current=len(results), extra={"results": list(results)})
        if stop_reason:
            break
    status = "failed" if stop_reason else "completed"
    progress_hub.upsert(_BIND_TASK, status=status, phase=status, error=stop_reason,
                        phase_label="本轮已暂停" if stop_reason else "本轮识别已结束",
                        next_allowed_at=None, extra={"active_id": None, "active_home": ""})


@router.get("/sources.yml")
def export_sources():
    with get_session() as session:
        rows = session.exec(select(MonitorTarget).where(
            MonitorTarget.target_kind == "creator", MonitorTarget.platform.in_(MONITOR_PLATFORMS),
        ).order_by(MonitorTarget.id)).all()
        document = {"sources": [{
            "platform": PLATFORM_NAMES.get(row.platform, row.platform),
            "author": row.alias or row.nickname,
            "home": f"https://www.douyin.com/user/{row.sec_uid}" if row.platform == "douyin" and row.sec_uid.startswith("MS4w")
            else row.source_home or row.sec_uid,
            "reader": row.account_id, "interval": row.interval_seconds / 60, "enabled": row.enabled,
        } for row in rows]}
    body = "# reader 是我的账号编号。interval 单位为分钟。\n"
    body += yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    return Response(body, media_type="application/yaml",
                    headers={"Content-Disposition": 'attachment; filename="benchmark-sources.yml"'})


def _body(row):
    platform = PLATFORM_KEYS.get(row.platform, row.platform)
    if platform not in MONITOR_PLATFORMS:
        raise HTTPException(422, "平台暂不支持对标监控")
    home = (douyin_number(row.home) or row.home) if platform == "douyin" else row.home
    return TargetIn(platform=platform, alias=row.author, url_or_secuid=home,
                    account_id=row.reader, interval_seconds=max(1, round(row.interval * 60)),
                    recent_days=3, initial_backfill_count=-1)


def _current(session, platform, home, *, lookup_home=True):
    query = select(MonitorTarget).where(MonitorTarget.target_kind == "creator", MonitorTarget.platform == platform)
    if lookup_home:
        query = query.where((MonitorTarget.source_home == home) | (MonitorTarget.sec_uid == home))
    else:
        query = query.where(MonitorTarget.sec_uid == home)
    rows = session.exec(query.limit(2)).all()
    if len(rows) > 1:
        raise HTTPException(409, "此主页匹配了多条旧订阅，请先在账号管理中确认")
    return rows[0] if rows else None


@router.post("/sources-import")
async def import_sources(file: UploadFile = File(...)):
    try:
        raw = await file.read(262_145)
        if len(raw) > 262_144:
            raise HTTPException(422, "YML 文件超过 256 KB，请拆分后上传")
        document = SourcesDocument.model_validate(yaml.safe_load(raw.decode("utf-8-sig")))
    except (yaml.YAMLError, ValidationError, UnicodeError, RecursionError):
        raise HTTPException(422, "请检查 YML 格式。每条填写 platform、home、reader、interval 和 enabled") from None

    prepared = []
    for index, row in enumerate(document.sources, 1):
        try:
            body = _body(row)
            if row.sec_uid and (body.platform != "douyin" or not douyin_number(body.url_or_secuid) or not body.account_id):
                raise HTTPException(422, "填写 sec_uid 时请同时提供公开抖音号 home 和抓取账号 reader")
            waiting = (body.platform == "douyin" and not body.account_id and not row.enabled
                       and bool(douyin_number(body.url_or_secuid)))
            with get_session() as session:
                current = _current(session, body.platform, body.url_or_secuid)
                if body.account_id:
                    account = session.get(DouyinAccount, body.account_id)
                    if not account or account.platform != body.platform or account.status != "active":
                        raise HTTPException(422, "抓取账号不存在、失效或平台不一致")
                elif row.enabled or (current and current.account_id) or (not current and not waiting):
                    raise HTTPException(422, "请填写同平台的抓取账号编号")
                stable = (
                    (current.platform, current.sec_uid, current.xsec_token, current.nickname, current.avatar, "")
                    if current and current.sec_uid else None
                )
            # 用原抖音号匹配待绑定记录，已知主页标识时不再请求平台搜索。
            if row.sec_uid:
                resolved = ("douyin", row.sec_uid, "", "", "", "")
            else:
                resolved = stable or (None if waiting else await resolve_monitor(body))
            prepared.append((row, body, resolved))
        except HTTPException as exc:
            raise HTTPException(exc.status_code, f"第 {index} 条：{exc.detail}") from None

    added = updated = 0
    seen = set()
    with get_session() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        for index, (row, body, resolved) in enumerate(prepared, 1):
            key = (body.platform, resolved[1] if resolved else "home:" + body.url_or_secuid)
            if key in seen:
                raise HTTPException(422, f"第 {index} 条与文件中其他主页重复")
            seen.add(key)
            try:
                current = _current(session, body.platform, body.url_or_secuid)
                if row.sec_uid and current and current.sec_uid and current.sec_uid != row.sec_uid:
                    raise HTTPException(409, "此抖音号与已绑定的主页标识不一致")
                if resolved:
                    canonical = _current(session, body.platform, resolved[1], lookup_home=False)
                    if current and canonical and canonical.id != current.id:
                        raise HTTPException(409, "此抖音号已指向另一条订阅")
                    current = current or canonical
                if not body.account_id and current and current.account_id:
                    raise HTTPException(409, "该订阅已绑定账号，请更新 YML 后再导入")
                build = None
                if resolved and (not current or body.account_id):
                    build = build_monitor(session, body, resolved, exclude_id=current.id if current else None)
                if current:
                    current.alias = body.alias
                    current.source_home = body.url_or_secuid
                    current.enabled = row.enabled
                    current.interval_seconds = body.interval_seconds
                    current.account_id = body.account_id
                    if resolved and not current.sec_uid:
                        _, current.sec_uid, current.xsec_token, current.nickname, current.avatar, _ = resolved
                    session.add(current)
                    updated += 1
                else:
                    if not build:
                        # 未认证的公开抖音号保留在 source_home，待匹配的主页不进入采集。
                        build = MonitorTarget(platform=body.platform, source_home=body.url_or_secuid,
                                              alias=body.alias, interval_seconds=body.interval_seconds,
                                              recent_days=body.recent_days, initial_backfill_count=body.initial_backfill_count)
                    build.enabled = row.enabled
                    session.add(build)
                    added += 1
            except HTTPException as exc:
                raise HTTPException(exc.status_code, f"第 {index} 条：{exc.detail}") from None
        session.commit()
    return {"added": added, "updated": updated}


def sample(row):
    return {"captured_at": iso(row.captured_at), "source": row.source,
            **benchmark_metric_values(row)}


@router.get("/benchmark-metrics")
def bench_metrics(ids: Annotated[list[int], Query(max_length=50)]):
    with get_session() as session:
        rows = session.exec(select(BenchmarkMetricSnapshot).where(
            BenchmarkMetricSnapshot.content_id.in_(set(ids)),
        ).order_by(BenchmarkMetricSnapshot.captured_at.desc(), BenchmarkMetricSnapshot.id.desc()))
        out = {}
        for row in rows:
            out.setdefault(row.content_id, sample(row))
            if len(out) >= len(set(ids)):
                break
        return out


@router.get("/benchmark/{content_id}")
def benchmark_detail(content_id: int):
    with get_session() as session:
        item = session.get(ContentRecord, content_id)
        if not item or item.archived:
            raise HTTPException(404, "对标作品不存在")
        rows = session.exec(select(BenchmarkMetricSnapshot).where(
            BenchmarkMetricSnapshot.content_id == item.id,
        ).order_by(BenchmarkMetricSnapshot.captured_at, BenchmarkMetricSnapshot.id))
        record = session.exec(select(ContentTranscript).where(
            ContentTranscript.source_kind == "monitor", ContentTranscript.source_id == item.id,
        ).order_by(ContentTranscript.id.desc())).first()
        local_video = local_video_url(item)
        media_status = "ready" if local_video else item.download_status if item.download_status != "done" else "pending"
        media_error = ""
        if media_status == "failed":
            # 原始下载报错可能带有签名直链。详情只显示用户能处理的原因。
            if item.error.startswith("重新读取抖音作品失败"):
                media_error = "未能从抖音重新获取这条视频的下载地址"
            elif "SSL_connect" in item.error or "SSLError" in item.error:
                media_error = "下载时与视频服务器的连接中断"
            elif "HTTP 403" in item.error:
                media_error = "平台拒绝了当前的媒体地址（HTTP 403）"
            elif "服务重启" in item.error:
                media_error = "上次下载因服务重启中断"
            else:
                media_error = "上次视频下载失败"
        return {"title": item.title or (record.title if record else ""), "description": item.desc,
                "source_url": work_link(item.platform, item.aweme_id, media_type=item.media_type),
                "local_video": local_video,
                "media_status": media_status, "media_error": media_error,
                "transcript": corrected_text(record) or (record.raw_transcript if record else ""),
                "transcript_corrected": bool(corrected_text(record)),
                "transcript_status": record.status if record else None,
                "transcript_error": record.error if record and record.status == "failed" else None,
                "snapshots": [sample(row) for row in rows]}


@router.get("/own-works")
def own_works(account_id: int | None = None, page: int = Query(1, ge=1), page_size: int = Query(6, ge=1, le=24)):
    with get_session() as session:
        query = select(AccountWork).join(DouyinAccount, AccountWork.account_id == DouyinAccount.id)
        if account_id:
            query = query.where(AccountWork.account_id == account_id)
        total = session.exec(select(func.count()).select_from(query.subquery())).one()
        rows = session.exec(query.order_by(AccountWork.create_time.desc(), AccountWork.id.desc())
                            .offset((page - 1) * page_size).limit(page_size)).all()
        return {"total": total, "items": [_work_dict(row) for row in rows]}
