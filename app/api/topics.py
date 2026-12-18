"""工作台中的模型选择、选题和发布作品复盘。"""
import json
import re

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlmodel import select

from ..agent import research_runtime as runtime
from ..agent.config import SettingsUpdate, get_settings, list_channels, save_channel
from ..agent.providers import ModelError, ModelSession
from ..agent.research_config import ResearchModel, is_official_deepseek, read_model_config, resolve_model, save_model_config
from ..agent.research_tools import read_tool
from ..db import get_session
from ..models import AccountWork, AppSetting, ContentRecord, DouyinAccount, ResearchItem, ResearchRun, Topic, TopicWork
from ..services.benchmark_preparation import preparation_status
from ..services.contents import local_video_url
from ..services.research_data import POSITIONING, dump, epoch, iso, own_work_rows, positioning

router = APIRouter(prefix="/api", tags=["选题与复盘"])


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PositioningIn(Body):
    version: int = Field(ge=0)
    markdown: str = Field(max_length=30_000)


class ResearchKeyIn(Body):
    channel_id: str
    api_key: str


class RunIn(Body):
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    brief: str = Field(default="", max_length=4000)


class ReviewIn(Body):
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    work_ids: list[int] = Field(default_factory=list, max_length=50)


class LinkIn(Body):
    work_id: int = Field(gt=0)


def _not_found():
    return HTTPException(404, "未找到该研究任务或作品")


@router.get("/research/model")
def research_model():
    route = read_model_config()
    channels = [{key: channel[key] for key in ("id", "display_name", "provider", "model", "models")}
                for channel in list_channels()["channels"] if channel["base_url"]]
    status = {"uses_deepseek_key": False, "key_set": False, "error": "请在设置中选择选题模型"}
    if route:
        try:
            cfg = resolve_model(route, require_credentials=False)
            deepseek = is_official_deepseek(cfg)
            status = {"uses_deepseek_key": deepseek, "key_set": bool(cfg.api_key),
                      "error": "DeepSeek 缺少 API Key" if deepseek and not cfg.api_key else ""}
        except ValidationError:
            status["error"] = "模型通道配置无法读取"
        except ValueError as exc:
            status["error"] = str(exc)
    return {"route": route, "channels": channels, **status}


@router.put("/research/model/key")
def set_research_key(body: ResearchKeyIn):
    route = read_model_config()
    if not route or route.channel_id != body.channel_id:
        raise HTTPException(409, "选题模型已更改，请刷新设置")
    try:
        cfg = get_settings(route.channel_id)
        if not is_official_deepseek(cfg):
            raise HTTPException(409, "当前通道请使用模型通道设置管理密钥")
        if not body.api_key.strip():
            raise HTTPException(422, "请填写 DeepSeek API Key")
        save_channel(SettingsUpdate(**{**cfg.model_dump(), "api_key": body.api_key}), route.channel_id)
    except ValueError:
        raise HTTPException(422, "密钥格式错误或通道不可用") from None
    return research_model()


@router.put("/research/model")
def set_research_model(body: ResearchModel):
    try:
        return save_model_config(body)
    except ValidationError:
        raise HTTPException(422, "模型通道配置无法读取，请在模型设置中重新保存") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/research/model/test")
async def test_research_model():
    route = read_model_config()
    if not route:
        raise HTTPException(409, "请先保存选题模型")
    try:
        cfg = resolve_model(route)
        model = ModelSession(cfg, "这是工具测试。先调用 probe 工具，再只返回 JSON 对象。"
                             "把工具返回的 value 放进 JSON 的 value 字段。", "开始测试工具。")
        tools = [{"name": "probe", "description": "读取测试值", "inputSchema":
                  {"type": "object", "properties": {}, "additionalProperties": False}}]
        first = await model.complete(tools)
        if len(first.calls) != 1 or first.calls[0].name != "probe" or first.calls[0].arguments:
            return {"ok": False, "detail": "模型未按指定参数调用测试工具"}
        model.add_results([(first.calls[0], {"value": "creatorhub-research-ok"})])
        second = await model.complete([])
        if json.loads(second.text) == {"value": "creatorhub-research-ok"}:
            return {"ok": True, "detail": "流式响应、工具往返和 JSON 输出通过"}
        return {"ok": False, "detail": "模型未按约定回传工具结果"}
    except ModelError as exc:
        return {"ok": False, "detail": str(exc)}
    except (KeyError, json.JSONDecodeError):
        return {"ok": False, "detail": "请检查渠道配置或模型输出的 JSON 格式"}
    except ValidationError:
        return {"ok": False, "detail": "模型通道配置无法读取"}
    except ValueError as exc:
        return {"ok": False, "detail": str(exc)}


