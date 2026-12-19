"""创作工作台的公共草稿、HTTP 投稿和逐目标发布确认。"""
from datetime import datetime, timezone
import hashlib
import html
import json
from pathlib import Path
from typing import Literal
import uuid
import shutil

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import case, func, text
from sqlmodel import select

from app import runtime
from app.api.publishing import PublishIn, _publish_dict, build_publish_task
from app.db import get_session
from app.models import DouyinAccount, PublishTask, StudioDraft, StudioPublishBatch, Topic
from app.scheduling import utc_iso
from app.submissions import submit_once

router = APIRouter(tags=["创作草稿"])
IMAGES = {".jpg", ".jpeg", ".png", ".webp"}
VIDEOS = {".mp4", ".mov", ".webm", ".m4v"}
VIDEO_PLATFORMS = {"douyin", "shipinhao", "xhs", "rednote", "kuaishou", "tiktok", "bilibili",
                   "instagram", "twitter", "facebook", "youtube"}
ARTICLE_PLATFORMS = {"xhs", "rednote", "wechat_mp", "toutiao", "sohu", "qq_content"}


class StudioInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Block(StudioInput):
    type: Literal["text", "image"]
    text: str = ""
    asset: str | None = None


class Content(StudioInput):
    type: Literal["video", "article"]
    title: str = Field(default="", max_length=200)
    body: str = Field(default="", max_length=120_000)
    topics: list[str] = Field(default_factory=list, max_length=40)
    media: str | None = None
    cover: str | None = None
    blocks: list[Block] = Field(default_factory=list, max_length=100)


class Override(StudioInput):
    title: str | None = Field(default=None, max_length=200)
    body: str | None = Field(default=None, max_length=120_000)
    topics: list[str] | None = Field(default=None, max_length=40)


class DraftUpdate(StudioInput):
    version: int = Field(ge=1)
    content: Content
    targets: list[int] = Field(default_factory=list, max_length=50)
    overrides: dict[int, Override] = Field(default_factory=dict)
    topic_id: int | None = None


class DraftNew(StudioInput):
    type: Literal["video", "article"]


class PublishPlan(StudioInput):
    version: int
    scheduled_at: datetime | None = None


class ConfirmPlan(PublishPlan):
    plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class IncomingFile(StudioInput):
    filename: str = Field(min_length=1, max_length=255)


class IncomingBlock(StudioInput):
    type: Literal["text", "image"]
    text: str = ""
    filename: str | None = None


class IncomingContent(StudioInput):
    type: Literal["video", "article"]
    title: str = Field(default="", max_length=200)
    body: str = Field(default="", max_length=120_000)
    topics: list[str] = Field(default_factory=list, max_length=40)
    media: list[IncomingFile] = Field(default_factory=list, max_length=1)
    cover: IncomingFile | None = None
    blocks: list[IncomingBlock] = Field(default_factory=list, max_length=100)


class IncomingTarget(StudioInput):
    platform: str
    account_id: int


class Manifest(StudioInput):
    request_id: str = Field(min_length=1, max_length=128)
    content: IncomingContent
    targets: list[IncomingTarget] = Field(default_factory=list, max_length=50)
    topic_id: int | None = None


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _draft(session, draft_id):
    row = session.get(StudioDraft, draft_id)
    if not row or row.archived:
        raise HTTPException(404, "草稿不存在")
    return row


def _folder(draft_id):
    return Path(runtime.cfg.db_path).resolve().parent / "studio-assets" / draft_id


def _asset_path(draft, asset_id):
    entry = json.loads(draft.assets_json).get(asset_id)
    if not entry:
        raise HTTPException(422, "草稿中找不到指定素材")
    return _folder(draft.id) / (asset_id + entry["ext"])


def _url(draft, asset_id):
    return f"/api/drafts/{draft.id}/assets/{asset_id}" if asset_id else None


def _public(row, detail=True):
    content = json.loads(row.content_json)
    preview_asset = content["cover"] or next(
        (item["asset"] for item in content["blocks"] if item["type"] == "image"), None)
    result = {"id": row.id, "version": row.version, "type": content["type"], "title": content["title"],
              "origin": row.origin, "topic_id": row.topic_id, "updated_at": utc_iso(row.updated_at),
              "targets": json.loads(row.targets_json), "cover_url": _url(row, preview_asset),
              "video_url": _url(row, content["media"])}
    if detail:
        result.update(content=content, overrides=json.loads(row.overrides_json), assets={
            key: {"name": value["name"], "url": _url(row, key), "ext": value["ext"], "bytes": value["bytes"]}
            for key, value in json.loads(row.assets_json).items()
        })
    return result


