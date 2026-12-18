"""作品数据的可用性与单篇历史快照。"""
import json
from datetime import datetime

from sqlmodel import select

from app.models import AccountWork, AccountWorkMetricSnapshot

METRICS = ("play_count", "like_count", "comment_count", "collect_count", "share_count", "read_users")
TOTALS = {"total_play": "play_count", "total_like": "like_count", "total_comment": "comment_count"}


def current_metrics(work):
    """旧记录没有采集证据时显示未知，避免把缺失数据当成零。"""
    try:
        available = json.loads(work.metric_availability_json or "{}")
    except (TypeError, ValueError):
        available = {}
    if not isinstance(available, dict):
        available = {}
    if not available and work.platform not in {"douyin", "xhs", "twitter", "wechat_mp", "qq_content", "sohu", "weibo", "toutiao"}:
        # 其他平台暂未调整解析契约，保持其既有展示直到逐一核对。
        return {key: getattr(work, key) for key in METRICS}
    return {key: getattr(work, key) if available.get(key) is True else None for key in METRICS}


def update_snapshot_totals(snapshot, works):
    values = [current_metrics(work) for work in works]
    available = {}
    for total, metric in TOTALS.items():
        complete = bool(values) and all(row[metric] is not None for row in values)
        available[total] = complete
        if complete:
            setattr(snapshot, total, sum(row[metric] for row in values))
    snapshot.metric_availability_json = json.dumps(available)


def current_totals(snapshot):
    try:
        available = json.loads(snapshot.metric_availability_json or "{}")
    except (TypeError, ValueError):
        available = {}
    if not isinstance(available, dict):
        available = {}
    return {key: getattr(snapshot, key) if available.get(key) is True else None for key in TOTALS}


def record_snapshot(session, work, captured_at: datetime, source: str):
    """只为明确记录了可用性的采集写快照，和作品更新一起提交。"""
    if not work.metric_availability_json:
        return
    session.flush()
    session.add(AccountWorkMetricSnapshot(
        account_id=work.account_id, work_id=work.id, platform=work.platform,
        captured_at=captured_at, source=source, read_users_start=work.read_users_start,
        read_users_end=work.read_users_end, **current_metrics(work),
    ))


def upsert_works(session, account_id, platform, items, captured_at, source):
    """批量更新同一账号，避免大账号逐条查询和反复刷新数据库。"""
    existing = {w.item_id: w for w in session.exec(
        select(AccountWork).where(AccountWork.account_id == account_id)).all()}
    updated = {}
    added = 0
    for data in items:
        item_id = data["item_id"]
        work = existing.get(item_id)
        if work is None:
            work = AccountWork(platform=platform, account_id=account_id,
                               fetched_at=captured_at, **data)
            existing[item_id] = work
            added += 1
        else:
            for key, value in data.items():
                if key in AccountWork.model_fields:
                    setattr(work, key, value)
            work.fetched_at = captured_at
        session.add(work)
        updated[item_id] = work
    session.flush()
    for work in updated.values():
        if work.metric_availability_json:
            session.add(AccountWorkMetricSnapshot(
                account_id=account_id, work_id=work.id, platform=platform,
                captured_at=captured_at, source=source, read_users_start=work.read_users_start,
                read_users_end=work.read_users_end, **current_metrics(work)))
    return added
