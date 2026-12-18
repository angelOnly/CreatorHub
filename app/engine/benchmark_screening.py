"""对标列表初筛。模型只接收当前工作区的定位与新作品的公开文案。"""
import hashlib
import logging
from typing import Literal

from pydantic import BaseModel
from sqlmodel import select

from app.agent.providers import ModelError, ModelSession
from app.agent.research_config import read_model_config, resolve_model
from app.agent.research_skills import load_skill
from app.db import get_session
from app.engine.monitor_helpers import _monitor_content_matches
from app.models import BenchmarkExclusion
from app.services.research_data import dump, positioning

_LOG = logging.getLogger(__name__)


class Decision(BaseModel):
    id: str
    decision: Literal["keep", "exclude"]
    reason: str


class ScreeningResult(BaseModel):
    items: list[Decision]


async def _decide(config, skill, profile, items):
    prompt = dump({"positioning": profile, "items": items})
    turn = await ModelSession(config, skill, prompt).complete([])
    text = turn.text.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    decisions = ScreeningResult.model_validate_json(text).items
    # 缺项、串号或理由缺失时整批保留，不按数组位置猜测作品。
    if (turn.calls or [d.id for d in decisions] != [item["id"] for item in items]
            or any(not d.reason.strip() for d in decisions)):
        raise ValueError("初筛结果与作品不对应")
    return {d.id: d.reason.strip() for d in decisions if d.decision == "exclude"}


async def screen_items(platform, texts, limit):
    """texts 按采集顺序保存作品 ID 与 (标题, 文案)，返回允许继续采集的 ID。"""
    stats = {"filtered": 0, "ai_filtered": 0, "screening_note": ""}
    limit = limit or len(texts)
    if not texts:
        return set(), stats
    with get_session() as session:
        profile = positioning(session)
        if not profile["markdown"].strip():
            stats["screening_note"] = "未保存账号定位，未做 AI 初筛"
            return set(list(texts)[:limit]), stats
        cached = dict(session.exec(select(BenchmarkExclusion.aweme_id, BenchmarkExclusion.text_hash).where(
            BenchmarkExclusion.platform == platform,
            BenchmarkExclusion.positioning_version == profile["version"],
            BenchmarkExclusion.aweme_id.in_(list(texts)),
        )).all())

    # 改定位或改文案后，旧决定不能再用于当前作品。
    hashes = {key: hashlib.sha256(dump(pair).encode()).hexdigest() for key, pair in texts.items()}
    pending = [key for key in texts if hashes[key] != cached.get(key)]
    stats["ai_filtered"] = len(texts) - len(pending)
    kept = set()
    config = None
    offset = 0
    while offset < len(pending) and len(kept) < limit:
        # 被过滤的作品不占本轮新增名额。没有任何文字的作品直接保留。
        batch = pending[offset:offset + min(20, limit - len(kept))]
        offset += len(batch)
        items = [{"id": f"{platform}/{key}", "title": texts[key][0], "desc": texts[key][1]}
                 for key in batch if any(value.strip() for value in texts[key])]
        if not items:
            kept.update(batch)
            continue
        try:
            if config is None:
                route = read_model_config()
                if not route:
                    raise ValueError("未配置选题模型")
                config = resolve_model(route)
                skill, _, _ = load_skill("screening")
            excluded = await _decide(config, skill, profile, items)
        except (ValueError, ModelError, OSError) as exc:
            # 模型故障不能记成平台抓取失败，也不能让这批新闻消失。
            _LOG.warning("对标初筛未完成，保留未判定作品：%s", type(exc).__name__)
            stats["screening_note"] = "AI 初筛未完成，已保留未判定作品，请检查模型配置或响应"
            kept.update(batch)
            kept.update(pending[offset:offset + limit - len(kept)])
            break
        if excluded:
            with get_session() as session:
                for key in batch:
                    reason = excluded.get(f"{platform}/{key}")
                    if reason:
                        session.merge(BenchmarkExclusion(platform=platform, aweme_id=key,
                                      positioning_version=profile["version"], text_hash=hashes[key], reason=reason))
                session.commit()
        stats["ai_filtered"] += len(excluded)
        kept.update(key for key in batch if f"{platform}/{key}" not in excluded)
    stats["filtered"] = stats["ai_filtered"]
    return kept, stats


async def screen_candidates(platform, candidates, strategy, known=()):
    new = [aw for aw in candidates if aw.aweme_id not in known]
    eligible = [aw for aw in new if _monitor_content_matches(aw, strategy)]
    texts = {aw.aweme_id: (aw.title or "", aw.desc or "") for aw in eligible}
    kept, stats = await screen_items(platform, texts, strategy["max_items"])
    stats["filtered"] += len(new) - len(eligible)
    return [aw for aw in eligible if aw.aweme_id in kept], stats
