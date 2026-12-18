"""冻结现有作品、逐字稿和采样，供选题及复盘工具只读访问。"""
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlsplit

from sqlalchemy import and_
from sqlmodel import select

from ..models import (
    AccountWork, AccountWorkMetricSnapshot, AppSetting, BenchmarkMetricSnapshot, ContentRecord,
    ContentTranscript, DouyinAccount, MAX_BENCHMARK_VIDEO_SECONDS, MonitorTarget, ResearchItem, ResearchRun,
    Topic, TopicWork,
)
from ..platforms.douyin.extract import PUBLIC_WORKS_METRIC_SOURCE
from ..transcript.media_prep import ACTIVE_TRANSCRIPT_STATUSES, RAW_TRANSCRIPT_SOURCES, has_raw_transcript
from ..transcript.proofread import corrected_text

POSITIONING = "research.positioning.v1"
METRICS = ("play_count", "like_count", "collect_count", "share_count")
SELECTION_LIKE_THRESHOLD = 100


def active_benchmark_filters():
    return MonitorTarget.target_kind == "creator", MonitorTarget.enabled.is_(True)


def benchmark_metric_values(snapshot: BenchmarkMetricSnapshot) -> dict[str, int | None]:
    values = {key: getattr(snapshot, key) for key in METRICS}
    # 抖音公开作品列表可能用 0 占位，该来源的 0 无法核实为实际播放量。
    if snapshot.source == PUBLIC_WORKS_METRIC_SOURCE and values["play_count"] == 0:
        values["play_count"] = None
    return values


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def read_json(value, fallback):
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return fallback


def iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def epoch(value):
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat() if value > 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def positioning(session):
    row = session.get(AppSetting, POSITIONING)
    return json.loads(row.value) if row else {"version": 0, "markdown": ""}


def source_url(value):
    if not value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return None
    return parsed._replace(query="", fragment="").geturl()


def work_link(platform, item_id, url="", *, media_type="video"):
    if url:
        return source_url(url)
    if not item_id or not item_id.replace("-", "").replace("_", "").isalnum():
        return None
    if platform == "douyin":
        if not (item_id.isascii() and item_id.isdecimal()):
            return None
        kind = "note" if media_type == "images" else "video"
        return f"https://www.douyin.com/{kind}/{item_id}"
    templates = {
        "xhs": "https://www.xiaohongshu.com/explore/{}",
        "bilibili": "https://www.bilibili.com/video/{}",
        "kuaishou": "https://www.kuaishou.com/short-video/{}",
        "youtube": "https://www.youtube.com/shorts/{}",
    }
    template = templates.get(platform)
    return template.format(item_id) if template else None


def latest_transcripts(session, kind, ids, cutoff, *, raw_only=False, prefer_raw=True):
    rows = {}
    # SQLite 参数数量有限，批量查询只影响访问方式。
    for start in range(0, len(ids), 400):
        query = select(ContentTranscript).where(
            ContentTranscript.source_kind == kind,
            ContentTranscript.source_id.in_(ids[start:start + 400]),
            ContentTranscript.updated_at <= cutoff,
        ).order_by(ContentTranscript.id.desc())
        if raw_only:
            query = query.where(ContentTranscript.extract_source.in_(RAW_TRANSCRIPT_SOURCES),
                                ContentTranscript.raw_transcript != "")
        for record in session.exec(query):
            prior = rows.get(record.source_id)
            if prior is None or (prefer_raw and record.raw_transcript and not prior.raw_transcript):
                rows[record.source_id] = record
    return rows


def segments_of(transcript):
    rows = read_json(transcript.segments_json, []) if transcript else []
    return [
        {key: row.get(key) for key in ("start", "end", "text")}
        for row in rows if isinstance(row, dict) and isinstance(row.get("text"), str)
    ] if isinstance(rows, list) else []


