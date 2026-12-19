"""用已有下载和转写队列提前准备对标作品的逐字稿。"""
from collections import Counter
from datetime import datetime
import logging

from app.db import get_session
from app.engine.monitor_helpers import _monitor_terms, _should_download_monitor_aweme
from app.risk import OperationKind
from app.services.research_data import preparation_gap, selection_inputs
from app.transcript.config import resolve_runtime_asr
from app.transcript.media_prep import MediaPrepError, resolve_record_local_files
from app.transcript.pipeline import enqueue_extract

_LOG = logging.getLogger(__name__)


def preparation_status():
    with get_session() as session:
        eligible, _, _ = selection_inputs(session, datetime.utcnow())
        gaps = Counter(preparation_gap(record, transcript) for record, _, transcript in eligible)
    return {"eligible": len(eligible), "ready": gaps[None], "transcribing": gaps["transcribing"],
            "downloading": gaps["downloading_media"],
            "waiting": gaps["pending_transcript"] + gaps["missing_media"],
            "failed": gaps["download_failed"] + gaps["transcript_failed"]}


def prepare_benchmarks(engine=None):
    """浏览器进程只安排下载，内容进程只领取本地可转写的作品。"""
    with get_session() as session:
        eligible, _, _ = selection_inputs(session, datetime.utcnow())
        pending = [(record, target, transcript) for record, target, transcript in eligible
                   if (transcript is None or transcript.status == "done")
                   and preparation_gap(record, transcript) not in {None, "download_failed", "downloading_media"}]
    if not pending:
        return
    try:
        asr = resolve_runtime_asr()
    except ValueError:
        asr = {}
    asr_available = asr.get("mode") == "openai_whisper" and bool(asr.get("base_url"))

    download_ids = []
    account_gate = {}
    for record, target, transcript in pending:
        if (transcript and transcript.raw_transcript) or resolve_record_local_files("monitor", record):
            if engine is None and ((transcript and transcript.raw_transcript) or asr_available):
                try:
                    enqueue_extract(source_kind="monitor", source_id=record.id, include_comments=False, raw_only=True)
                except (ValueError, MediaPrepError) as exc:
                    _LOG.info("对标作品 %s 暂未加入转写队列：%s", record.id, type(exc).__name__)
        elif engine is not None and target.account_id and record.media_json and _should_download_monitor_aweme(
            record, auto_download=target.download_enabled, media_filter=target.media_filter,
            download_keywords=_monitor_terms(target.download_keywords),
        ):
            if target.account_id not in account_gate:
                # 下载已取得的媒体地址沿用原队列。若必须重新读详情，下载器仍会执行账号读取规则。
                decision = engine.risk.preflight(target.account_id, OperationKind.READ_LIGHT)
                account_gate[target.account_id] = decision.allowed or decision.signal == "kind_gap"
            if account_gate[target.account_id]:
                download_ids.append(record.id)
    if download_ids:
        engine.enqueue_batch_content_downloads(download_ids, interactive=False)