def _check_content(content, assets):
    if content.type == "video" and content.blocks:
        raise HTTPException(422, "视频草稿只使用视频和独立封面")
    if content.type == "article" and content.media:
        raise HTTPException(422, "文章图片请放入正文块或封面")
    refs = [(content.cover, IMAGES), (content.media, VIDEOS)]
    for block in content.blocks:
        if block.type == "image":
            if not block.asset:
                raise HTTPException(422, "图片块缺少图片")
            refs.append((block.asset, IMAGES))
        elif block.asset:
            raise HTTPException(422, "文字块不能携带图片")
    for key, kinds in refs:
        if key and (key not in assets or assets[key]["ext"] not in kinds):
            raise HTTPException(422, "素材与稿件不匹配")


def _check_targets(session, targets, topic_id):
    if len(targets) != len(set(targets)):
        raise HTTPException(422, "发布账号重复")
    for account_id in targets:
        if not session.get(DouyinAccount, account_id):
            raise HTTPException(422, f"发布账号 #{account_id} 不存在")
    if topic_id:
        topic = session.get(Topic, topic_id)
        if not topic or topic.state != "adopted":
            raise HTTPException(422, "只能关联已采用的选题")


def _write_file(draft_id, upload, saved):
    name = upload.filename or ""
    ext = Path(name).suffix.lower()
    if ext not in IMAGES | VIDEOS:
        raise HTTPException(422, f"暂不支持此素材格式：{ext}")
    marker = uuid.uuid4().hex
    folder = _folder(draft_id)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (marker + ext)
    digest = hashlib.sha256()
    size = 0
    with target.open("xb") as output:
        saved.append(target)
        while data := upload.file.read(1 << 20):
            output.write(data)
            digest.update(data)
            size += len(data)
    if not size:
        raise HTTPException(422, f"文件为空：{name}")
    return marker, {"name": name, "ext": ext, "bytes": size, "sha256": digest.hexdigest()}


def _publish_history(session, rows):
    # 以实际生成的任务为准，修改草稿或移除目标账号不抹去历史回执。
    history = {row.id: [] for row in rows}
    if not history:
        return history
    batch, task = StudioPublishBatch, PublishTask
    pending = task.status == "pending"
    state = case(
        (pending & ((task.blocked_reason != "") | task.next_allowed_at.is_not(None)), "blocked"),
        (pending & (task.scheduled_at > datetime.utcnow()), "scheduled"),
        else_=task.status,
    )
    results = session.exec(
        select(batch.draft_id, task.platform, task.publish_action, state)
        .join(task, task.batch_id == batch.id)
        .where(batch.draft_id.in_(history.keys()), task.archived.is_(False),
               task.status != "draft")
        .distinct().order_by(task.platform, state)
    )
    for draft_id, platform, action, status in results:
        history[draft_id].append({"platform": platform, "publish_action": action, "status": status})
    return history


@router.get("/api/drafts")
def drafts(page: int = Query(1, ge=1), page_size: int = Query(6, ge=1, le=50),
           kind: Literal["video", "article"] | None = None, q: str = Query("", max_length=120)):
    with get_session() as session:
        query = select(StudioDraft).where(StudioDraft.archived.is_(False))
        if kind:
            query = query.where(func.json_extract(StudioDraft.content_json, "$.type") == kind)
        if q.strip():
            query = query.where(func.instr(func.json_extract(StudioDraft.content_json, "$.title"), q.strip()) > 0)
        total = session.exec(select(func.count()).select_from(query.subquery())).one()
        rows = session.exec(query.order_by(StudioDraft.updated_at.desc(), StudioDraft.id)
                            .offset((page - 1) * page_size).limit(page_size)).all()
        history = _publish_history(session, rows)
        return {"items": [dict(_public(row, detail=False), publish_history=history[row.id]) for row in rows],
                "total": total, "page": page, "page_size": page_size}