def add_item(session, run, ref, kind, metadata, transcript=None, snapshots=(), missing=(), media=None):
    issues = list(missing)
    raw = corrected_text(transcript) if kind == "benchmark" else transcript.raw_transcript if transcript else ""
    if kind in {"benchmark", "published"} and not raw:
        issues.append("尚无逐字稿")
    if kind in {"benchmark", "published", "comparison"} and not snapshots:
        issues.append("尚无明确口径的采样")
    # 结构化分析、评论、登录态和媒体签名地址均不进入研究资料。
    payload = {
        # 模型纠错后的正文没有可靠时间对齐，原始分段继续保存在转写记录中。
        "metadata": metadata, "text": raw, "segments": [] if kind == "benchmark" else segments_of(transcript),
        "snapshots": list(snapshots), "missing": issues,
        "media": media or [],
    }
    session.add(ResearchItem(run_id=run.id, ref=ref, kind=kind, payload_json=dump(payload)))


def add_history(session, run):
    for topic in session.exec(select(Topic).where(Topic.created_at <= run.cutoff_at).order_by(Topic.id)):
        saved = json.loads(topic.snapshot_json)
        candidate = saved["candidate"]
        decision = {key: candidate[key] for key in ("question", "audience", "why_now", "angle", "verify")
                    if key in candidate}
        add_item(session, run, f"t{topic.id}", "history", {
            "type": "选题决定", "title": decision["question"], "decision": decision,
            "state": topic.state, "reason": topic.reason,
        })
    query = select(ResearchRun).where(
        ResearchRun.kind == "review", ResearchRun.status == "completed",
        ResearchRun.cutoff_at <= run.cutoff_at,
    ).order_by(ResearchRun.cutoff_at)
    if run.kind == "review":
        query = query.where(ResearchRun.topic_id == run.topic_id)
    refs = []
    for previous in session.exec(query):
        result = json.loads(previous.result_json)
        refs.append(f"r{previous.id}")
        add_item(session, run, refs[-1], "history", {
            "type": "历史复盘", "topic_id": previous.topic_id, "run_id": previous.id,
            "cutoff_at": iso(previous.cutoff_at), "conclusion": result["conclusion"],
            "lessons": result["lessons"],
            "works": [{"ref": row["ref"], "execution": row["execution"],
                       "performance": row["performance"], "against": row["against"]}
                      for row in result["versions"]],
        })
    return refs


def trend_samples(samples):
    # 同一时点保留较新的采样记录，锚点只在已有记录跨度内取值。
    by_time = {datetime.fromisoformat(sample["captured_at"]): sample for sample in samples}
    if not by_time:
        return []
    times = sorted(by_time)
    first, last = times[0], times[-1]
    chosen = {first, last}
    for hours in (24, 6):
        anchor = last - timedelta(hours=hours)
        if first < anchor < last:
            chosen.add(min(times, key=lambda time: (abs(time - anchor), time)))
    return [by_time[time] for time in sorted(chosen)]


def _selection_window(cutoff):
    return tuple(int(value.replace(tzinfo=timezone.utc).timestamp())
                 for value in (cutoff - timedelta(hours=72), cutoff))


def selection_inputs(session, cutoff):
    """后台准备和手动选题共用同一份入围口径。"""
    lower, upper = _selection_window(cutoff)
    latest_likes = select(BenchmarkMetricSnapshot.like_count).where(
        BenchmarkMetricSnapshot.content_id == ContentRecord.id,
        BenchmarkMetricSnapshot.captured_at <= cutoff,
        BenchmarkMetricSnapshot.like_count.is_not(None),
    ).order_by(BenchmarkMetricSnapshot.captured_at.desc(), BenchmarkMetricSnapshot.id.desc()).limit(1).scalar_subquery()
    rows = session.exec(select(ContentRecord, MonitorTarget, latest_likes).join(
        MonitorTarget, and_(ContentRecord.target_id == MonitorTarget.id, ContentRecord.platform == MonitorTarget.platform),
    ).where(
        *active_benchmark_filters(), MonitorTarget.created_at <= cutoff,
        ContentRecord.archived.is_(False), ContentRecord.media_type == "video",
        ContentRecord.create_time.between(lower, upper),
        ContentRecord.duration <= MAX_BENCHMARK_VIDEO_SECONDS,
        ContentRecord.created_at <= cutoff,
    ).order_by(ContentRecord.create_time, ContentRecord.id)).all()
    ids = [record.id for record, _, likes in rows if likes is not None and likes > SELECTION_LIKE_THRESHOLD]
    finished = latest_transcripts(session, "monitor", ids, cutoff, raw_only=True)
    unfinished = latest_transcripts(session, "monitor", [rid for rid in ids if rid not in finished],
                                    cutoff, prefer_raw=False)
    eligible = []
    excluded = {"missing_likes": 0, "low_likes": 0, "missing_text": 0}
    for record, target, likes in rows:
        if likes is None:
            excluded["missing_likes"] += 1
            continue
        if likes <= SELECTION_LIKE_THRESHOLD:
            excluded["low_likes"] += 1
            continue
        transcript = finished.get(record.id) or unfinished.get(record.id)
        title = record.title.strip() or (transcript.title.strip() if has_raw_transcript(transcript) else "")
        if not record.aweme_id.strip() or not (title or record.desc.strip()):
            excluded["missing_text"] += 1
            continue
        eligible.append((record, target, transcript))
    return eligible, len(rows), excluded


