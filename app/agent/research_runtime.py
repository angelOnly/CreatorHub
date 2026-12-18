"""手动启动研究，保存已核对的交付，重启后等待用户继续。"""
import asyncio
from datetime import datetime
import hashlib
import json
import logging
from collections import Counter

from sqlalchemy import update
from sqlmodel import select

from ..db import get_session
from ..models import ContentRecord, MonitorTarget, ResearchItem, ResearchRun, ResearchStep, Topic, TopicWork
from ..services.research_data import active_benchmark_filters, dump, freeze_review, freeze_selection, iso
from .providers import ModelError, ModelSession
from .research_config import ResearchModel, model_signature, read_model_config, resolve_model
from .research_contracts import Evidence, MissingInput, result_schema
from .research_selection import SUMMARY_INSTRUCTIONS, format_selection_work
from .research_skills import instructions, load_skill
from .research_tools import definitions, item_parts, item_summary, read_tool, ResearchToolError

_LOG = logging.getLogger(__name__)
_running: dict[str, asyncio.Task] = {}
_MAX_ACTIVE = 2


class ResearchError(ValueError):
    pass


def public_run(run, detail=True):
    data = {
        "run_id": run.id, "kind": run.kind, "topic_id": run.topic_id, "status": run.status,
        "cutoff_at": iso(run.cutoff_at), "model": run.model, "error": run.error,
    }
    if detail:
        ctx = json.loads(run.context_json)
        data.update(window_start=ctx.get("window_start"), counts=ctx.get("counts"), gaps=ctx.get("gaps"),
                    stage=ctx.get("stage"), model_usage=ctx.get("model_usage"),
                    result=json.loads(run.result_json) if run.status == "completed" else None)
    return data


def start(run_id, *, brief="", topic_id=None, work_ids=()):
    kind = "review" if topic_id is not None else "selection"
    work_ids = sorted(set(work_ids))
    digest = hashlib.sha256(dump([kind, brief, topic_id, work_ids]).encode()).hexdigest()
    with get_session() as session:
        existing = session.get(ResearchRun, run_id)
        if existing:
            if existing.request_hash != digest:
                raise ResearchError("此请求编号已用于另一项研究")
            return public_run(existing)
        now = datetime.utcnow()
        run = ResearchRun(id=run_id, request_hash=digest, kind=kind, topic_id=topic_id, cutoff_at=now)
        session.add(run)
        if kind == "selection":
            context = freeze_selection(session, run, brief)
        else:
            topic = session.get(Topic, topic_id)
            if not topic or topic.state != "adopted":
                raise ResearchError("请选择已采用的选题")
            linked = set(session.exec(select(TopicWork.work_id).where(TopicWork.topic_id == topic_id)))
            if set(work_ids) - linked:
                raise ResearchError("复盘只接收此选题下已关联的本人作品")
            context = freeze_review(session, run, topic, work_ids or sorted(linked))
        run.context_json = dump(context)
        if context["target_refs"]:
            if len(_running) >= _MAX_ACTIVE:
                raise ResearchError("已有两项研究在运行，请等待其中一项完成")
            route = read_model_config()
            if route is None:
                raise ResearchError("请先保存选题与复盘专用的模型通道和模型 ID")
            cfg = resolve_model(route)
            if kind == "selection" and cfg.provider != "openai_compatible":
                raise ResearchError("选题需要使用支持默认输出长度的 Chat Completions 模型通道")
            run.route_json = route.model_dump_json()
            run.model_signature = model_signature(route, cfg)
            run.skill_hash = load_skill(kind)[2]
            run.model = route.model
        else:
            run.status = "no_material"
            if kind == "selection":
                if context["counts"]["eligible"]:
                    run.error = "已有入围视频，逐字稿就绪后即可生成选题"
                else:
                    run.error = ("近 72 小时暂无满足入围条件的对标视频" if context["counts"]["items"]
                                 else "近 72 小时暂无已采集的对标视频")
            else:
                run.error = "当前选题暂无已核实的发布作品"
        session.commit()
        session.refresh(run)
        return public_run(run)


