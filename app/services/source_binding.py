"""对标绑定只依赖本地信息，需联网的主页由浏览器进程独立识别。"""
import asyncio
import logging

from fastapi import HTTPException
from sqlalchemy import text
from sqlmodel import select

from app.db import get_session
from app.models import AccountRiskState, DouyinAccount, MonitorTarget
from app.platforms.bilibili.resolve import parse_creator as bili_creator
from app.platforms.channels.resolve import parse_creator as channels_creator
from app.platforms.douyin.resolve import parse_creator as douyin_creator
from app.platforms.kuaishou.resolve import parse_creator as ks_creator
from app.platforms.rednote.resolve import parse_creator as rednote_creator
from app.platforms.xhs.resolve import parse_creator as xhs_creator
from app.platforms.instagram import looks_like_ig_work, resolve_ig_user_target
from app.platforms.facebook import looks_like_facebook_post, resolve_facebook_user_target
from app.platforms.twitter import looks_like_twitter_tweet, resolve_twitter_user_target
from app.platforms.youtube import looks_like_youtube_video, resolve_youtube_channel_target
from app.platforms.tiktok.urls import parse_profile_reference
from app.services.account_profiles import _xhs_has_read_login_state
from app.platforms.rednote import has_web_session as rednote_session
from app.services.metadata import _clean_platform_target_input

log = logging.getLogger(__name__)


def local_creator(platform, home):
    """只调用同步解析器，短链和公开抖音号留给后台。"""
    if not home:
        return "", ""
    try:
        value = _clean_platform_target_input(home, platform)
    except (HTTPException, ValueError):
        # 交给后台按原解析规则返回逐条错误，不阻断同一份清单。
        return "", ""
    if platform in ("xhs", "rednote"):
        ref = (xhs_creator if platform == "xhs" else rednote_creator)(value)
        return (ref.user_id, ref.xsec_token) if ref else ("", "")
    uid = ""
    if platform == "douyin":
        uid = douyin_creator(value)
    elif platform == "bilibili":
        uid = bili_creator(value)
    elif platform == "shipinhao":
        uid = channels_creator(value).username
    elif platform == "kuaishou":
        uid = ks_creator(value)
    elif platform == "tiktok":
        uid = parse_profile_reference(value)
    elif platform == "instagram" and not looks_like_ig_work(value):
        uid = resolve_ig_user_target(value)
    elif platform == "facebook" and not looks_like_facebook_post(value):
        uid = resolve_facebook_user_target(value)
    elif platform == "twitter" and not looks_like_twitter_tweet(value):
        uid = resolve_twitter_user_target(value)
    elif platform == "youtube" and not looks_like_youtube_video(value):
        uid, _ = resolve_youtube_channel_target(value)
    return uid or "", ""


def readers_by_platform(session):
    readers = {}
    query = select(DouyinAccount).outerjoin(
        AccountRiskState, AccountRiskState.account_id == DouyinAccount.id
    ).where(DouyinAccount.status == "active", DouyinAccount.account_role != "publish",
            AccountRiskState.manual_review_required.is_not(True))
    for account in session.exec(query):
        if account.platform == "xhs" and not _xhs_has_read_login_state(account.storage_state):
            continue
        if account.platform == "rednote" and not rednote_session(account.storage_state):
            continue
        if account.platform in {"tiktok", "instagram", "twitter", "facebook", "youtube"}:
            if not (account.storage_state or account.creator_storage_state or account.cookie):
                continue
        readers.setdefault(account.platform, []).append(account.id)
    return readers


def configure_binding(target, readers, requested, reader=None):
    choices = readers.get(target.platform, [])
    if reader is not None and reader not in choices:
        raise HTTPException(422, "请选择同平台已登录且可采集的抓取账号")
    if reader is not None:
        target.account_id = reader
        target.rebind_required = False
    elif target.rebind_required:
        # 原清单再次导入时不能自动换用其他抓取源。
        return
    elif requested and not target.account_id and len(choices) == 1:
        target.account_id = choices[0]
    target.enabled = bool(requested and target.account_id and target.sec_uid)
    target.binding_pending = requested and not target.enabled
    if not target.sec_uid:
        target.last_error = ""


def pending_lookups():
    """登录和重启后从库中接续。同一抓取源每轮只发起一次联网识别。"""
    work = {}
    with get_session() as session:
        if not session.exec(select(MonitorTarget.id).where(MonitorTarget.binding_pending.is_(True)).limit(1)).first():
            return []
        # 与暂停、解绑及修改主页串行，读取后到提交前不执行任何网络操作。
        session.execute(text("BEGIN IMMEDIATE"))
        targets = session.exec(select(MonitorTarget).where(
            MonitorTarget.binding_pending.is_(True), MonitorTarget.target_kind == "creator",
            MonitorTarget.last_error == "",
            (MonitorTarget.account_id.is_(None) | (MonitorTarget.source_home != ""))
        ).order_by(MonitorTarget.id)).all()
        if not targets:
            return []
        readers = readers_by_platform(session)
        for target in targets:
            choices = readers.get(target.platform, [])
            if not target.account_id and len(choices) == 1:
                configure_binding(target, readers, True)
            if target.account_id in choices and not target.sec_uid and target.source_home:
                work.setdefault(target.account_id, (target.id, target.platform, target.source_home, target.account_id))
        session.commit()
    return list(work.values())


async def identify_source(tid, platform, home, reader):
    from app.api.monitors import TargetIn, resolve_monitor, _ensure_creator_monitor_available

    error = ""
    try:
        resolved = await resolve_monitor(TargetIn(platform=platform, url_or_secuid=home, account_id=reader))
        if not resolved[1]:
            error = "未能识别主页，请补充完整主页链接"
    except HTTPException as exc:
        if exc.status_code == 429 and (exc.headers or {}).get("Retry-After"):
            return
        error = str(exc.detail)[:400] or "未能识别主页"
    except Exception as exc:
        log.warning("对标 %s 识别失败：%s", tid, type(exc).__name__)
        error = "识别失败，请检查主页和登录状态后重试"
    with get_session() as session:
        # 联网期间可能发生暂停、换号、改主页或删除，旧结果不得重新启用订阅。
        session.execute(text("BEGIN IMMEDIATE"))
        target = session.get(MonitorTarget, tid)
        if not target or not target.binding_pending or target.sec_uid or (
                target.source_home, target.account_id) != (home, reader):
            return
        if not error:
            try:
                _ensure_creator_monitor_available(session, platform=platform, sec_uid=resolved[1],
                                                  account_id=reader, exclude_id=tid)
            except HTTPException as exc:
                error = str(exc.detail)
        if not error:
            _, target.sec_uid, target.xsec_token, target.nickname, target.avatar, _ = resolved
            target.enabled = True
            target.binding_pending = False
        target.last_error = error
        session.commit()


async def binding_loop():
    while True:
        try:
            work = await asyncio.to_thread(pending_lookups)
            await asyncio.gather(*(identify_source(*item) for item in work))
        except Exception:
            log.exception("对标绑定检查异常，下轮继续")
        await asyncio.sleep(5)
