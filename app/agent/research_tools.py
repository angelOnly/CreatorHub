"""研究工具的模型、HTTP 和本机 MCP 入口共用定义。"""
from itertools import zip_longest
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select

from ..db import get_session
from ..models import ResearchItem, ResearchRun, ResearchStep


class ResearchToolError(ValueError):
    pass


class RunArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1, max_length=80)


class PageArgs(RunArgs):
    cursor: str | None = Field(default=None, max_length=140)
    limit: int = Field(default=10, ge=1, le=50)


class ItemsArgs(PageArgs):
    kind: Literal["benchmark", "published", "comparison", "history", "observation"]


class ItemArgs(RunArgs):
    ref: str = Field(min_length=1, max_length=82)
    part: int = Field(default=1, ge=1)


class MediaArgs(PageArgs):
    ref: str = Field(min_length=1, max_length=82)


TOOLS = {
    "get_research_context": (RunArgs, "读取本轮任务、定位、规模和资料缺口。"),
    "list_research_items": (ItemsArgs, "分页列出冻结的研究材料。"),
    "get_research_item": (ItemArgs, "读取指定材料的逐字稿、采样或历史记录的一个分段。"),
    "get_research_media": (MediaArgs, "查看画面素材是否曾取得及文字线索。"),
}


def definitions():
    return [{"name": name, "description": description, "inputSchema": schema.model_json_schema()}
            for name, (schema, description) in TOOLS.items()]


def slices(value, units):
    return [value[offset:offset + units] for offset in range(0, len(value), units)]


def item_parts(item):
    payload = json.loads(item.payload_json)
    metadata = payload["metadata"]
    body = metadata.pop("body", "")
    streams = (slices(body, 1600), slices(payload["text"], 1600),
               slices(payload["segments"], 18), slices(payload["snapshots"], 16))
    rows = list(zip_longest(*streams)) or [(None, None, None, None)]
    return [{
        "ref": item.ref, "part": index, "parts": len(rows),
        "metadata": {**metadata, "body": caption or ""}, "text": text or "",
        "segments": segments or [], "snapshots": snapshots or [], "missing": payload["missing"],
    } for index, (caption, text, segments, snapshots) in enumerate(rows, 1)]


def _page(data, namespace, cursor, limit):
    start = 0
    if cursor is not None:
        prefix, _, offset = cursor.rpartition(":")
        if prefix != namespace or not offset.isascii() or not offset.isdecimal() or len(offset) > 8:
            raise ResearchToolError("游标不属于当前运行和材料类型")
        start = int(offset)
    end = start + limit
    return {"items": data[start:end], "total": len(data),
            "next_cursor": f"{namespace}:{end}" if end < len(data) else None}


def item_summary(item):
    payload = json.loads(item.payload_json)
    metadata = payload["metadata"]
    result = {key: metadata.get(key) for key in ("platform", "author", "title", "published_at", "type")}
    return {"ref": item.ref, "parts": len(item_parts(item)), "missing": payload["missing"], **result}


def read_tool(name, arguments, *, run_id=None, assigned=None):
    if name not in TOOLS:
        raise ResearchToolError("未开放此研究工具")
    request = TOOLS[name][0].model_validate(arguments)
    if run_id is not None and request.run_id != run_id:
        raise ResearchToolError("工具请求超出本轮资料")
    with get_session() as session:
        run = session.get(ResearchRun, request.run_id)
        if not run:
            raise ResearchToolError("研究任务不存在")
        if name == "get_research_context":
            return json.loads(run.context_json)
        if name == "list_research_items":
            if request.kind == "observation":
                records = session.exec(select(ResearchStep).where(
                    ResearchStep.run_id == run.id, ResearchStep.step.startswith("final:"),
                ).order_by(ResearchStep.step)).all()
                rows = [json.loads(record.payload_json) for record in records]
                rows = [row for row in rows if assigned is None or row["ref"] in assigned]
            else:
                items = session.exec(select(ResearchItem).where(
                    ResearchItem.run_id == run.id, ResearchItem.kind == request.kind,
                ).order_by(ResearchItem.ref)).all()
                rows = [item_summary(item) for item in items if assigned is None
                        or item.kind in {"history", "comparison"} or item.ref in assigned]
            return _page(rows, f"{run.id}:{request.kind}", request.cursor, request.limit)
        item = session.get(ResearchItem, (run.id, request.ref))
        if not item or (assigned is not None and item.kind not in {"history", "comparison"} and item.ref not in assigned):
            raise ResearchToolError("材料不存在或超出本阶段范围")
        if name == "get_research_media":
            return _page(json.loads(item.payload_json)["media"], f"{run.id}:{item.ref}:media",
                         request.cursor, request.limit)
        parts = item_parts(item)
        if request.part > len(parts):
            raise ResearchToolError("材料段号不存在")
        return parts[request.part - 1]