@router.get("/me/positioning")
def read_positioning():
    with get_session() as session:
        return positioning(session)


@router.put("/me/positioning")
def save_positioning(body: PositioningIn):
    with get_session() as session:
        # 单实例下在读版本前取得写锁，避免两个页面同时覆盖同一个版本。
        session.execute(text("BEGIN IMMEDIATE"))
        previous = positioning(session)
        if body.version != previous["version"]:
            raise HTTPException(409, "账号定位已更新，请刷新后再保存")
        result = {"version": previous["version"] + 1, "markdown": body.markdown}
        row = session.get(AppSetting, POSITIONING) or AppSetting(key=POSITIONING)
        row.value = dump(result)
        session.add(row)
        session.commit()
        return result


@router.get("/research/materials")
def research_material_status():
    return preparation_status()


@router.post("/topic-runs", status_code=202)
async def create_run(body: RunIn):
    try:
        run = runtime.start(body.request_id, brief=body.brief)
    except (ValidationError, OSError):
        raise HTTPException(409, "模型通道或技能文件无法读取，请检查服务配置") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if run["status"] == "queued":
        runtime.dispatch(run["run_id"])
    return run


@router.get("/topic-runs")
def list_runs(kind: str = Query("selection", pattern="^(selection|review)$"),
              topic_id: int | None = None, limit: int = Query(20, ge=1, le=100)):
    with get_session() as session:
        query = select(ResearchRun).where(ResearchRun.kind == kind)
        if topic_id is not None:
            query = query.where(ResearchRun.topic_id == topic_id)
        return [runtime.public_run(row, detail=False) for row in session.exec(
            query.order_by(ResearchRun.cutoff_at.desc()).limit(limit))]


@router.get("/topic-runs/{run_id}")
def run_detail(run_id: str):
    try:
        run = runtime.get_run(run_id)
    except KeyError:
        raise _not_found() from None
    if run["kind"] == "selection" and run["result"]:
        result = run["result"]
        candidates = result.get("candidates") or []
        with get_session() as session:
            run["reference_videos"] = _reference_videos(
                session, run_id, candidates, markdown="" if candidates else result["markdown"],
            )
    return run


@router.get("/topic-runs/{run_id}/items/{ref}")
def get_item(run_id: str, ref: str, part: int = Query(1, ge=1)):
    try:
        return read_tool("get_research_item", {"run_id": run_id, "ref": ref, "part": part})
    except ValueError:
        raise _not_found() from None


@router.get("/topic-runs/{run_id}/references/{ref}/transcript")
def reference_transcript(run_id: str, ref: str):
    """浏览器按需读取完整逐字稿，研究工具继续使用其已有分页。"""
    with get_session() as session:
        item = session.get(ResearchItem, (run_id, ref))
        if not item or item.kind != "benchmark":
            raise _not_found()
        return {"text": json.loads(item.payload_json)["text"]}


@router.post("/topic-runs/{run_id}/resume", status_code=202)
async def resume_run(run_id: str):
    try:
        return runtime.resume(run_id)
    except KeyError:
        raise _not_found() from None
    except (ValidationError, OSError):
        raise HTTPException(409, "原模型通道或技能文件无法读取，请检查服务配置") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/topic-runs/{run_id}/cancel")
async def cancel_run(run_id: str):
    try:
        return runtime.cancel(run_id)
    except KeyError:
        raise _not_found() from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