def preparation_gap(record, transcript):
    if has_raw_transcript(transcript) and transcript.status == "done" and corrected_text(transcript):
        return None
    if transcript is not None:
        if transcript.status in ACTIVE_TRANSCRIPT_STATUSES:
            return "transcribing"
        if transcript.status in {"failed", "canceled"}:
            return "transcript_failed"
    return {"failed": "download_failed", "downloading": "downloading_media",
            "done": "pending_transcript"}.get(record.download_status, "missing_media")


def freeze_selection(session, run, brief):
    start = run.cutoff_at - timedelta(hours=72)
    lower, upper = _selection_window(run.cutoff_at)
    targets = session.exec(select(MonitorTarget).where(
        *active_benchmark_filters(), MonitorTarget.created_at <= run.cutoff_at,
    )).all()
    eligible, total, excluded = selection_inputs(session, run.cutoff_at)
    snapshots = {}
    for snapshot in session.exec(select(BenchmarkMetricSnapshot).join(
        ContentRecord, BenchmarkMetricSnapshot.content_id == ContentRecord.id,
    ).where(
        BenchmarkMetricSnapshot.captured_at <= run.cutoff_at,
        ContentRecord.archived.is_(False), ContentRecord.media_type == "video",
        ContentRecord.create_time.between(lower, upper),
        ContentRecord.duration <= MAX_BENCHMARK_VIDEO_SECONDS,
    ).order_by(BenchmarkMetricSnapshot.captured_at, BenchmarkMetricSnapshot.id)):
        snapshots.setdefault(snapshot.content_id, []).append({
            "id": f"s{snapshot.id}", "captured_at": iso(snapshot.captured_at),
            "basis": snapshot.source, **benchmark_metric_values(snapshot),
        })
    target_refs = []
    for record, target, transcript in eligible:
        gap = preparation_gap(record, transcript)
        if gap:
            excluded[gap] = excluded.get(gap, 0) + 1
            continue
        title = record.title.strip() or (transcript.title.strip() if transcript else "")
        ref = f"b{record.id}"
        target_refs.append(ref)
        media = [
            {"media_ref": f"b{record.id}-cover", "kind": "cover", "available": bool(record.cover_url),
             "description": "工作台可查看封面，模型未收到图像"},
            {"media_ref": f"b{record.id}-video", "kind": "video", "available": record.download_status == "done",
             "description": "模型未收到视频画面"},
        ]
        add_item(session, run, ref, "benchmark", {
            "content_id": record.id, "target_id": target.id, "platform": record.platform,
            "video_id": f"{record.platform}/{record.aweme_id.strip()}",
            "author": target.alias or target.nickname or "未命名账号",
            "title": title, "body": record.desc.strip(),
            "published_at": epoch(record.create_time), "duration": record.duration,
            "source_url": work_link(record.platform, record.aweme_id),
            "transcript_source": transcript.extract_source if transcript else None,
        }, transcript, snapshots.get(record.id, []), media=media)
    gaps = [
        "本次研究以本地已取得的作品为准。旧订阅的采集设置、平台分页和登录状态可能造成缺口。",
        "现有旧记录通常只有一次点赞采样，播放、收藏、分享未取得时显示为空。",
    ]
    gaps.extend(f"{target.alias or target.nickname or target.source_home or target.id}："
                + ("等待绑定抓取源并识别抖音主页" if target.platform == "douyin" and not target.sec_uid
                   else "尚未完成扫描或最近扫描失败")
                for target in targets if not target.last_scan_at or target.last_error)
    return {
        "kind": "selection", "brief": brief, "window_start": iso(start), "cutoff_at": iso(run.cutoff_at),
        "positioning": positioning(session), "stage": "preparing",
        "counts": {"sources": len(targets), "items": total, "eligible": len(eligible),
                   "ready": len(target_refs), "sent": 0, "excluded": excluded},
        "gaps": gaps, "target_refs": target_refs,
    }


