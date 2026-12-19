"""对标工作台的账号配置、批量绑定和只读作品事实。"""
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, text
from sqlmodel import select
import yaml

from app.api.monitors import MONITOR_PLATFORMS, douyin_number, find_source
from app.services.source_binding import configure_binding, local_creator, readers_by_platform
from app.api.account_works import _work_dict
from app import runtime
from app.db import get_session
from app.models import (
    AccountWork, BenchmarkMetricSnapshot, ContentRecord, ContentTranscript, DEFAULT_MONITOR_INTERVAL_SECONDS,
    DouyinAccount, MonitorTarget,
)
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


class SourceRow(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    platform: str
    author: str = Field(default="", max_length=60)
    home: str = Field(default="", max_length=4096)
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
    enable: bool = True
    rebind: bool = False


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


@router.post("/sources-binding")
def bind_sources(body: BindSourcesIn):
    with get_session() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        readers = readers_by_platform(session)
        platform = next((key for key, ids in readers.items() if body.account_id in ids), None)
        if not platform:
            raise HTTPException(409, "请选择已登录且可采集的抓取账号")
        query = select(MonitorTarget).where(
            MonitorTarget.platform == platform, MonitorTarget.target_kind == "creator",
            MonitorTarget.rebind_required.is_(body.rebind),
            MonitorTarget.binding_pending.is_(not body.rebind),
            (MonitorTarget.account_id.is_(None) | (MonitorTarget.sec_uid == "")))
        if body.target_ids:
            query = query.where(MonitorTarget.id.in_(body.target_ids))
        rows = session.exec(query).all()
        if not rows or (body.target_ids and len(rows) != len(set(body.target_ids))):
            raise HTTPException(409, "对标已变更，请刷新后重新选择")
        for row in rows:
            if not row.sec_uid and row.source_home:
                row.sec_uid, row.xsec_token = local_creator(platform, row.source_home)
            configure_binding(row, readers, body.enable, body.account_id)
        count = len(rows)
        session.commit()
        return {"bound": count}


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
            "reader": row.account_id, "interval": row.interval_seconds / 60, "enabled": row.enabled or row.binding_pending,
        } for row in rows]}
    body = "# reader 是我的账号编号。interval 单位为分钟。\n"
    body += yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    return Response(body, media_type="application/yaml",
                    headers={"Content-Disposition": 'attachment; filename="benchmark-sources.yml"'})


@router.post("/sources-import")
def import_sources(file: UploadFile = File(...)):
    try:
        raw = file.file.read(262_145)
        if len(raw) > 262_144:
            raise HTTPException(422, "YML 文件超过 256 KB，请拆分后上传")
        document = SourcesDocument.model_validate(yaml.safe_load(raw.decode("utf-8-sig")))
    except (yaml.YAMLError, ValidationError, UnicodeError, RecursionError):
        raise HTTPException(422, "请检查 YML 格式。每条需填写 platform 和主页或名称，reader 可留空或填写同平台账号编号") from None

    added = updated = 0
    skipped = []
    seen = set()
    with get_session() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        readers = readers_by_platform(session)
        for index, row in enumerate(document.sources, 1):
            try:
                platform = PLATFORM_KEYS.get(row.platform, row.platform)
                if platform not in MONITOR_PLATFORMS:
                    raise HTTPException(422, "平台暂不支持对标监控")
                home = (douyin_number(row.home) or row.home) if platform == "douyin" else row.home
                if not home and not row.author:
                    raise HTTPException(422, "请填写创作者主页或名称")
                if row.sec_uid and (platform != "douyin" or not douyin_number(home)):
                    raise HTTPException(422, "填写 sec_uid 时请同时提供公开抖音号 home")
                uid, token = local_creator(platform, home)
                uid = row.sec_uid or uid
                # 旧清单可能只保留了补主页前的昵称。同名不足以确认身份，既不覆盖也不新增。
                if not home and session.exec(select(MonitorTarget.id).where(
                        MonitorTarget.platform == platform, MonitorTarget.target_kind == "creator",
                        (MonitorTarget.alias == row.author) | (MonitorTarget.nickname == row.author),
                        (MonitorTarget.source_home != "") | (MonitorTarget.sec_uid != "")
                ).limit(1)).first():
                    skipped.append(index)
                    continue
                current = find_source(session, platform, home, row.author)
                if uid:
                    canonical = find_source(session, platform, uid, lookup_home=False)
                    if current and current.sec_uid and current.sec_uid != uid:
                        raise HTTPException(409, "此入口与已绑定的主页标识不一致")
                    if current and canonical and canonical.id != current.id:
                        raise HTTPException(409, "此主页已指向另一条订阅")
                    current = current or canonical
                # 可以用补齐主页的增量清单完善同名草稿，绝不按名称改写已识别的账号。
                if not current and home and row.author:
                    current = find_source(session, platform, "", row.author)
                if not current:
                    current = MonitorTarget(platform=platform, enabled=False, initial_backfill_count=-1, recent_days=3)
                    added += 1
                else:
                    updated += 1
                if current.id in seen:
                    raise HTTPException(422, "与文件中其他主页重复")
                current.source_home = home
                if "author" in row.model_fields_set:
                    current.alias = row.author
                current.interval_seconds = max(1, round(row.interval * 60))
                if uid:
                    current.sec_uid = uid
                    current.xsec_token = token or current.xsec_token
                requested = row.enabled
                if current.id and "enabled" not in row.model_fields_set:
                    requested = current.enabled or current.binding_pending
                configure_binding(current, readers, requested, row.reader)
                session.add(current)
                session.flush()
                seen.add(current.id)
            except HTTPException as exc:
                raise HTTPException(exc.status_code, f"第 {index} 条：{exc.detail}") from None
        session.commit()
    result = {"added": added, "updated": updated}
    if skipped:
        result["skipped"] = skipped
    return result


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