def get_run(run_id):
    with get_session() as session:
        run = session.get(ResearchRun, run_id)
        if run is None:
            raise KeyError(run_id)
        data = public_run(run)
        data["steps_done"] = len(session.exec(select(ResearchStep.step).where(
            ResearchStep.run_id == run_id, ResearchStep.step.startswith("final:"),
        )).all())
        return data


def _status(run_id, before, after, *, error="", result=None):
    values = {"status": after, "error": error, "updated_at": datetime.utcnow()}
    if result is not None:
        values["result_json"] = dump(result)
    with get_session() as session:
        change = session.execute(update(ResearchRun).where(
            ResearchRun.id == run_id, ResearchRun.status.in_(before)
        ).values(**values))
        session.commit()
        return bool(change.rowcount)


def _check_frozen_config(run):
    route = ResearchModel.model_validate_json(run.route_json)
    cfg = resolve_model(route)
    skill = load_skill(run.kind)
    if model_signature(route, cfg) != run.model_signature or skill[2] != run.skill_hash:
        raise ResearchError("原任务使用的通道设置或技能已变更，请重新生成")
    return route, cfg, skill


def dispatch(run_id):
    if run_id not in _running:
        task = asyncio.create_task(_execute(run_id), name=f"research:{run_id}")
        _running[run_id] = task
        task.add_done_callback(lambda _: _running.pop(run_id, None))


def resume(run_id):
    with get_session() as session:
        run = session.get(ResearchRun, run_id)
        if not run:
            raise KeyError(run_id)
        if run.status not in ("interrupted", "failed", "canceled") or run_id in _running:
            raise ResearchError("此任务当前不可继续")
        if len(_running) >= _MAX_ACTIVE:
            raise ResearchError("已有两项研究在运行，请等待其中一项完成")
        if run.kind == "selection":
            # 旧任务续跑会重用已冻结的提示词，账号停用或删除后须重新选题。
            payloads = session.exec(select(ResearchItem.payload_json).where(
                ResearchItem.run_id == run.id, ResearchItem.kind == "benchmark",
            ))
            materials = [json.loads(payload)["metadata"] for payload in payloads]
            source_ids = {item.get("target_id") for item in materials}
            if session.exec(select(ContentRecord.id).where(
                ContentRecord.id.in_([item.get("content_id") for item in materials]),
                ContentRecord.archived.is_(True),
            )).first() is not None:
                raise ResearchError("本轮引用的对标作品已删除，请重新生成选题")
            enabled_ids = set(session.exec(select(MonitorTarget.id).where(
                MonitorTarget.id.in_(source_ids), *active_benchmark_filters(),
            )))
            if source_ids != enabled_ids:
                raise ResearchError("本轮引用的对标账号已停用或删除，请重新生成选题")
        _check_frozen_config(run)
    if _status(run_id, ("interrupted", "failed", "canceled"), "queued"):
        dispatch(run_id)
    return get_run(run_id)


def cancel(run_id):
    if not _status(run_id, ("queued", "running"), "canceled", error="已取消，已保存的步骤可继续"):
        get_run(run_id)
        raise ResearchError("此任务当前不可取消")
    if task := _running.get(run_id):
        task.cancel()
    return get_run(run_id)


def recover():
    with get_session() as session:
        session.execute(update(ResearchRun).where(ResearchRun.status.in_(("queued", "running"))).values(
            status="interrupted", error="上次运行中断，可从已完成步骤继续", updated_at=datetime.utcnow()))
        session.commit()