@router.post("/api/drafts")
def add_draft(body: DraftNew):
    with get_session() as session:
        row = StudioDraft(id=uuid.uuid4().hex, content_json=_json(Content(type=body.type).model_dump()))
        session.add(row)
        session.commit()
        session.refresh(row)
        return _public(row)


@router.get("/api/drafts/{draft_id}")
def draft_detail(draft_id: str):
    with get_session() as session:
        return _public(_draft(session, draft_id))


@router.patch("/api/drafts/{draft_id}")
def update_draft(draft_id: str, body: DraftUpdate):
    with get_session() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        row = _draft(session, draft_id)
        if row.version != body.version:
            raise HTTPException(409, "草稿已有更新，请重新打开草稿后保存")
        if body.content.type != json.loads(row.content_json)["type"]:
            raise HTTPException(422, "稿型在创建时确定")
        _check_content(body.content, json.loads(row.assets_json))
        _check_targets(session, body.targets, body.topic_id)
        row.content_json = _json(body.content.model_dump())
        row.targets_json = _json(body.targets)
        row.overrides_json = _json({key: value.model_dump(exclude_none=True)
                                   for key, value in body.overrides.items() if key in body.targets})
        row.topic_id = body.topic_id
        row.version += 1
        row.updated_at = datetime.utcnow()
        session.add(row)
        session.commit()
        session.refresh(row)
        return _public(row)


@router.post("/api/drafts/{draft_id}/copy")
def copy_draft(draft_id: str):
    with get_session() as session:
        source = _draft(session, draft_id)
        content = json.loads(source.content_json)
        content["title"] = (content["title"] or "未命名草稿")[:196] + "（副本）"
        # 副本独立持有素材，不继承来稿幂等键和发布记录。
        row = StudioDraft(id=uuid.uuid4().hex, content_json=_json(content),
                          targets_json=source.targets_json, overrides_json=source.overrides_json,
                          topic_id=source.topic_id, assets_json=source.assets_json)
        folder = _folder(row.id)
        try:
            assets = json.loads(row.assets_json)
            if assets:
                folder.mkdir(parents=True)
            for key in assets:
                shutil.copyfile(_asset_path(source, key), _asset_path(row, key))
            result = _public(row)
            session.add(row)
            session.commit()
        except Exception as exc:
            shutil.rmtree(folder, ignore_errors=True)
            if isinstance(exc, OSError):
                raise HTTPException(409, "复制素材失败，请检查原文件和可用磁盘空间") from exc
            raise
        return result


class DraftIds(StudioInput):
    ids: list[str]


@router.post("/api/drafts/batch-delete")
def archive_drafts(body: DraftIds):
    with get_session() as session:
        rows = session.exec(select(StudioDraft).where(
            StudioDraft.id.in_(body.ids), StudioDraft.archived.is_(False),
        )).all()
        for row in rows:
            row.archived = True
        session.commit()
        return {"ok": True, "deleted": len(rows), "failed": []}


@router.delete("/api/drafts/{draft_id}")
def archive_draft(draft_id: str):
    with get_session() as session:
        row = _draft(session, draft_id)
        row.archived = True
        session.add(row)
        session.commit()
        return {"ok": True}


@router.post("/api/drafts/{draft_id}/assets")
def upload_assets(draft_id: str, files: list[UploadFile] = File(...)):
    with get_session() as session:
        _draft(session, draft_id)
    saved = []
    try:
        incoming = dict(_write_file(draft_id, upload, saved) for upload in files)
        with get_session() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            row = _draft(session, draft_id)
            row.assets_json = _json({**json.loads(row.assets_json), **incoming})
            session.add(row)
            session.commit()
    except Exception:
        for path in saved:
            path.unlink(missing_ok=True)
        raise
    return {"items": [{"id": key, "url": f"/api/drafts/{draft_id}/assets/{key}",
                       "name": value["name"], "ext": value["ext"], "bytes": value["bytes"]}
                      for key, value in incoming.items()]}


@router.get("/api/drafts/{draft_id}/assets/{asset_id}")
def draft_asset(draft_id: str, asset_id: str):
    with get_session() as session:
        row = _draft(session, draft_id)
        path = _asset_path(row, asset_id)
        if not path.is_file():
            raise HTTPException(404, "素材文件不存在")
        return FileResponse(path)