def _reference_videos(session, run_id, candidates, *, markdown=""):
    refs = dict.fromkeys(entry["ref"] for candidate in candidates for entry in candidate.get("support", []))
    if not refs and not markdown:
        return {}
    query = select(ResearchItem).where(ResearchItem.run_id == run_id, ResearchItem.kind == "benchmark")
    if refs:
        query = query.where(ResearchItem.ref.in_(refs))
    metadata = {}
    tokens = set(re.findall(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?", markdown))
    for item in session.exec(query.order_by(ResearchItem.ref)):
        meta = json.loads(item.payload_json)["metadata"]
        if markdown:
            # 只匹配本轮的原样视频 ID 或来源地址，正文仍原样展示。
            url = meta.get("source_url")
            if meta.get("video_id") not in tokens and not (url and url in markdown):
                continue
        metadata[item.ref] = meta
    content_ids = {meta["content_id"] for meta in metadata.values() if meta.get("content_id")}
    records = {row.id: row for row in session.exec(select(ContentRecord).where(ContentRecord.id.in_(content_ids)))}
    videos = {}
    for ref, meta in metadata.items():
        record = records.get(meta.get("content_id"))
        # 历史选题按作品身份核对，避免记录删除后编号复用时指到别的视频。
        same_work = record and meta.get("video_id") == f"{record.platform}/{record.aweme_id}"
        title = meta.get("title") or meta.get("body") or meta.get("author") or meta.get("video_id") or ref
        videos[ref] = {"title": title.splitlines()[0], "author": meta.get("author") or "",
                       "local_video": local_video_url(record) if same_work else None}
    return videos


def _topic_row(session, row):
    work_ids = session.exec(select(TopicWork.work_id).where(TopicWork.topic_id == row.id)).all()
    candidate = json.loads(row.snapshot_json)["candidate"]
    return {"id": row.id, "run_id": row.run_id, "candidate_index": row.candidate_index,
            "state": row.state, "reason": row.reason, "created_at": iso(row.created_at),
            "candidate": candidate, "work_ids": list(work_ids),
            "reference_videos": _reference_videos(session, row.run_id, [candidate])}


@router.get("/topics")
def get_topics():
    with get_session() as session:
        return [_topic_row(session, row) for row in session.exec(select(Topic).order_by(Topic.id.desc()))]


@router.get("/research/works")
def research_works(page: int = Query(1, ge=1), q: str = Query("", max_length=120)):
    with get_session() as session:
        query = select(AccountWork, DouyinAccount).join(DouyinAccount,
            (AccountWork.account_id == DouyinAccount.id) & (AccountWork.platform == DouyinAccount.platform)
        ).where(AccountWork.create_time > 0, AccountWork.item_id != "", AccountWork.fetched_at.is_not(None))
        if q.strip():
            query = query.where(AccountWork.desc.contains(q.strip(), autoescape=True))
        size = 12
        rows = session.exec(query.order_by(AccountWork.create_time.desc(), AccountWork.id.desc())
                            .offset((page - 1) * size).limit(size + 1)).all()
        return {"items": [
            {"id": work.id, "body": work.desc, "platform": work.platform, "author": account.nickname,
             "published_at": epoch(work.create_time)}
            for work, account in rows[:size]
        ], "has_next": len(rows) > size}


@router.post("/topics/{topic_id}/works")
def link_work(topic_id: int, body: LinkIn):
    with get_session() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        topic = session.get(Topic, topic_id)
        if not topic or topic.state != "adopted" or not own_work_rows(session, [body.work_id]):
            raise _not_found()
        current = session.get(TopicWork, body.work_id)
        if current and current.topic_id != topic_id:
            raise HTTPException(409, "这条作品已关联另一项选题")
        if not current:
            session.add(TopicWork(topic_id=topic_id, work_id=body.work_id))
            session.commit()
        return _topic_row(session, topic)


@router.post("/topics/{topic_id}/reviews", status_code=202)
async def create_review(topic_id: int, body: ReviewIn):
    try:
        run = runtime.start(body.request_id, topic_id=topic_id, work_ids=body.work_ids)
    except (ValidationError, OSError):
        raise HTTPException(409, "模型通道或技能文件无法读取，请检查服务配置") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if run["status"] == "queued":
        runtime.dispatch(run["run_id"])
    return run
