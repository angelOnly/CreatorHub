"""作品上传、多平台定时/立即发布任务创建与队列管理接口。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
import asyncio
import json
import uuid as _uuid

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field as PydanticField
from sqlalchemy import func
from sqlmodel import select

from app import runtime as app_runtime
from app.db import get_session
from app.models import DouyinAccount, PublishTask, StudioPublishBatch
from app.platforms.bilibili import VIDEO_MANAGE_URL as BILI_MANAGE_URL
from app.platforms.facebook import validate_facebook_publish_files
from app.platforms.kuaishou import MANAGE_URL as KS_MANAGE_URL
from app.platforms.rednote import weighted_truncate
from app.platforms.twitter import validate_twitter_publish_files
from app.platforms.youtube import validate_youtube_publish_files
from app.platforms.xhs import has_creator_cookies
from app.platforms.articles import ARTICLE_PLATFORMS
from app.platforms.articles.sohu_draft import sohu_block_parts, validate_sohu_draft
from app.platforms.articles.qq_draft import validate_qq_draft
from app.platforms.wechat_mp.publish import validate_wechat_article
from app.progress_hub import progress_hub, run_in_io_pool
from app.scheduling import utc_iso
from app.services import login_sessions as login_sessions_service
from app.services import metadata as metadata_service
from app.submissions import submit_once

router = APIRouter()


class WechatOptions(BaseModel):
    author: str = ""
    digest: str = PydanticField(default="", max_length=120)
    ai_generated: bool = False


class SohuBodyBlock(BaseModel):
    kind: Literal["text", "image"]
    text: str = ""
    path: str = ""


class SohuOptions(BaseModel):
    digest: str = PydanticField(default="", max_length=120)
    attribute: str = ""
    statement: str = ""
    login_only: bool | None = None
    reference_url: str = ""
    body_blocks: list[SohuBodyBlock] = PydanticField(default_factory=list)


class QQOptions(BaseModel):
    declaration: str = ""


# ─────────── 发布(创作平台)+ 跨平台转发 ───────────
UPLOAD_DIR = Path("./data/uploads")


def _write_chunk(handle, data: bytes) -> None:
    handle.write(data)


@router.post("/api/publish/upload")
async def publish_upload(files: list[UploadFile] = File(...)):
    """上传图集/视频文件(异步流式写盘，不阻塞事件循环),返回本地路径列表。"""
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    saved = []
    for f in files:
        ext = Path(f.filename or "").suffix or ".bin"
        name = f"{_uuid.uuid4().hex}{ext}"
        dest = UPLOAD_DIR / name
        with open(dest, "wb") as out:
            while chunk := await f.read(1 << 20):
                await run_in_io_pool(_write_chunk, out, chunk)
        saved.append({"path": str(dest), "name": f.filename})
    return {"files": saved}


class PublishIn(BaseModel):
    account_id: int
    media_type: str = "images"            # images | video | article
    title: str = ""
    desc: str = ""                        # 公众号文章为 HTML 正文，其余平台保持原有含义
    topics: str = ""
    location: str = ""                    # 视频号:位置 POI(可选)
    media_paths: list[str] = []
    cover_path: str = ""                  # 可选自定义封面本地图片路径
    publish_action: str = "publish"       # publish(直接发布) | draft(暂存到平台草稿箱)
    save_as_draft: bool = False           # True=先存为 CreatorHub 本地草稿(不自动入队执行)
    visibility: str = "public"            # 抖音:public | friends | private
    allow_save: bool = True               # 抖音:是否允许他人保存
    allow_comment: bool = True             # TikTok / B站:允许评论
    allow_duet: bool = True                # TikTok:允许 Duet
    allow_stitch: bool = True              # TikTok:允许 Stitch
    bili_options: dict[str, Any] = PydanticField(default_factory=dict)  # B站投稿扩展参数
    ig_options: dict[str, Any] = PydanticField(default_factory=dict)    # Instagram 发布扩展参数(post_kind/share_to_feed 等)
    tw_options: dict[str, Any] = PydanticField(default_factory=dict)    # Twitter 发布扩展参数(reply_permission/first_comment/long_text 等)
    fb_options: dict[str, Any] = PydanticField(default_factory=dict)    # Facebook 发布扩展参数(target_type/page_id/group_url/privacy/first_comment 等)
    yt_options: dict[str, Any] = PydanticField(default_factory=dict)    # YouTube Studio 发布扩展参数(channel_name/post_kind/visibility/made_for_kids/tags/playlists/thumbnail_path/premiere/first_comment 等)
    wechat_options: WechatOptions = PydanticField(default_factory=WechatOptions)
    sohu_options: SohuOptions = PydanticField(default_factory=SohuOptions)
    qq_options: QQOptions = PydanticField(default_factory=QQOptions)
    scheduled_at: str | None = None       # ISO 带偏移；无偏移按账号时区，空=尽快发


class PublishUpdate(BaseModel):
    account_id: int | None = None
    media_type: str | None = None
    media_paths: list[str] | None = None
    cover_path: str | None = None
    publish_action: str | None = None
    keep_draft: bool | None = None        # True=保存为/保持 CreatorHub 本地草稿；False/None=入队(pending)
    title: str | None = None
    desc: str | None = None
    topics: str | None = None
    location: str | None = None
    visibility: str | None = None
    allow_save: bool | None = None
    allow_comment: bool | None = None
    allow_duet: bool | None = None
    allow_stitch: bool | None = None
    bili_options: dict[str, Any] | None = None
    ig_options: dict[str, Any] | None = None
    tw_options: dict[str, Any] | None = None
    fb_options: dict[str, Any] | None = None
    yt_options: dict[str, Any] | None = None
    wechat_options: WechatOptions | None = None
    sohu_options: SohuOptions | None = None
    qq_options: QQOptions | None = None
    scheduled_at: str | None = None


_COVER_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})


def _norm_publish_action(raw: str | None) -> str:
    val = str(raw or "publish").strip().lower()
    if val not in ("publish", "draft"):
        raise HTTPException(422, "publish_action 须为 publish（正式发布）或 draft（暂存到平台草稿箱）")
    return val


def _validate_wechat_action(platform: str, action: str, topics: str) -> None:
    if platform != "wechat_mp":
        return
    if action != "draft":
        raise HTTPException(422, "公众号当前只支持保存到平台草稿箱")
    if topics:
        raise HTTPException(422, "公众号话题尚未验证，请先移除")


def _validate_sohu_submission(platform, action, title, desc, paths, cover_path, topics, sohu_options):
    if platform != "sohu":
        return
    if action != "draft":
        raise HTTPException(422, "搜狐号当前只支持保存到平台草稿箱，不支持发布")
    try:
        validate_sohu_draft(title, desc, paths, cover_path=cover_path, topics=topics,
                            sohu_options=sohu_options)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _sohu_parts(options):
    try:
        return sohu_block_parts(options)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _validate_qq_submission(platform, action, title, desc, paths, cover_path, topics, qq_options):
    if platform != "qq_content":
        return
    if action != "draft":
        raise HTTPException(422, "企鹅号当前只支持保存到平台草稿箱，不支持发布")
    try:
        validate_qq_draft(title, desc, paths, cover_path=cover_path, topics=topics,
                          qq_options=qq_options)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _validate_cover_path(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    path = Path(text).expanduser()
    if not path.is_file():
        raise HTTPException(422, f"自定义封面文件不存在: {text}")
    try:
        if path.stat().st_size <= 0:
            raise HTTPException(422, f"自定义封面文件为空: {path.name}")
    except OSError as exc:
        raise HTTPException(400, f"无法读取自定义封面文件: {path.name}") from exc
    if path.suffix.lower() not in _COVER_EXTS:
        raise HTTPException(422, f"自定义封面仅支持 JPG / PNG / WEBP 图片格式: {path.suffix or path.name}")
    return str(path)


def _resolve_task_cover_path(
    platform: str,
    cover_path: str | None,
    bili_options: dict[str, Any] | None = None,
    yt_options: dict[str, Any] | None = None,
) -> str:
    candidate = str(cover_path or "").strip()
    if not candidate and platform == "youtube" and isinstance(yt_options, dict):
        candidate = str(yt_options.get("thumbnail_path") or "").strip()
    if not candidate and platform == "bilibili" and isinstance(bili_options, dict):
        candidate = str(bili_options.get("cover") or "").strip()
    return _validate_cover_path(candidate)


def _validate_publish_media_for_platform(
    platform: str,
    media_type: str,
    media_paths: list[str],
    *,
    title: str = "",
    desc: str = "",
    allow_empty_for_draft: bool = False,
) -> list[str]:
    clean_raw = [p for p in (media_paths or []) if str(p or "").strip()]
    if platform == "wechat_mp":
        if media_type != "article":
            raise HTTPException(422, "公众号当前仅支持文章草稿")
        try:
            validate_wechat_article(title, desc, clean_raw, allow_incomplete=allow_empty_for_draft)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return []
    if platform in ARTICLE_PLATFORMS:
        if media_type != "article":
            raise HTTPException(422, "该平台当前仅支持文章类型")
        if not allow_empty_for_draft and (not title.strip() or not desc.strip()):
            raise HTTPException(422, "文章标题和正文均不能为空")
        if not allow_empty_for_draft and platform == 'toutiao' and len(title.strip()) < 2:
            raise HTTPException(422, "今日头条文章标题至少需要 2 字")
        cap = 30 if platform == 'toutiao' else 72 if platform == 'sohu' else 64
        if len(title.strip()) > cap:
            raise HTTPException(422, f"文章标题不能超过 {cap} 字")
        for raw in clean_raw:
            path = Path(raw)
            allowed = {".jpg", ".jpeg", ".png", ".gif"} if platform == "sohu" else _COVER_EXTS
            if not path.is_file() or path.stat().st_size <= 0 or path.suffix.lower() not in allowed:
                raise HTTPException(422, f"正文图片不可用: {path.name}")
        return clean_raw
    if media_type == "article":
        raise HTTPException(422, "该平台不支持文章类型")
    if allow_empty_for_draft and not clean_raw:
        return []
    if platform in ("xhs", "rednote"):
        from app.platforms.xhs.media import validate_publish_files
        try:
            return validate_publish_files(media_type, clean_raw)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    paths = _validate_non_xhs_publish_files(platform, media_type, clean_raw)
    if platform == "weibo" and not paths and not (title.strip() or desc.strip()):
        raise HTTPException(400, "微博纯文字发布请填写正文或标题")
    if platform == "twitter" and not paths and not (title.strip() or desc.strip()):
        raise HTTPException(400, "Twitter 纯文本发布请至少填写推文内容，或上传 1~4 张图片 / 1 个视频")
    if platform == "facebook" and not paths and not (title.strip() or desc.strip()):
        raise HTTPException(400, "Facebook 纯文本发布请至少填写正文内容，或上传 1~20 张图片 / 1 个视频")
    return paths


def _publish_dict(t: PublishTask) -> dict:
    result_url = t.result_url or ""
    if t.platform == "kuaishou" and t.status == "done":
        try:
            result_path = urlsplit(result_url).path.lower()
        except (TypeError, ValueError):
            result_path = ""
        # 旧任务把发布表单地址存成结果地址；列表输出时即时修正，历史记录
        # 无需重新发布即可打开真正的作品管理页。
        if not result_url or "/article/publish/" in result_path:
            result_url = KS_MANAGE_URL
    elif t.platform == "bilibili" and t.status == "done" and not result_url:
        result_url = BILI_MANAGE_URL
    try:
        bili_opts = json.loads(getattr(t, "bili_options_json", "{}") or "{}")
    except Exception:
        bili_opts = {}
    try:
        ig_opts = json.loads(getattr(t, "ig_options_json", "{}") or "{}")
    except Exception:
        ig_opts = {}
    try:
        tw_opts = json.loads(getattr(t, "tw_options_json", "{}") or "{}")
    except Exception:
        tw_opts = {}
    try:
        fb_opts = json.loads(getattr(t, "fb_options_json", "{}") or "{}")
    except Exception:
        fb_opts = {}
    try:
        yt_opts = json.loads(getattr(t, "yt_options_json", "{}") or "{}")
    except Exception:
        yt_opts = {}
    try:
        wechat_opts = json.loads(getattr(t, "wechat_options_json", "{}") or "{}")
    except Exception:
        wechat_opts = {}
    try:
        sohu_opts = json.loads(getattr(t, "sohu_options_json", "{}") or "{}")
    except Exception:
        sohu_opts = {}
    try:
        qq_opts = json.loads(getattr(t, "qq_options_json", "{}") or "{}")
    except Exception:
        qq_opts = {}
    cover_path = str(getattr(t, "cover_path", "") or "").strip()
    if not cover_path and t.platform == "youtube" and isinstance(yt_opts, dict):
        cover_path = str(yt_opts.get("thumbnail_path") or "").strip()
    elif not cover_path and t.platform == "bilibili" and isinstance(bili_opts, dict):
        cover_path = str(bili_opts.get("cover") or "").strip()
    publish_action = str(getattr(t, "publish_action", "publish") or "publish").strip().lower()
    if publish_action not in ("publish", "draft"):
        publish_action = "publish"
    has_cover = bool(cover_path and Path(cover_path).is_file())
    return {
        "id": t.id, "platform": t.platform, "account_id": t.account_id,
        "batch_id": t.batch_id,
        "media_type": t.media_type, "title": t.title, "desc": t.desc,
        "topics": t.topics, "location": t.location,
        "cover_path": cover_path,
        "has_cover": has_cover,
        "cover_name": Path(cover_path).name if cover_path else "",
        "cover_url": f"/api/publish/{t.id}/cover" if (has_cover and t.id is not None) else "",
        "publish_action": publish_action,
        "status": t.status, "result_url": result_url,
        "visibility": t.visibility, "allow_save": t.allow_save,
        "allow_comment": t.allow_comment, "allow_duet": t.allow_duet,
        "allow_stitch": t.allow_stitch,
        "bili_options": bili_opts if isinstance(bili_opts, dict) else {},
        "ig_options": ig_opts if isinstance(ig_opts, dict) else {},
        "tw_options": tw_opts if isinstance(tw_opts, dict) else {},
        "fb_options": fb_opts if isinstance(fb_opts, dict) else {},
        "yt_options": yt_opts if isinstance(yt_opts, dict) else {},
        "wechat_options": wechat_opts if isinstance(wechat_opts, dict) else {},
        "sohu_options": sohu_opts if isinstance(sohu_opts, dict) else {},
        "qq_options": qq_opts if isinstance(qq_opts, dict) else {},
        "error": "" if t.status == "publishing" else t.error,
        "live_stage": app_runtime.engine.get_publish_stage(t.id) if (t.status == "publishing" and app_runtime.engine and hasattr(app_runtime.engine, "get_publish_stage")) else "",
        "media_count": len(json.loads(t.media_json or "[]")),
        "source_platform": t.source_platform, "source_content_id": t.source_content_id,
        "scheduled_at": (utc_iso(t.scheduled_at) if t.scheduled_at_is_utc
                         else t.scheduled_at.isoformat() if t.scheduled_at else None),
        "schedule_needs_confirmation": bool(t.scheduled_at and not t.scheduled_at_is_utc),
        "next_allowed_at": utc_iso(t.next_allowed_at),
        "blocked_reason": t.blocked_reason,
        "blocked_signal": getattr(t, "blocked_signal", "") or "",
        "created_at": utc_iso(t.created_at),
        "done_at": utc_iso(t.done_at),
    }


@router.get("/api/publish/{tid}/cover")
async def get_publish_cover(tid: int):
    """返回指定发布任务的自定义封面本地图片（仅限数据库记录路径）。"""
    with get_session() as s:
        t = s.get(PublishTask, tid)
        if not t:
            raise HTTPException(404, "发布任务不存在")
        raw = str(getattr(t, "cover_path", "") or "").strip()
        if not raw and t.platform == "youtube":
            try:
                raw = str((json.loads(t.yt_options_json or "{}") or {}).get("thumbnail_path") or "").strip()
            except Exception:
                raw = ""
        elif not raw and t.platform == "bilibili":
            try:
                raw = str((json.loads(t.bili_options_json or "{}") or {}).get("cover") or "").strip()
            except Exception:
                raw = ""
    if not raw:
        raise HTTPException(404, "该任务未设置自定义封面")
    p = Path(raw).expanduser()
    if not p.is_file() or p.suffix.lower() not in _COVER_EXTS:
        raise HTTPException(404, "自定义封面文件不存在")
    return FileResponse(p, filename=p.name, content_disposition_type="inline")


@router.get("/api/publish/{tid}/media/{index}")
async def get_sohu_publish_media(tid: int, index: int):
    """预览任务中已保存的搜狐正文图片。"""
    with get_session() as s:
        task = s.get(PublishTask, tid)
        if not task or task.platform != "sohu":
            raise HTTPException(404, "搜狐草稿不存在")
        try:
            paths = json.loads(task.media_json or "[]")
        except (TypeError, ValueError):
            paths = []
    if not isinstance(paths, list) or not 0 <= index < len(paths):
        raise HTTPException(404, "正文图片不存在")
    path = Path(paths[index]).expanduser()
    if not path.is_file() or path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".gif"}:
        raise HTTPException(404, "正文图片不可用")
    return FileResponse(path, filename=path.name, content_disposition_type="inline")


@router.get("/api/publish")
def list_publish(platform: str | None = None, draft_id: str | None = None):
    with get_session() as s:
        q = select(PublishTask).where(PublishTask.archived == False)  # noqa: E712
        if draft_id:
            q = q.join(StudioPublishBatch, StudioPublishBatch.id == PublishTask.batch_id).where(
                StudioPublishBatch.draft_id == draft_id)
        if platform:
            q = q.where(PublishTask.platform == platform)
        rows = s.exec(q.order_by(PublishTask.id.desc())).all()
        return [_publish_dict(t) for t in rows]


def _publish_title_cap(platform: str) -> int:
    return {"wechat_mp": 64, "toutiao": 30, "sohu": 72, "qq_content": 64, "weibo": 2000, "douyin": 30, "shipinhao": 16, "bilibili": 80, "instagram": 2200, "twitter": 4000, "facebook": 5000, "youtube": 100}.get(str(platform or "").lower(), 20)


def _validate_non_xhs_publish_files(platform: str, media_type: str,
                                    media_paths: list[str]) -> list[str]:
    paths: list[str] = []
    for raw in media_paths:
        path = Path(raw)
        if path.is_file():
            try:
                if path.stat().st_size <= 0:
                    raise HTTPException(422, f"媒体文件为空，无法发布: {path.name}")
            except OSError as exc:
                raise HTTPException(400, f"无法读取媒体文件: {path.name}") from exc
            paths.append(raw)
    if platform == "weibo":
        if media_paths:
            raise HTTPException(422, "微博图片和视频发布尚未完成验证，请先使用纯文字")
        return []
    if platform == "twitter":
        checked, tw_err = validate_twitter_publish_files(media_type, paths)
        if tw_err:
            raise HTTPException(422, tw_err)
        return [str(p) for p in checked]
    if platform == "facebook":
        checked, fb_err = validate_facebook_publish_files(media_type, paths)
        if fb_err:
            raise HTTPException(422, fb_err)
        return [str(p) for p in checked]
    if platform == "youtube":
        checked, yt_thumb, yt_err = validate_youtube_publish_files(media_type, paths)
        if yt_err:
            raise HTTPException(422, yt_err)
        out_paths = [str(p) for p in checked]
        if yt_thumb is not None:
            out_paths.append(str(yt_thumb))
        return out_paths
    if not paths:
        raise HTTPException(400, "没有可用的媒体文件,请先上传")
    if platform == "tiktok" and media_type != "video":
        raise HTTPException(422, "TikTok 网页发布当前仅支持视频")
    if platform == "instagram":
        if len(paths) > 10:
            raise HTTPException(422, "Instagram 单次发布最多支持 10 个媒体文件")
        return paths
    if media_type == "video" and not (
        len(paths) == 1 or (platform == "bilibili" and len(paths) == 2)
    ):
        label = "TikTok" if platform == "tiktok" else "视频发布"
        raise HTTPException(422, f"{label} 每个发布任务须选择一个视频")
    if media_type == "images" and len(paths) > 18:
        raise HTTPException(422, "单次图文发布最多支持 18 张图片")
    return paths


def build_publish_task(s, body: PublishIn) -> PublishTask:
    """构造已校验的单账号任务，由调用方决定事务和入队时刻。"""
    if body.media_type not in ("images", "video", "article"):
        raise HTTPException(400, "media_type 须为 images、video 或 article")
    acc = s.get(DouyinAccount, body.account_id)
    if not acc or acc.platform not in (
            "xhs", "rednote", "kuaishou", "douyin", "shipinhao", "tiktok", "bilibili", "instagram", "twitter", "facebook", "youtube", "weibo", "wechat_mp", *ARTICLE_PLATFORMS):
        raise HTTPException(
            400, "请选择一个已登录的抖音 / 小红书 / 海外小红书 / 快手 / 视频号 / TikTok / 哔哩哔哩 / Instagram / Twitter / Facebook / YouTube 账号")
    if acc.platform == "toutiao" and body.topics.strip() and not body.save_as_draft:
        raise HTTPException(422, "今日头条文章话题尚未验证，请先移除话题")
    if str(acc.account_role or "hybrid").strip().lower() == "crawler":
        raise HTTPException(
            400,
            "该账号角色设为「仅采集号 (crawler)」，已物理禁止执行作品发布以隔离主号风控；请改选「发布主号 (publish)」或「混合号 (hybrid)」",
        )
    publish_action = _norm_publish_action(body.publish_action)
    _validate_wechat_action(acc.platform, publish_action, body.topics)
    if acc.platform == "toutiao" and publish_action == "draft" and not body.save_as_draft:
        raise HTTPException(422, "文章平台草稿箱尚未验证，请使用本地草稿或直接发布")
    if acc.platform == "weibo" and publish_action == "draft":
        raise HTTPException(422, "微博暂不支持平台草稿箱，请选择本地草稿")
    save_as_draft = bool(body.save_as_draft)
    bili_opts = dict(body.bili_options or {})
    yt_opts = dict(body.yt_options or {})
    sohu_opts = body.sohu_options.model_dump()
    task_desc, task_media = body.desc, body.media_paths
    if acc.platform == "sohu":
        task_desc, task_media = _sohu_parts(sohu_opts)
        if body.desc and body.desc != task_desc:
            raise HTTPException(422, "搜狐正文须与正文块一致")
        if body.media_paths and body.media_paths != task_media:
            raise HTTPException(422, "搜狐图片须与正文块一致")
    cover_path = _resolve_task_cover_path(
        acc.platform, body.cover_path, bili_opts, yt_opts
    )
    if cover_path:
        if acc.platform == "youtube":
            yt_opts["thumbnail_path"] = cover_path
        elif acc.platform == "bilibili":
            bili_opts["cover"] = cover_path

    paths = _validate_publish_media_for_platform(
        acc.platform,
        body.media_type,
        task_media,
        title=body.title,
        desc=task_desc,
        allow_empty_for_draft=save_as_draft,
    )
    if not save_as_draft:
        _validate_sohu_submission(acc.platform, publish_action, body.title, task_desc,
                                  paths, cover_path, body.topics, sohu_opts)
        _validate_qq_submission(acc.platform, publish_action, body.title, body.desc,
                                paths, cover_path, body.topics, body.qq_options.model_dump())
    if save_as_draft and not paths and not (body.title.strip() or task_desc.strip() or cover_path):
        raise HTTPException(400, "暂存本地草稿请至少填写标题/正文，或上传媒体/封面文件")
    pname = {"weibo": "微博", "kuaishou": "快手", "douyin": "抖音",
             "shipinhao": "视频号", "tiktok": "TikTok",
             "bilibili": "哔哩哔哩", "rednote": "海外小红书", "instagram": "Instagram",
             "twitter": "Twitter", "facebook": "Facebook", "youtube": "YouTube",
             "wechat_mp": "微信公众号", "toutiao": "今日头条", "sohu": "搜狐号", "qq_content": "企鹅号"}.get(
                 acc.platform, "小红书")
    if acc.platform == "rednote":
        if not (acc.creator_storage_state or acc.storage_state):
            raise HTTPException(400, f"该{pname}账号不可发布:请先在账号页完成登录")
    elif acc.platform in ("kuaishou", "douyin", "shipinhao", "tiktok", "bilibili", "instagram", "twitter", "facebook", "youtube", "weibo", "wechat_mp", *ARTICLE_PLATFORMS):
        if not (acc.creator_storage_state or acc.storage_state or acc.cookie):
            raise HTTPException(400, f"该{pname}账号不可发布:请先在账号页完成登录")
    elif not (acc.creator_storage_state or has_creator_cookies(acc.storage_state)):
        raise HTTPException(400, "该账号不可发布:请对该号完成「小红书扫码登录」或「创作者登录」")
    allowed_vis = ("public", "friends", "unlisted", "private") if acc.platform == "youtube" else ("public", "friends", "private")
    if acc.platform == "weibo" and body.visibility not in allowed_vis:
        raise HTTPException(422, "微博可见范围无效")
    vis = body.visibility if body.visibility in allowed_vis else "public"
    title_cap = _publish_title_cap(acc.platform)
    norm_title = (
        weighted_truncate(body.title.strip(), 20)
        if acc.platform == "rednote"
        else body.title.strip()[:title_cap]
    )
    t = PublishTask(
        platform=acc.platform, account_id=body.account_id, media_type=body.media_type,
        title=norm_title, desc=task_desc, topics=body.topics,
        location=(body.location or "").strip()[:60],
        cover_path=cover_path,
        publish_action=publish_action,
        status="draft" if save_as_draft else "pending",
        visibility=vis, allow_save=bool(body.allow_save),
        allow_comment=bool(body.allow_comment),
        allow_duet=bool(body.allow_duet),
        allow_stitch=bool(body.allow_stitch),
        bili_options_json=json.dumps(bili_opts, ensure_ascii=False),
        ig_options_json=json.dumps(body.ig_options or {}, ensure_ascii=False),
        tw_options_json=json.dumps(body.tw_options or {}, ensure_ascii=False),
        fb_options_json=json.dumps(body.fb_options or {}, ensure_ascii=False),
        yt_options_json=json.dumps(yt_opts, ensure_ascii=False),
        wechat_options_json=json.dumps(body.wechat_options.model_dump(), ensure_ascii=False),
        sohu_options_json=json.dumps(sohu_opts, ensure_ascii=False),
        qq_options_json=json.dumps(body.qq_options.model_dump(), ensure_ascii=False),
        media_json=json.dumps(paths),
        scheduled_at=metadata_service._parse_when(body.scheduled_at, acc.timezone_id),
    )
    return t


@router.post("/api/publish")
async def add_publish(body: PublishIn, request: Request = None):
    with get_session() as s:
        def create():
            t = build_publish_task(s, body)
            s.add(t)
            s.flush()
            return _publish_dict(t)

        payload, _ = submit_once(s, request=request, scope="publish", body=body, create=create)
        return payload


@router.put("/api/publish/{tid}")
async def update_publish(tid: int, body: PublishUpdate):
    with get_session() as s:
        t = s.get(PublishTask, tid)
        if not t or t.archived:
            raise HTTPException(404)
        if t.status not in ("draft", "pending", "failed", "canceled"):
            raise HTTPException(400, f"任务状态为 {t.status},不可编辑")
        if t.scheduled_at and not t.scheduled_at_is_utc and "scheduled_at" not in body.model_fields_set:
            raise HTTPException(422, "请确认预约时间，或明确清空时间选择尽快发布")
        if body.account_id is not None:
            acc = s.get(DouyinAccount, body.account_id)
            if not acc or acc.platform != t.platform or acc.status != "active":
                raise HTTPException(400, "发布账号不存在、登录态失效或与任务平台不匹配")
            if str(acc.account_role or "hybrid").strip().lower() == "crawler":
                raise HTTPException(
                    400,
                    "该账号角色设为「仅采集号 (crawler)」，禁止绑定发布任务",
                )
            t.account_id = body.account_id
        if body.media_type is not None:
            if body.media_type not in ("images", "video", "article"):
                raise HTTPException(400, "media_type 须为 images、video 或 article")
            t.media_type = body.media_type
        if body.title is not None:
            if (t.platform in ARTICLE_PLATFORMS or t.platform == "wechat_mp") and len(body.title.strip()) > _publish_title_cap(t.platform):
                raise HTTPException(422, f"文章标题不能超过 {_publish_title_cap(t.platform)} 字")
            t.title = (
                weighted_truncate(body.title.strip(), 20)
                if t.platform == "rednote"
                else body.title.strip()[:_publish_title_cap(t.platform)]
            )
        if body.desc is not None:
            t.desc = body.desc
        if body.topics is not None:
            t.topics = body.topics.strip()
        if body.location is not None:
            t.location = body.location.strip()[:60]
        if body.publish_action is not None:
            t.publish_action = _norm_publish_action(body.publish_action)
        if body.visibility is not None:
            allowed_vis = ("public", "friends", "unlisted", "private") if t.platform == "youtube" else ("public", "friends", "private")
            if body.visibility not in allowed_vis:
                raise HTTPException(400, "可见范围无效")
            t.visibility = body.visibility
        if body.allow_save is not None:
            t.allow_save = body.allow_save
        if body.allow_comment is not None:
            t.allow_comment = body.allow_comment
        if body.allow_duet is not None:
            t.allow_duet = body.allow_duet
        if body.allow_stitch is not None:
            t.allow_stitch = body.allow_stitch
        if body.bili_options is not None:
            t.bili_options_json = json.dumps(body.bili_options, ensure_ascii=False)
        if body.ig_options is not None:
            t.ig_options_json = json.dumps(body.ig_options, ensure_ascii=False)
        if body.tw_options is not None:
            t.tw_options_json = json.dumps(body.tw_options, ensure_ascii=False)
        if body.fb_options is not None:
            t.fb_options_json = json.dumps(body.fb_options, ensure_ascii=False)
        if body.yt_options is not None:
            t.yt_options_json = json.dumps(body.yt_options, ensure_ascii=False)
        if body.wechat_options is not None:
            t.wechat_options_json = json.dumps(body.wechat_options.model_dump(), ensure_ascii=False)
        if body.sohu_options is not None:
            if t.platform == "sohu":
                try:
                    current_sohu = json.loads(t.sohu_options_json or "{}")
                except (TypeError, ValueError):
                    raise HTTPException(422, "搜狐草稿选项数据无效，请先检查本地草稿")
                if not isinstance(current_sohu, dict):
                    raise HTTPException(422, "搜狐草稿选项数据无效，请先检查本地草稿")
                if ("body_blocks" not in body.sohu_options.model_fields_set
                        and not current_sohu.get("body_blocks")
                        and (t.desc or (t.media_json and t.media_json != "[]"))):
                    raise HTTPException(422, "该搜狐任务使用旧正文格式，请保留原记录并新建正文块任务")
                updates = body.sohu_options.model_dump(exclude_unset=True)
                if "body_blocks" in updates:
                    updates["body_blocks"] = [block.model_dump() for block in body.sohu_options.body_blocks]
                current_sohu.update(updates)
                t.sohu_options_json = json.dumps(current_sohu, ensure_ascii=False)
            else:
                t.sohu_options_json = json.dumps(body.sohu_options.model_dump(), ensure_ascii=False)
        if body.qq_options is not None:
            t.qq_options_json = json.dumps(body.qq_options.model_dump(), ensure_ascii=False)
        if t.platform == "sohu":
            if body.sohu_options is not None:
                task_desc, task_media = _sohu_parts(json.loads(t.sohu_options_json or "{}"))
                if body.desc is not None and body.desc != task_desc:
                    raise HTTPException(422, "搜狐正文须与正文块一致")
                if body.media_paths is not None and body.media_paths != task_media:
                    raise HTTPException(422, "搜狐图片须与正文块一致")
                t.desc = task_desc
                t.media_json = json.dumps(task_media)
            elif body.desc is not None or body.media_paths is not None:
                raise HTTPException(422, "请使用搜狐正文块修改正文或图片")
        if "cover_path" in body.model_fields_set:
            new_cover = _validate_cover_path(body.cover_path)
            t.cover_path = new_cover
            if t.platform == "youtube":
                try:
                    cur_yt = json.loads(t.yt_options_json or "{}")
                except Exception:
                    cur_yt = {}
                if not isinstance(cur_yt, dict):
                    cur_yt = {}
                cur_yt["thumbnail_path"] = new_cover
                t.yt_options_json = json.dumps(cur_yt, ensure_ascii=False)
            elif t.platform == "bilibili":
                try:
                    cur_bili = json.loads(t.bili_options_json or "{}")
                except Exception:
                    cur_bili = {}
                if not isinstance(cur_bili, dict):
                    cur_bili = {}
                cur_bili["cover"] = new_cover
                t.bili_options_json = json.dumps(cur_bili, ensure_ascii=False)
        elif body.yt_options is not None and t.platform == "youtube" and "thumbnail_path" in body.yt_options:
            t.cover_path = _validate_cover_path(str(body.yt_options.get("thumbnail_path") or ""))
        elif body.bili_options is not None and t.platform == "bilibili" and "cover" in body.bili_options:
            t.cover_path = _validate_cover_path(str(body.bili_options.get("cover") or ""))

        want_draft = bool(body.keep_draft) if body.keep_draft is not None else False
        _validate_wechat_action(t.platform, t.publish_action, t.topics)
        if t.platform == "toutiao" and (t.topics or "").strip() and not want_draft:
            raise HTTPException(422, "今日头条文章话题尚未验证，请先移除话题")
        if t.platform == "toutiao" and t.publish_action == "draft" and not want_draft:
            raise HTTPException(422, "今日头条平台草稿箱尚未验证，请选择直接发布")
        if t.platform == "sohu" and body.sohu_options is not None and body.media_paths is None:
            _validate_publish_media_for_platform(
                t.platform, t.media_type, task_media, title=t.title, desc=t.desc,
                allow_empty_for_draft=want_draft,
            )
        if "media_paths" in body.model_fields_set and body.media_paths is not None:
            checked_paths = _validate_publish_media_for_platform(
                t.platform,
                t.media_type,
                body.media_paths,
                title=t.title,
                desc=t.desc,
                allow_empty_for_draft=want_draft,
            )
            t.media_json = json.dumps(checked_paths)
        elif not want_draft or t.platform == "wechat_mp":
            try:
                cur_paths = json.loads(t.media_json or "[]")
            except Exception:
                cur_paths = []
            _validate_publish_media_for_platform(
                t.platform,
                t.media_type,
                cur_paths if isinstance(cur_paths, list) else [],
                title=t.title,
                desc=t.desc,
                allow_empty_for_draft=want_draft,
            )
        if not want_draft and t.platform == "sohu":
            try:
                paths = json.loads(t.media_json or "[]")
                sohu_options = json.loads(t.sohu_options_json or "{}")
            except (TypeError, ValueError):
                raise HTTPException(422, "搜狐草稿附件或选项数据无效，请先检查本地草稿")
            _validate_sohu_submission(t.platform, t.publish_action, t.title, t.desc,
                                      paths, t.cover_path, t.topics, sohu_options)
        if not want_draft and t.platform == "qq_content":
            try:
                paths = json.loads(t.media_json or "[]")
                qq_options = json.loads(t.qq_options_json or "{}")
            except (TypeError, ValueError):
                raise HTTPException(422, "企鹅号草稿附件或声明数据无效，请先检查本地草稿")
            _validate_qq_submission(t.platform, t.publish_action, t.title, t.desc,
                                    paths, t.cover_path, t.topics, qq_options)

        if "scheduled_at" in body.model_fields_set:
            account = s.get(DouyinAccount, t.account_id) if t.account_id else None
            t.scheduled_at = metadata_service._parse_when(body.scheduled_at, account.timezone_id if account else "Asia/Shanghai")
            t.scheduled_at_is_utc = True

        if want_draft:
            t.status = "draft"
            t.error = ""
            t.blocked_reason = ""
            t.blocked_signal = ""
            t.next_allowed_at = None
        elif t.status in ("draft", "failed", "canceled"):
            t.status = "pending"
            t.error = ""
        s.add(t); s.commit(); s.refresh(t)
        out = _publish_dict(t)
    if want_draft or out.get("status") == "pending":
        progress_hub.remove(f"publish:{tid}")
    return out


@router.post("/api/publish/{tid}/enqueue")
async def enqueue_publish_draft(tid: int):
    """将本地草稿（或失败/取消任务）一键转为 pending 加入自动发布/推送队列。"""
    with get_session() as s:
        t = s.get(PublishTask, tid)
        if not t or t.archived:
            raise HTTPException(404, "发布任务不存在")
        if t.status not in ("draft", "failed", "canceled"):
            raise HTTPException(400, f"任务状态为 {t.status}，无法重新入队")
        _validate_wechat_action(t.platform, t.publish_action, t.topics)
        if t.platform == "toutiao" and (t.topics or "").strip():
            raise HTTPException(422, "今日头条文章话题尚未验证，请先移除话题")
        if t.platform == "toutiao" and t.publish_action == "draft":
            raise HTTPException(422, "今日头条平台草稿箱尚未验证，请选择直接发布")
        if t.scheduled_at and not t.scheduled_at_is_utc:
            raise HTTPException(422, "请先编辑并确认预约时区，再加入队列")
        try:
            cur_paths = json.loads(t.media_json or "[]")
        except Exception:
            cur_paths = []
        _validate_publish_media_for_platform(
            t.platform,
            t.media_type,
            cur_paths if isinstance(cur_paths, list) else [],
            title=t.title,
            desc=t.desc,
            allow_empty_for_draft=False,
        )
        _validate_sohu_submission(t.platform, t.publish_action, t.title, t.desc,
                                  cur_paths, t.cover_path, t.topics,
                                  json.loads(t.sohu_options_json or "{}") if t.platform == "sohu" else {})
        if t.platform == "qq_content":
            try:
                qq_options = json.loads(t.qq_options_json or "{}")
            except (TypeError, ValueError):
                raise HTTPException(422, "企鹅号草稿声明数据无效，请先检查本地草稿")
            _validate_qq_submission(t.platform, t.publish_action, t.title, t.desc,
                                    cur_paths, t.cover_path, t.topics, qq_options)
        t.status = "pending"
        t.error = ""
        t.blocked_reason = ""
        t.blocked_signal = ""
        t.next_allowed_at = None
        s.add(t); s.commit(); s.refresh(t)
        out = _publish_dict(t)
    progress_hub.remove(f"publish:{tid}")
    if app_runtime.engine and hasattr(app_runtime.engine, "nudge_publish_queue"):
        app_runtime.engine.nudge_publish_queue()
    return out


@router.post("/api/publish/{tid}/run-now")
async def run_publish(tid: int, close_open_browser: bool = False, async_mode: bool = False):
    if not app_runtime.engine:
        raise HTTPException(503, "引擎未就绪")
    with get_session() as s:
        t = s.get(PublishTask, tid)
        if not t or t.archived:
            return {"ok": False, "error": "任务不存在"}
        try:
            _validate_wechat_action(t.platform, t.publish_action, t.topics)
        except HTTPException as exc:
            return {"ok": False, "error": str(exc.detail)}
        if t.platform == "qq_content":
            try:
                paths = json.loads(t.media_json or "[]")
                qq_options = json.loads(t.qq_options_json or "{}")
                _validate_qq_submission(t.platform, t.publish_action, t.title, t.desc,
                                        paths, t.cover_path, t.topics, qq_options)
            except HTTPException as exc:
                return {"ok": False, "error": str(exc.detail)}
            except (TypeError, ValueError):
                return {"ok": False, "error": "企鹅号草稿附件或声明数据无效，请先检查本地草稿"}
        if t.platform == "sohu":
            try:
                paths = json.loads(t.media_json or "[]")
                sohu_options = json.loads(t.sohu_options_json or "{}")
                _validate_sohu_submission(t.platform, t.publish_action, t.title, t.desc,
                                          paths, t.cover_path, t.topics, sohu_options)
            except HTTPException as exc:
                return {"ok": False, "error": str(exc.detail)}
            except (TypeError, ValueError):
                return {"ok": False, "error": "搜狐草稿附件或选项数据无效，请先检查本地草稿"}
        if t.platform == "toutiao" and (t.topics or "").strip():
            return {"ok": False, "error": "今日头条文章话题尚未验证，请先移除话题"}
        if t.platform == "toutiao" and t.publish_action == "draft":
            return {"ok": False, "error": "今日头条平台草稿箱尚未验证，请选择直接发布"}
        if t.status == "draft":
            if t.scheduled_at and not t.scheduled_at_is_utc:
                return {"ok": False, "error": "请先编辑并确认预约时区，再执行发布"}
            try:
                cur_paths = json.loads(t.media_json or "[]")
                _validate_publish_media_for_platform(
                    t.platform,
                    t.media_type,
                    cur_paths if isinstance(cur_paths, list) else [],
                    title=t.title,
                    desc=t.desc,
                    allow_empty_for_draft=False,
                )
            except HTTPException as exc:
                return {"ok": False, "error": f"草稿内容未完善：{exc.detail}"}
            t.status = "pending"
            t.error = ""
            s.add(t); s.commit()
    if not async_mode:
        return await app_runtime.engine.publish_task(
            tid, close_open_browser=close_open_browser
        )
    if tid in getattr(app_runtime.engine, "_publishing", set()):
        return {"ok": True, "queued": True, "already_running": True, "task_id": tid}
    with get_session() as s:
        t = s.get(PublishTask, tid)
        if not t:
            return {"ok": False, "error": "任务不存在"}
        if t.status not in ("pending", "failed"):
            return {"ok": False, "error": f"任务状态为 {t.status}"}
        account_id = t.account_id
        platform = t.platform
        title = t.title or (t.desc or "")[:40] or f"发布任务 #{tid}"
        acc = s.get(DouyinAccount, account_id) if account_id else None
        api_only = app_runtime.engine._publish_is_api_only(
            platform, acc, publish_action=getattr(t, "publish_action", "publish")
        )
    if not api_only and await login_sessions_service.has_active_open_browser(account_id):
        if not close_open_browser:
            app_runtime.engine._mark_publish_open_browser_blocked(tid, account_id, platform, log_once=False)
            return {
                "ok": False,
                "deferred": True,
                "blocked_by": "open_browser",
                "account_id": account_id,
                "error": "该账号手动浏览器窗口仍开着，请先关闭窗口后再发布",
            }
    pub_sem = (
        getattr(app_runtime.engine, "_api_publish_sem", app_runtime.engine._publish_sem)
        if api_only
        else app_runtime.engine._publish_sem
    )
    if pub_sem.locked():
        return {
            "ok": False,
            "deferred": True,
            "blocked_by": "publish_busy",
            "account_id": account_id,
            "error": "当前已有另一条发布任务正在执行，请等待完成后再试",
        }
    progress_hub.upsert(
        f"publish:{tid}",
        immediate=True,
        category="publish",
        title=title[:120],
        platform=platform,
        account_id=account_id,
        source_tab="publish",
        status="queued",
        phase="queued",
        phase_label="正在启动发布任务",
        determinate=False,
        extra={"task_id": tid},
    )
    bg = asyncio.create_task(
        app_runtime.engine.publish_task(tid, close_open_browser=close_open_browser)
    )
    app_runtime._background_tasks.add(bg)
    bg.add_done_callback(lambda completed: app_runtime._background_tasks.discard(completed))
    return {"ok": True, "queued": True, "async": True, "task_id": tid}


_VALID_PUBLISH_PLATFORMS = {
    "xhs", "rednote", "kuaishou", "douyin", "shipinhao",
    "tiktok", "bilibili", "instagram", "twitter", "facebook", "youtube", "weibo", "wechat_mp",
}
_PROTECTED_PUBLISH_STATUSES = {"publishing", "uncertain"}
_PUBLISH_CLEAR_SCOPES = {
    "failed_canceled": ("failed", "canceled"),
    "done": ("done",),
    "finished": ("done", "failed", "canceled"),
    "draft": ("draft",),
    "all": ("draft", "pending", "failed", "done", "canceled"),
}


def _clean_publish_task_row(s, t: PublishTask) -> str:
    """安全清理单条发布任务：
    - publishing / uncertain 始终跳过保护；
    - done 归档隐藏（不物理删），确保当日/每小时发布风控限额准确；
    - 其余未完成状态物理删除。
    """
    if t.status in _PROTECTED_PUBLISH_STATUSES:
        return "skipped"
    if t.archived:
        return "already"
    if t.status == "done":
        t.archived = True
        s.add(t)
        return "archived"
    s.delete(t)
    return "removed"


class PublishBatchDeleteIn(BaseModel):
    ids: list[int] = PydanticField(default_factory=list, max_length=1000)


class PublishClearIn(BaseModel):
    platform: str = ""                 # 空字符串表示全平台（仅全局视图显式传入）
    scope: str = "finished"            # failed_canceled | done | finished | draft | all


@router.delete("/api/publish/{tid}")
async def del_publish(tid: int):
    outcome = "missing"
    with get_session() as s:
        t = s.get(PublishTask, tid)
        if t:
            if t.status in _PROTECTED_PUBLISH_STATUSES:
                raise HTTPException(409, "任务正在执行或结果待核对，请先确认平台结果")
            outcome = _clean_publish_task_row(s, t)
            s.commit()
    if outcome in {"archived", "removed", "missing"}:
        progress_hub.remove(f"publish:{tid}")
    return {"ok": True, "outcome": outcome}


@router.post("/api/publish/batch-delete")
async def batch_del_publish(body: PublishBatchDeleteIn):
    """批量清理选中的发布任务，自动跳过执行中与结果待确认任务。"""
    ids = list(dict.fromkeys(int(i) for i in (body.ids or []) if int(i) > 0))
    if not ids:
        raise HTTPException(422, "请先选择要清理的发布记录")
    archived = removed = 0
    cleaned_ids: list[int] = []
    skipped_ids: list[int] = []
    with get_session() as s:
        rows = s.exec(select(PublishTask).where(PublishTask.id.in_(ids))).all()
        for t in rows:
            tid = t.id
            outcome = _clean_publish_task_row(s, t)
            if outcome == "archived":
                archived += 1
                if tid is not None:
                    cleaned_ids.append(tid)
            elif outcome == "removed":
                removed += 1
                if tid is not None:
                    cleaned_ids.append(tid)
            elif outcome == "skipped" and tid is not None:
                skipped_ids.append(tid)
        s.commit()
    for tid in cleaned_ids:
        progress_hub.remove(f"publish:{tid}")
    return {
        "ok": True,
        "deleted": archived + removed,
        "archived": archived,
        "removed": removed,
        "skipped": len(skipped_ids),
        "skipped_ids": skipped_ids,
    }


@router.post("/api/publish/clear")
async def clear_publish_tasks(body: PublishClearIn):
    """按平台与状态范围一键清理发布记录；自动跳过 publishing / uncertain。"""
    platform = str(body.platform or "").strip().lower()
    if platform == "all":
        platform = ""
    if platform and platform not in _VALID_PUBLISH_PLATFORMS:
        raise HTTPException(422, "平台参数无效")
    statuses = _PUBLISH_CLEAR_SCOPES.get(str(body.scope or "").strip().lower())
    if not statuses:
        raise HTTPException(422, "清理范围无效，仅支持 failed_canceled / done / finished / draft / all")
    archived = removed = protected = 0
    cleaned_ids: list[int] = []
    with get_session() as s:
        base_q = select(PublishTask).where(PublishTask.archived == False)  # noqa: E712
        if platform:
            base_q = base_q.where(PublishTask.platform == platform)
        rows = s.exec(base_q.where(PublishTask.status.in_(statuses))).all()
        for t in rows:
            tid = t.id
            outcome = _clean_publish_task_row(s, t)
            if outcome == "archived":
                archived += 1
                if tid is not None:
                    cleaned_ids.append(tid)
            elif outcome == "removed":
                removed += 1
                if tid is not None:
                    cleaned_ids.append(tid)
        prot_q = select(func.count(PublishTask.id)).where(
            PublishTask.archived == False,  # noqa: E712
            PublishTask.status.in_(tuple(_PROTECTED_PUBLISH_STATUSES)),
        )
        if platform:
            prot_q = prot_q.where(PublishTask.platform == platform)
        protected = int(s.exec(prot_q).one() or 0)
        s.commit()
    for tid in cleaned_ids:
        progress_hub.remove(f"publish:{tid}")
    return {
        "ok": True,
        "platform": platform or "all",
        "scope": body.scope,
        "cleared": archived + removed,
        "archived": archived,
        "removed": removed,
        "skipped_protected": protected,
    }