@router.post("/api/inbox")
def receive(manifest: str = Form(...), files: list[UploadFile] = File(default=[])):
    try:
        payload = Manifest.model_validate_json(manifest)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_input=False, include_context=False, include_url=False)) from None
    source = payload.content
    draft_id = uuid.uuid4().hex
    names = [file.filename for file in files]
    required = [ref.filename for ref in [*source.media, source.cover] if ref]
    required.extend(block.filename for block in source.blocks if block.type == "image")
    if len(names) != len(set(names)) or set(required) != set(names) or None in required:
        raise HTTPException(422, "附件须与清单中的文件名完全对应，同一文件只上传一次")
    saved = []
    committed = False
    try:
        mapping = {}
        assets = {}
        for file in files:
            key, asset = _write_file(draft_id, file, saved)
            mapping[asset["name"]] = key
            assets[key] = asset
        signature = hashlib.sha256(_json([payload.model_dump(), {
            info["name"]: info["sha256"] for info in assets.values()
        }]).encode()).hexdigest()
        with get_session() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            existing = session.exec(select(StudioDraft).where(StudioDraft.request_id == payload.request_id)).first()
            if existing:
                if existing.payload_hash != signature:
                    raise HTTPException(409, "该 request_id 已接收其他稿件")
                if existing.archived:
                    raise HTTPException(410, "该稿件已归档")
                result_id = existing.id
            else:
                targets = [item.account_id for item in payload.targets]
                _check_targets(session, targets, payload.topic_id)
                for item in payload.targets:
                    if session.get(DouyinAccount, item.account_id).platform != item.platform:
                        raise HTTPException(422, "发布目标平台与账号不匹配")
                content = Content(type=source.type, title=source.title, body=source.body, topics=source.topics,
                                  media=mapping[source.media[0].filename] if source.media else None,
                                  cover=mapping[source.cover.filename] if source.cover else None,
                                  blocks=[Block(type=block.type, text=block.text, asset=mapping.get(block.filename))
                                          for block in source.blocks])
                if content.type == "video" and not content.media:
                    raise HTTPException(422, "视频来稿须附带一个视频文件")
                if content.type == "article" and not content.blocks and content.body.strip():
                    content.blocks = [Block(type="text", text=p) for p in content.body.split("\n\n") if p.strip()]
                    content.body = ""
                _check_content(content, assets)
                row = StudioDraft(id=draft_id, request_id=payload.request_id, payload_hash=signature,
                                  origin="api", content_json=_json(content.model_dump()),
                                  assets_json=_json(assets), targets_json=_json(targets), topic_id=payload.topic_id)
                session.add(row)
                session.commit()
                committed = True
                result_id = draft_id
        return {"id": result_id, "status": "received", "state": "draft", "preview_url": f"/?item={result_id}"}
    finally:
        if not committed:
            for path in saved:
                path.unlink(missing_ok=True)
            if _folder(draft_id).exists() and not any(_folder(draft_id).iterdir()):
                _folder(draft_id).rmdir()


def _target_content(row, account_id):
    content = Content.model_validate_json(row.content_json)
    override = json.loads(row.overrides_json).get(str(account_id), {})
    if content.type == "article" and "body" in override:
        # 文章文案覆盖保留公共图片的位置。段落数量变化在预览中可见。
        texts = iter(override.pop("body").split("\n\n"))
        blocks = [Block(type="text", text=next(texts, "")) if block.type == "text" else block
                  for block in content.blocks]
        blocks.extend(Block(type="text", text=value) for value in texts)
        content.blocks = [block for block in blocks if block.type != "text" or block.text]
    return content.model_copy(update=override)


