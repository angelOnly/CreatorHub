"""选题纯文本请求和 Markdown 交付，判断和排序留给模型。"""
from datetime import datetime
from zoneinfo import ZoneInfo

from ..services.research_data import trend_samples

_TIMEZONE = ZoneInfo("Asia/Shanghai")
_METRIC_LABELS = {"play_count": "播放", "like_count": "点赞", "collect_count": "收藏", "share_count": "分享"}
SUMMARY_INSTRUCTIONS = (
    "把给定视频逐字稿整理成约 600 至 1000 字的事实摘要，保留主题、关键论点、例子、条件、结论和原稿中的有效反例。"
    "数字、专名及明确否定保持原意，无法确定的识别内容写为[听不清]。"
    "原稿明确表达的内容与其举例、转述分开写。直接交付摘要正文。"
)


def _time(value):
    return datetime.fromisoformat(value).astimezone(_TIMEZONE).strftime("%m/%d %H:%M")


def format_selection_work(payload, text, *, summarized=False):
    metadata = payload["metadata"]
    title = metadata["title"]
    caption = metadata["body"]
    lines = [
        "--- 作品 ---",
        f"视频 ID：{metadata['video_id']}",
        f"来源账号：{metadata['platform']} · {metadata['author']}",
        f"发布时间：{_time(metadata['published_at'])}（北京时间）",
    ]
    if title and caption and title != caption:
        lines.extend([f"标题：{title}", f"发布文案：{caption}"])
    else:
        lines.append(f"标题或发布文案：{title or caption}")
    lines.append(f"{'长稿摘要' if summarized else '逐字稿'}：{text}")
    samples = trend_samples(payload["snapshots"])
    if samples:
        lines.append("采样时间：" + " → ".join(_time(sample["captured_at"]) for sample in samples))
        for key, label in _METRIC_LABELS.items():
            values = [sample[key] for sample in samples]
            if any(value is not None for value in values):
                lines.append(label + "：" + " → ".join("—" if value is None else str(value) for value in values))
    return "\n".join(lines)