def own_work_rows(session, work_ids):
    return session.exec(select(AccountWork, DouyinAccount).join(DouyinAccount,
        and_(AccountWork.account_id == DouyinAccount.id, AccountWork.platform == DouyinAccount.platform)
    ).where(
        AccountWork.id.in_(work_ids), AccountWork.create_time > 0, AccountWork.item_id != "",
        AccountWork.fetched_at.is_not(None),
    )).all()


def freeze_review(session, run, topic, work_ids):
    pairs = own_work_rows(session, work_ids)
    included = {work.id for work, _ in pairs}
    transcripts = latest_transcripts(session, "own", sorted(included), run.cutoff_at)
    accounts = {account.id: account for _, account in pairs}
    if accounts:
        comparisons = session.exec(select(AccountWork).where(
            AccountWork.account_id.in_(accounts), AccountWork.id.not_in(included),
            AccountWork.create_time > 0, AccountWork.item_id != "",
            AccountWork.fetched_at <= run.cutoff_at,
        ).order_by(AccountWork.create_time.desc(), AccountWork.id))
        for work in comparisons:
            add_item(session, run, f"c{work.id}", "comparison", {
                "work_id": work.id, "account_id": work.account_id, "author": accounts[work.account_id].nickname,
                "platform": work.platform, "title": "", "body": work.desc,
                "published_at": epoch(work.create_time), "media_type": work.media_type,
                "source_url": work_link(work.platform, work.item_id, work.source_url, media_type=work.media_type),
            }, snapshots=work_samples(session, work, run.cutoff_at, work.account_id))
    for work, account in pairs:
        transcript = transcripts.get(work.id)
        add_item(session, run, f"w{work.id}", "published", {
            "work_id": work.id, "account_id": account.id, "platform": work.platform,
            "author": account.nickname, "title": transcript.title if transcript else "",
            "body": work.desc, "published_at": epoch(work.create_time),
            "source_url": work_link(work.platform, work.item_id, work.source_url, media_type=work.media_type),
        }, transcript, work_samples(session, work, run.cutoff_at, account.id))
    adoption = json.loads(topic.snapshot_json)
    original = adoption["candidate"]
    # 只携带冻结的采用判断。原分析的引用编号在原选题任务中回查。
    adoption["candidate"] = {key: val for key, val in original.items() if key not in {"support", "counter"}}
    return {
        "kind": "review", "brief": "", "window_start": None, "cutoff_at": iso(run.cutoff_at),
        "positioning": positioning(session), "counts": {"items": len(included)},
        "adoption": adoption, "gaps": [f"作品 #{wid} 待核实" for wid in work_ids if wid not in included],
        "previous_review_refs": add_history(session, run), "target_refs": [f"w{work.id}" for work, _ in pairs],
    }


def work_samples(session, work, cutoff, account_id):
    samples = session.exec(select(AccountWorkMetricSnapshot).where(
        AccountWorkMetricSnapshot.work_id == work.id, AccountWorkMetricSnapshot.account_id == account_id,
        AccountWorkMetricSnapshot.captured_at <= cutoff,
    ).order_by(AccountWorkMetricSnapshot.captured_at, AccountWorkMetricSnapshot.id))
    return [
        {"id": f"m{s.id}", "captured_at": iso(s.captured_at), "basis": "平台采集",
         **{key: getattr(s, key) for key in METRICS}, "read_users": s.read_users,
         "read_users_start": epoch(s.read_users_start), "read_users_end": epoch(s.read_users_end)}
        for s in samples
    ]