def _draft_task(row, account, content, when):
    platform = account.platform
    media = []
    action = "draft" if platform in {"wechat_mp", "sohu", "qq_content"} else "publish"
    desc = content.body
    media_type = content.type
    if when and action == "draft":
        raise HTTPException(422, "平台草稿请选择立即提交")
    if content.type == "video":
        if platform not in VIDEO_PLATFORMS:
            raise HTTPException(422, "该平台未接通视频发布")
        if content.media:
            media = [str(_asset_path(row, content.media))]
    else:
        if platform not in ARTICLE_PLATFORMS:
            raise HTTPException(422, "该平台未接通图文发布")
        blocks = content.blocks
        desc = "\n\n".join(block.text for block in blocks if block.type == "text") or content.body
        media = [str(_asset_path(row, block.asset)) for block in blocks if block.type == "image"]
        if platform in {"xhs", "rednote"}:
            media_type = "images"
        elif platform == "wechat_mp":
            if media:
                raise HTTPException(422, "公众号正文图片可预览，平台草稿暂只支持正文文字及封面")
            desc = "".join(f"<p>{html.escape(line)}</p>" for line in desc.splitlines() if line.strip())
        elif platform == "qq_content" and media:
            raise HTTPException(422, "企鹅号平台草稿暂只支持文字")
        elif platform == "toutiao" and media:
            first_image = next(i for i, block in enumerate(blocks) if block.type == "image")
            if any(block.type == "text" and block.text.strip() for block in blocks[first_image:]):
                raise HTTPException(422, "头条当前只支持在全部正文之后添加图片，请在公共稿调整顺序或移除该目标")
    cover = str(_asset_path(row, content.cover)) if content.cover else ""
    options = {}
    if platform == "sohu":
        options["sohu_options"] = {"body_blocks": [
            {"kind": "text", "text": block.text} if block.type == "text" else
            {"kind": "image", "path": str(_asset_path(row, block.asset))}
            for block in content.blocks
        ]}
        desc, media = "", []
    return PublishIn(account_id=account.id, media_type=media_type, title=content.title, desc=desc,
                     topics=",".join(content.topics), media_paths=media, cover_path=cover,
                     publish_action=action, scheduled_at=when.isoformat() if when else None, **options)


def _plan(session, row, args):
    if row.version != args.version:
        raise HTTPException(409, "草稿有新版本，请重新预览")
    when = args.scheduled_at
    if when and (when.tzinfo is None or when <= datetime.now(timezone.utc)):
        raise HTTPException(422, "定时发布须填写带时区的未来时间")
    targets = json.loads(row.targets_json)
    entries, tasks = [], []
    for account_id in targets:
        account = session.get(DouyinAccount, account_id)
        entry = {"account_id": account_id, "name": account.nickname if account else "",
                 "platform": account.platform if account else None}
        entries.append(entry)
        if not account or account.status != "active":
            entry["error"] = "发布账号不存在或登录状态已失效"
            continue
        content = _target_content(row, account_id)
        try:
            body = _draft_task(row, account, content, when)
            task = build_publish_task(session, body)
            if task.title != content.title.strip():
                raise HTTPException(422, "标题超出平台长度，请在该账号预览中修改")
        except HTTPException as exc:
            entry["error"] = str(exc.detail)
            continue
        tasks.append(task)
        entry.update(action=task.publish_action, title=task.title, scheduled_at=utc_iso(task.scheduled_at))
    signature = hashlib.sha256(_json([row.id, row.version, entries]).encode()).hexdigest()
    return {"plan_hash": signature, "targets": entries,
            "ready": bool(entries) and len(entries) == len(tasks)}, tasks


@router.post("/api/drafts/{draft_id}/preview")
def preview_publish(draft_id: str, body: PublishPlan):
    with get_session() as session:
        plan, _ = _plan(session, _draft(session, draft_id), body)
        return plan


@router.post("/api/drafts/{draft_id}/publish", status_code=202)
def queue_publish(draft_id: str, body: ConfirmPlan, request: Request):
    if not request.headers.get("Idempotency-Key"):
        raise HTTPException(422, "确认发布需要提交编号")
    with get_session() as session:
        def create():
            row = _draft(session, draft_id)
            plan, tasks = _plan(session, row, body)
            if plan["plan_hash"] != body.plan_hash:
                raise HTTPException(409, "账号或内容已变化，请重新预览确认")
            if not plan["ready"]:
                raise HTTPException(422, "请先处理预览中的账号或平台限制")
            batch = StudioPublishBatch(draft_id=row.id, draft_version=row.version, topic_id=row.topic_id)
            session.add(batch)
            session.flush()
            for task in tasks:
                task.batch_id = batch.id
                session.add(task)
            session.flush()
            return {"id": batch.id, "batch_id": batch.id, "tasks": [_publish_dict(task) for task in tasks]}

        result, created = submit_once(session, request=request, scope=f"studio-publish:{draft_id}",
                                      body=body, create=create)
    if created and hasattr(request.app.state, "workers"):
        request.app.state.workers.notify("browser", ("publish",))
    return result