async def shutdown():
    tasks = list(_running.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _checkpoint(run_id, step, data=None):
    with get_session() as session:
        row = session.get(ResearchStep, (run_id, step))
        if row is not None:
            return json.loads(row.payload_json)
        if data is not None:
            if session.get(ResearchRun, run_id).status != "running":
                raise asyncio.CancelledError
            session.add(ResearchStep(run_id=run_id, step=step, payload_json=dump(data)))
            session.commit()
        return data


def _walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _validate(result, key, expected, delivered):
    data = result.model_dump()
    if key in data:
        rows = {row["ref"]: sorted(row["parts_seen"]) for row in data[key]}
        if rows != expected or len(rows) != len(data[key]):
            missing = sorted(set(expected) - set(rows))
            raise ResearchError("逐条编号或段号未覆盖分配范围" + (f"，缺少 {', '.join(missing)}" if missing else ""))
    for value in _walk(data):
        if not isinstance(value, dict):
            continue
        if set(value) == set(Evidence.model_fields):
            parts = delivered.get(value["ref"], {})
            if value["part"] is not None:
                selected = [parts[value["part"]]] if value["part"] in parts else []
            else:
                selected = list(parts.values())
            if not selected:
                raise ResearchError(f"引用越界或尚未读取 {value['ref']}")
            quote = value["quote"]
            if quote is not None and (not quote.strip() or not any(
                quote in text for part in selected for text in (
                    part["text"], part["metadata"].get("body", ""), part["metadata"].get("title") or "",
                    *(seg["text"] for seg in part["segments"]),
                )
            )):
                raise ResearchError(f"{value['ref']} 的原文引句无法定位")
            # 采样与逐字稿有独立分页，证据段号可指文字，同时引用同一作品其他页采样。
            available = {sample["id"] for part in parts.values() for sample in part["snapshots"]}
            if set(value["snapshot_ids"]) - available:
                raise ResearchError(f"{value['ref']} 引用了未读取或不属于该作品的采样")
        for refs_field in ("refs", "scope_refs"):
            if refs_field in value and any(ref not in delivered for ref in value[refs_field]):
                raise ResearchError("来源关系引用了未读取的作品")
    return data


def _parts_by_ref(parts):
    result = {}
    for part in parts:
        result.setdefault(part["ref"], {})[part["part"]] = part
    return result


def _fits(system, packet, route, cfg):
    # 以 UTF-8 字节数做保守估计，额外预留工具定义、回查和消息协议的空间。
    return len(system.encode()) + len(dump(packet).encode()) + cfg.max_output_tokens + 3000 <= route.context_tokens


def _prompt_packet(run_id, phase, ctx, parts, assigned, **extra):
    return {"run_id": run_id, "phase": phase, "assigned_refs": assigned,
            "packet": {"context": ctx, "items": parts, **extra}}


async def _complete(run, step, phase, route, cfg, skill, ctx, parts, expected, key, **extra):
    if (saved := _checkpoint(run.id, step)) is not None:
        return saved
    schema = result_schema(phase)
    system = instructions(skill, phase, schema)
    prior = extra.pop("prior_parts", ())
    packet = _prompt_packet(run.id, phase, ctx, parts, expected, **extra)
    if not _fits(system, packet, route, cfg):
        raise ResearchError("本步资料超出模型上下文，请选择容量更大的模型重新分析")
    delivered = _parts_by_ref([*prior, *parts])
    assigned = set(delivered) | set(expected)
    model = ModelSession(cfg, system, dump(packet))
    correction = ""
    for _ in range(cfg.max_rounds):
        turn = await model.complete(definitions())
        if turn.calls:
            results = []
            for call in turn.calls:
                try:
                    answer = read_tool(call.name, call.arguments, run_id=run.id, assigned=assigned)
                    if call.name == "get_research_item":
                        delivered.setdefault(answer["ref"], {})[answer["part"]] = answer
                except ResearchToolError as exc:
                    answer = {"tool_error": str(exc)}
                except ValueError:
                    answer = {"tool_error": "研究工具参数格式无效"}
                results.append((call, answer))
            # 历史和工具回复继续计入上下文，不能静默截断。
            if not _fits(system, [model.history, [answer for _, answer in results]], route, cfg):
                raise ResearchError("补读内容超出模型上下文，本步已停止")
            model.add_results(results)
            continue
        try:
            text = turn.text.strip()
            if text.startswith("\u0060\u0060\u0060json") and text.endswith("\u0060\u0060\u0060"):
                text = text[7:-3].strip()
            result = schema.model_validate_json(text).root
            if isinstance(result, MissingInput):
                raise ResearchError("模型报告资料未到齐，请核对分配范围后继续")
            checked = _validate(result, key, expected, delivered)
        except ValueError as exc:
            if correction:
                raise ResearchError(correction) from exc
            correction = str(exc) if isinstance(exc, ResearchError) else "模型输出未符合本阶段 JSON 格式"
            message = {"role": "user", "content": f"资料已保留。修正以下交付错误并重交完整 JSON。{correction}"}
            if not _fits(system, [model.history, message], route, cfg):
                raise ResearchError(correction) from exc
            model.history.append(message)
            continue
        return _checkpoint(run.id, step, checked)
    raise ResearchError(correction or "工具调用轮次用完，已保存此前完成的步骤")


def _selection_state(run_id, ctx):
    with get_session() as session:
        run = session.get(ResearchRun, run_id)
        if run.status != "running":
            raise asyncio.CancelledError
        run.context_json = dump(ctx)
        run.updated_at = datetime.utcnow()
        session.add(run)
        session.commit()


async def _selection_text(run_id, ctx, route, cfg, system, prompt, *, phase):
    reserve = min(cfg.max_output_tokens, route.context_tokens // 4) + 3000
    if len(system.encode()) + len(prompt.encode()) + reserve > route.context_tokens:
        raise ResearchError("选题资料超过当前模型上下文，可在设置中选择容量更大的模型")
    model = ModelSession(cfg, system, prompt, omit_output_limit=True)
    try:
        turn = await model.complete([])
    except ModelError as exc:
        ctx.setdefault("model_usage", []).append({
            "phase": phase, "usage": (exc.telemetry or {}).get("usage"), "finish_reason": exc.finish_reason,
        })
        _selection_state(run_id, ctx)
        if exc.finish_reason == "length":
            raise ResearchError("模型输出未完成，上游按长度截断了回复") from exc
        raise
    ctx.setdefault("model_usage", []).append({
        "phase": phase, "usage": turn.telemetry.get("usage"),
        "finish_reason": turn.telemetry.get("finish_reason"),
    })
    _selection_state(run_id, ctx)
    if turn.calls or not turn.text.strip():
        raise ResearchError("模型未交付有效正文")
    return turn.text


async def _prepare_selection(run, ctx, route, cfg, items):
    excluded = Counter(ctx["counts"]["excluded"])
    works = []
    for ref in ctx["target_refs"]:
        payload = json.loads(items[ref].payload_json)
        raw = payload["text"].strip()
        if not raw:
            excluded["pending_transcript"] += 1
            continue
        long = len("".join(raw.split())) > 2500
        text = raw
        if long:
            fingerprint = hashlib.sha256(raw.encode()).hexdigest()
            step = f"summary:{ref}:{fingerprint}"
            try:
                saved = _checkpoint(run.id, step)
                if saved is None:
                    ctx["stage"] = "summarizing"
                    _selection_state(run.id, ctx)
                    summary = await _selection_text(run.id, ctx, route, cfg, SUMMARY_INSTRUCTIONS, raw,
                                                    phase="summary")
                    saved = _checkpoint(run.id, step, {"text": summary})
                text = saved["text"]
            except (ResearchError, ModelError):
                excluded["summary_failed"] += 1
                continue
        works.append(format_selection_work(payload, text, summarized=long))
    ctx["counts"]["excluded"] = dict(excluded)
    _selection_state(run.id, ctx)
    if not works:
        return None
    prompt = "账号定位\n" + (ctx["positioning"]["markdown"].strip() or "未填写")
    if ctx["brief"]:
        prompt += "\n\n本轮要求\n" + ctx["brief"].strip()
    prompt += "\n\n" + "\n\n".join(works)
    return _checkpoint(run.id, "selection:input",
                       {"prompt": prompt, "sent": len(works), "excluded": dict(excluded)})


async def _analyze_selection(run, ctx, route, cfg, skill, items):
    frozen = _checkpoint(run.id, "selection:input")
    if frozen is None:
        frozen = await _prepare_selection(run, ctx, route, cfg, items)
    if frozen is None:
        return None
    ctx["stage"] = "selecting"
    ctx["counts"].update(sent=frozen["sent"], excluded=frozen["excluded"])
    _selection_state(run.id, ctx)
    markdown = await _selection_text(run.id, ctx, route, cfg, skill[0], frozen["prompt"], phase="selection")
    return {"markdown": markdown}


async def _analyze_review(run, ctx, route, cfg, skill, items):
    key = "versions"
    target_groups = [item_parts(items[ref]) for ref in ctx["target_refs"]]
    all_parts = [part for group in target_groups for part in group]
    expected = {ref: sorted(parts) for ref, parts in _parts_by_ref(all_parts).items()}
    history = [item_summary(item) for item in items.values() if item.kind in {"history", "comparison"}]
    history_parts = [part for item in items.values() if item.kind == "history" for part in item_parts(item)]
    full_prompt = _prompt_packet(run.id, "complete", ctx, [*all_parts, *history_parts], expected,
                                 available_history=history)
    system = instructions(skill, "complete", result_schema("complete"))
    if _fits(system, full_prompt, route, cfg) and len(expected) * 360 + 900 <= cfg.max_output_tokens:
        return await _complete(run, "complete", "complete", route, cfg, skill, ctx,
                               [*all_parts, *history_parts], expected, key, available_history=history)

    rows = []
    for parts in target_groups:
        ref = parts[0]["ref"]
        result = _checkpoint(run.id, f"final:{ref}")
        if result is None:
            try:
                result = (await _complete(run, f"observe:{ref}", "observe", route, cfg, skill,
                                          ctx, parts, {ref: expected[ref]}, key))[key][0]
            except ResearchError:
                system = instructions(skill, "observe", result_schema("observe"))
                if len(parts) < 2 or _fits(system, _prompt_packet(
                    run.id, "observe", ctx, parts, {ref: expected[ref]}), route, cfg):
                    raise
                partials = [
                    (await _complete(run, f"observe:{ref}:{part['part']}", "observe", route, cfg, skill,
                                     ctx, [part], {ref: [part["part"]]}, key))[key][0]
                    for part in parts
                ]
                result = (await _complete(run, f"merge:{ref}", "observe", route, cfg, skill,
                                          ctx, [], {ref: expected[ref]}, key, prior_parts=parts,
                                          partial_observations=partials))[key][0]
            _checkpoint(run.id, f"final:{ref}", result)
        rows.append(result)
    merged = await _complete(run, "synthesize", "synthesize", route, cfg, skill, ctx, [],
                             {}, key, prior_parts=all_parts, assigned_observations=rows,
                             available_history=history)
    merged[key] = rows
    return merged


async def _analyze(run):
    route, cfg, skill = _check_frozen_config(run)
    ctx = json.loads(run.context_json)
    with get_session() as session:
        items = {row.ref: row for row in session.exec(select(ResearchItem).where(ResearchItem.run_id == run.id))}
    if run.kind == "selection":
        return await _analyze_selection(run, ctx, route, cfg, skill, items)
    return await _analyze_review(run, ctx, route, cfg, skill, items)


async def _execute(run_id):
    if not _status(run_id, ("queued",), "running"):
        return
    try:
        with get_session() as session:
            run = session.get(ResearchRun, run_id)
        result = await _analyze(run)
        if result is None:
            _status(run_id, ("running",), "no_material", error="暂无符合条件且资料齐全的视频")
        else:
            _status(run_id, ("running",), "completed", result=result)
    except asyncio.CancelledError:
        _status(run_id, ("running",), "interrupted", error="运行已中断，可从已完成步骤继续")
        raise
    except (ResearchError, ModelError) as exc:
        _status(run_id, ("running",), "failed", error=str(exc))
    except ValueError:
        _status(run_id, ("running",), "failed", error="模型通道或研究配置已失效，请核对设置")
    except Exception:
        _LOG.exception("研究任务执行失败 %s", run_id)
        _status(run_id, ("running",), "failed", error="研究任务执行失败，请核对服务日志")
