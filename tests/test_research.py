"""用隔离 SQLite 和兼容协议替身验收选题到复盘。"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from fastapi import FastAPI
import httpx
from sqlmodel import select

from app.api import topics
from app.agent import research_runtime, research_tools
from app.agent.config import SettingsUpdate, activate_channel, save_channel
from app.agent.providers import ModelError, ModelSession, Turn
from app.agent.research_config import ResearchModel, read_model_config, resolve_model, save_model_config, seed_research_model
from app.db import get_session, init_db
from app.models import (
    AccountWork, AccountWorkMetricSnapshot, BenchmarkMetricSnapshot, ContentRecord,
    ContentTranscript, DouyinAccount, MonitorTarget, Topic,
)
from app.platforms.douyin.extract import PUBLIC_WORKS_METRIC_SOURCE
from app.services import benchmark_preparation


def sse(delta, finish):
    row = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=f"data: {json.dumps(row)}\n\ndata: [DONE]\n\n")


def result_for_review(packet):
    rows = [{"ref": ref, "parts_seen": parts, "execution": "执行观察", "performance": "同口径待比较",
             "evidence": [], "comparisons": [], "against": "", "limits": []}
            for ref, parts in packet["assigned_refs"].items()]
    return {"versions": rows, "conclusion": "已有发布，等待更多对照", "hypotheses": [],
            "lessons": [], "positioning_suggestions": [], "limitations": []}


CANDIDATE = """**优先实测**：同一条件下比较两个方案。

- 先展示结果
- 再解释差异
  保留缩进和结尾换行。

参考作品：`douyin/10001`
"""


class ResearchTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.engine = init_db(str(Path(self.temp.name) / "isolated.db"))
        app = FastAPI()
        app.include_router(topics.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18766")

    async def asyncTearDown(self):
        await research_runtime.shutdown()
        await self.client.aclose()
        self.engine.dispose()
        self.temp.cleanup()

    def seed(self):
        now = datetime.now(timezone.utc)
        with get_session() as session:
            source = MonitorTarget(sec_uid="test", nickname="作者甲")
            other = MonitorTarget(platform="xhs", sec_uid="other", nickname="作者乙")
            session.add_all([source, other])
            session.flush()
            works = [
                ContentRecord(target_id=source.id, aweme_id="10001", desc="原始发布文案",
                              create_time=int((now - timedelta(hours=72) + timedelta(seconds=45)).timestamp())),
                ContentRecord(target_id=source.id, aweme_id="old", desc="窗外高点赞", like_count=99_999,
                              create_time=int((now - timedelta(hours=72, seconds=10)).timestamp())),
                ContentRecord(target_id=other.id, platform="xhs", aweme_id="other", desc="另一平台可用",
                              create_time=int(now.timestamp())),
                ContentRecord(target_id=source.id, aweme_id="100", desc="恰好一百",
                              create_time=int(now.timestamp())),
                ContentRecord(target_id=source.id, aweme_id="200", desc="未取得点赞",
                              create_time=int(now.timestamp())),
            ]
            session.add_all(works)
            session.flush()
            ref = f"b{works[0].id}"
            for index, text in ((0, "原始逐字稿结尾"), (2, "另一平台的逐字稿")):
                session.add(ContentTranscript(source_kind="monitor", source_id=works[index].id,
                                             status="done", extract_source="asr_api", raw_transcript=text,
                                             corrected_transcript=text,
                                             structured_json='{"comment_digest":"排除项"}'))
            for index, hours in enumerate((30, 24, 11, 6, 3, 1, 0)):
                session.add(BenchmarkMetricSnapshot(content_id=works[0].id,
                    captured_at=(now - timedelta(hours=hours)).replace(tzinfo=None),
                    source=PUBLIC_WORKS_METRIC_SOURCE, play_count=0, share_count=0,
                    like_count=101+index, collect_count=1))
            for index, liked in ((1, 99_999), (2, 101), (3, 100)):
                session.add(BenchmarkMetricSnapshot(content_id=works[index].id, captured_at=now.replace(tzinfo=None),
                                                   source="实采", like_count=liked))
            account = DouyinAccount(nickname="自己的账号", sec_uid="mine")
            session.add(account)
            session.flush()
            own = AccountWork(account_id=account.id, item_id="real-live", desc="实际发布",
                              create_time=int(now.timestamp()), fetched_at=now.replace(tzinfo=None))
            session.add(own)
            session.flush()
            session.add(AccountWorkMetricSnapshot(account_id=account.id, work_id=own.id, platform="douyin",
                                                  play_count=12, comment_count=999))
            session.commit()
            return ref, own.id

    def configure_model(self):
        research = save_channel(SettingsUpdate(base_url="https://research.example", model="channel-default",
                                               max_output_tokens=4096), create=True)["channel"]
        activate_channel(save_channel(SettingsUpdate(base_url="https://chat.example", model="chat-only",
                                                      enabled=True), create=True)["channel"]["id"])
        save_model_config(ResearchModel(channel_id=research["id"], model="research-only", context_tokens=128_000))

    async def test_screening_keeps_unresolved_works(self):
        from app.engine.benchmark_screening import screen_items
        self.configure_model()
        texts = {"1": ("", "这算啥事"), "2": ("", "家居好物")}
        with patch.object(ModelSession, "complete") as model:
            kept, _ = await screen_items("douyin", texts, 0)
            self.assertEqual(kept, set(texts))
            model.assert_not_called()
            await self.client.put("/api/me/positioning", json={"version": 0, "markdown": "民生解读"})
            # 故意返回缺项和错号，避免模型把不相干的过滤决定套到本批作品上。
            model.return_value = Turn(text='{"items":[{"id":"douyin/3","decision":"exclude","reason":"广告"}]}')
            kept, stats = await screen_items("douyin", texts, 0)
            self.assertEqual(kept, set(texts))
            self.assertTrue(stats["screening_note"])
            model.side_effect = ModelError("服务暂时不可用")
            kept, stats = await screen_items("douyin", texts, 1)
            self.assertEqual(kept, {"1"})
            self.assertTrue(stats["screening_note"])
            self.assertEqual(model.await_count, 2)

    async def test_preset_reports_missing_credentials_and_preserves_saved_key(self):
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}):
            seed_research_model()
            info = (await self.client.get("/api/research/model")).json()
            self.assertEqual(info["model"], "deepseek-v4-flash")
            body = {"model": info["model"], "base_url": info["base_url"]}
            self.assertFalse(info["key_set"])
            self.assertIn("API Key", (await self.client.post("/api/research/model/test", json=body)).json()["detail"])
            saved = await self.client.put("/api/research/model", json={
                **body, "api_key":"test-credential-never-returned",
            })
            self.assertTrue(saved.json()["key_set"], saved.text)
            self.assertNotIn("test-credential-never-returned", saved.text)
            changed = {**body, "base_url": "https://other.example", "model": "other"}
            for method, path in [("post", "/test"), ("put", "")]:
                res = await getattr(self.client, method)("/api/research/model" + path, json=changed)
                self.assertIn("重新填写", res.json()["detail"])
            self.assertEqual(read_model_config().model, body["model"])
            saved = await self.client.put("/api/research/model", json={**body, "model": "new-model"})
            self.assertEqual(saved.json()["model"], "new-model")
            seed_research_model()
            self.assertEqual(resolve_model(read_model_config()).api_key, "test-credential-never-returned")

    async def test_full_workflow_and_mcp_data_shape(self):
        ref, own_id = self.seed()
        self.configure_model()
        calls = []
        local_video = Path(self.temp.name) / "reference.mp4"
        local_video.write_bytes(b"media")
        with get_session() as session:
            record = session.exec(select(ContentRecord).where(ContentRecord.aweme_id == "10001")).one()
            record.local_path = str(local_video)
            record_id = record.id
            session.add(record)
            session.commit()

        def provider(request):
            body = json.loads(request.content)
            calls.append(body)
            self.assertEqual(body["model"], "research-only")
            self.assertEqual(request.url.host, "research.example")
            self.assertTrue(body["stream"])
            text = body["messages"][1]["content"]
            if "tools" not in body:
                self.assertNotIn("max_tokens", body)
                instructions = body["messages"][0]["content"]
                self.assertIn("只交付 3 至 5 个 Markdown 候选题", instructions)
                self.assertIn("最后一题的参考视频 ID 写完即结束", instructions)
                self.assertIn("逐字稿：原始逐字稿结尾", text)
                self.assertIn("点赞：101 → 102 → 104 → 107", text)
                self.assertIn("分享：0 → 0 → 0 → 0", text)
                self.assertNotIn("播放：", text)
                self.assertIn("视频 ID：xhs/other", text)
                for omitted in ("窗外高点赞", "恰好一百", "未取得点赞", "排除项", "\"assigned_refs\""):
                    self.assertNotIn(omitted, text)
                return sse({"content": CANDIDATE}, "stop")
            packet = json.loads(text)
            self.assertEqual(packet["packet"]["context"]["kind"], "review")
            return sse({"content": json.dumps(result_for_review(packet), ensure_ascii=False)}, "stop")

        original = httpx.AsyncClient
        with patch("app.agent.providers.httpx.AsyncClient",
                   side_effect=lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(provider))):
            started = await self.client.post("/api/topic-runs", json={"request_id": "sample"})
            self.assertEqual(started.status_code, 202, started.text)
            await research_runtime._running["sample"]
            done = (await self.client.get("/api/topic-runs/sample")).json()
            self.assertEqual(done["status"], "completed", done)
            self.assertEqual(done["counts"]["sent"], 2)
            self.assertEqual(done["counts"]["excluded"], {"low_likes": 1, "missing_likes": 1, "missing_text": 0})
            self.assertEqual(done["result"], {"markdown": CANDIDATE})
            self.assertEqual(set(done["reference_videos"]), {ref})
            self.assertEqual(done["reference_videos"][ref]["local_video"], f"/api/contents/{record_id}/local-media")
            replay = await self.client.post("/api/topic-runs", json={"request_id": "sample"})
            self.assertEqual(replay.json()["status"], "completed")
            self.assertEqual(len(calls), 1)
            discover = research_tools.read_tool("list_research_items", {
                "run_id": "sample", "kind": "benchmark", "limit": 1,
            })
            self.assertEqual(discover["total"], 2)
            self.assertTrue(discover["next_cursor"])
            item = research_tools.read_tool("get_research_item", {"run_id": "sample", "ref": ref})
            self.assertEqual(len(item["snapshots"]), 7)
            self.assertIsNone(item["snapshots"][0]["play_count"])
            # 已入库的历史选题仍可关联作品并复盘。
            with get_session() as session:
                candidate = {"question": "公开材料实测", "why_now": "已有内容和数据可作为试拍参考。",
                             "angle": "对照", "support": [{"ref": ref, "video_id": "douyin/10001"}]}
                session.add(Topic(run_id="sample", candidate_index=0, state="adopted",
                                  snapshot_json=json.dumps({"candidate": candidate})))
                session.commit()
            saved = (await self.client.get("/api/topics")).json()[0]
            self.assertEqual(saved["candidate"]["why_now"], "已有内容和数据可作为试拍参考。")
            self.assertEqual(saved["reference_videos"][ref]["local_video"], f"/api/contents/{record_id}/local-media")
            local_video.unlink()
            saved = (await self.client.get("/api/topics")).json()[0]
            self.assertIsNone(saved["reference_videos"][ref]["local_video"])
            url = f"/api/topics/{saved['id']}"
            no_work = await self.client.post(url + "/reviews", json={"request_id": "empty"})
            self.assertEqual(no_work.json()["status"], "no_material")
            linked = await self.client.post(url + "/works", json={"work_id": own_id})
            self.assertEqual(linked.json()["work_ids"], [own_id])
            review = await self.client.post(url + "/reviews", json={"request_id": "actual"})
            self.assertEqual(review.status_code, 202, review.text)
            await research_runtime._running["actual"]
            self.assertEqual(research_runtime.get_run("actual")["status"], "completed")
            self.assertNotIn("comment_count", str(calls[-1]))

    async def test_retry_uses_frozen_prompt_after_truncation(self):
        self.seed()
        self.configure_model()
        prompts = []

        async def simulate(model, _):
            prompts.append(model.history[1]["content"])
            if len(prompts) == 1:
                raise ModelError("模型长度截断", finish_reason="length")
            return Turn(text=CANDIDATE)

        with patch.object(research_runtime.ModelSession, "complete", new=simulate):
            first = await self.client.post("/api/topic-runs", json={"request_id": "retry"})
            await research_runtime._running["retry"]
            broken = research_runtime.get_run("retry")
            self.assertEqual(broken["status"], "failed")
            self.assertIn("上游按长度截断", broken["error"])
            with get_session() as session:
                row = session.get(ContentTranscript, 1)
                row.raw_transcript = "本次重采的内容"
                session.add(row)
                source = session.exec(select(MonitorTarget).where(MonitorTarget.sec_uid == "test")).one()
                source_id = source.id
                source.enabled = False
                session.commit()
            refused = await self.client.post("/api/topic-runs/retry/resume")
            self.assertEqual(refused.status_code, 409)
            self.assertIn("请重新生成选题", refused.json()["detail"])
            self.assertEqual(len(prompts), 1)
            with get_session() as session:
                session.get(MonitorTarget, source_id).enabled = True
                session.get(ContentRecord, 1).archived = True
                session.commit()
            removed = await self.client.post("/api/topic-runs/retry/resume")
            self.assertEqual(removed.status_code, 409)
            self.assertIn("作品已删除", removed.json()["detail"])
            with get_session() as session:
                session.get(ContentRecord, 1).archived = False
                session.commit()
            second = await self.client.post("/api/topic-runs/retry/resume")
            self.assertEqual(second.status_code, 202, second.text)
            self.assertEqual(first.json()["cutoff_at"], second.json()["cutoff_at"])
            await research_runtime._running["retry"]
            self.assertEqual(research_runtime.get_run("retry")["status"], "completed")
            self.assertEqual(prompts[0], prompts[1])

    async def test_empty_window_does_not_need_model_or_call_out(self):
        response = await self.client.post("/api/topic-runs", json={"request_id": "empty"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "no_material")
        self.assertNotIn("empty", research_runtime._running)

    async def test_missing_media_skips_paid_call(self):
        self.seed()
        self.configure_model()
        with get_session() as session:
            transcripts = session.exec(select(ContentTranscript)).all()
            for row in transcripts:
                session.delete(row)
            work = session.exec(select(ContentRecord).where(ContentRecord.aweme_id == "10001")).one()
            work.download_status = "failed"
            session.add(work)
            session.commit()
        with patch.object(research_runtime.ModelSession, "complete", side_effect=AssertionError("没有逐字稿不应生成")) as call:
            response = await self.client.post("/api/topic-runs", json={"request_id": "no-media"})
            self.assertEqual(response.status_code, 202, response.text)
            self.assertNotIn("no-media", research_runtime._running)
            done = research_runtime.get_run("no-media")
            self.assertEqual(done["status"], "no_material")
            self.assertEqual(done["counts"]["eligible"], 2)
            self.assertEqual(done["counts"]["excluded"]["download_failed"], 1)
            self.assertEqual(done["counts"]["excluded"]["missing_media"], 1)
            call.assert_not_called()

    async def test_old_transcript_can_retry_correction_without_overwriting_analysis(self):
        from app.transcript import pipeline
        self.seed()
        with get_session() as session:
            old = session.get(ContentTranscript, 1)
            old.corrected_transcript = ""
            old.polished_text = "原有分析"
            old.analysis_preset = "viral_breakdown"
            old.structured_json = '{"summary":"原有摘要"}'
            session.add(old)
            session.commit()
        with patch.object(pipeline, "proofread_transcript", side_effect=ValueError("模型不可用")):
            first = pipeline.enqueue_extract(source_kind="monitor", source_id=1, raw_only=True)
            failed = await pipeline.wait_for_extract(first["transcript"]["id"])
            self.assertEqual(failed.status, "failed")
            self.assertEqual(failed.raw_transcript, "原始逐字稿结尾")
            self.assertEqual(failed.error, "模型不可用")
        with patch.object(pipeline, "proofread_transcript", return_value=("修正后的简体逐字稿", "test")):
            second = pipeline.enqueue_extract(source_kind="monitor", source_id=1, raw_only=True)
            result = await pipeline.wait_for_extract(second["transcript"]["id"])
        self.assertEqual(result.status, "done")
        self.assertEqual(result.corrected_transcript, "修正后的简体逐字稿")
        self.assertEqual(result.polished_text, "原有分析")
        self.assertEqual(result.analysis_preset, "viral_breakdown")
        self.assertEqual(json.loads(result.structured_json)["summary"], "原有摘要")

    async def test_selection_uses_ready_material_without_waiting_for_transcription(self):
        self.seed()
        self.configure_model()
        with get_session() as session:
            row = session.get(ContentTranscript, 2)
            row.status, row.raw_transcript, row.extract_source = "queued", "", ""
            session.add(row)
            session.commit()

        async def simulate(model, _):
            prompt = model.history[1]["content"]
            self.assertIn("douyin/10001", prompt)
            self.assertNotIn("xhs/other", prompt)
            return Turn(text=CANDIDATE)

        with (patch.object(research_runtime.ModelSession, "complete", new=simulate),
              patch("app.transcript.pipeline.enqueue_extract", side_effect=AssertionError("选题不发起转写"))):
            response = await self.client.post("/api/topic-runs", json={"request_id": "use-ready"})
            self.assertEqual(response.status_code, 202, response.text)
            await research_runtime._running["use-ready"]
        done = research_runtime.get_run("use-ready")
        self.assertEqual(done["status"], "completed", done)
        self.assertEqual((done["counts"]["ready"], done["counts"]["sent"]), (1, 1))
        self.assertEqual(done["counts"]["excluded"]["transcribing"], 1)

    async def test_prepares_after_likes_cross_threshold_and_reuses_long_summary(self):
        self.seed()
        self.configure_model()
        audio = Path(self.temp.name) / "video.mp4"
        audio.write_bytes(b"media")
        with get_session() as session:
            record = session.exec(select(ContentRecord).where(ContentRecord.aweme_id == "10001")).one()
            record.media_json = '[{"url":"https://media.example/clip.mp4"}]'
            record_id = record.id
            session.add(record)
            target = session.get(MonitorTarget, record.target_id)
            account = session.exec(select(DouyinAccount)).first()
            target.enabled, target.account_id = True, account.id
            session.add(target)
            session.delete(session.get(ContentTranscript, 1))
            session.add(BenchmarkMetricSnapshot(content_id=record_id, captured_at=datetime.utcnow(),
                                                source=PUBLIC_WORKS_METRIC_SOURCE, like_count=80))
            session.commit()
        phases = []

        async def simulate(model, _):
            content = model.history[1]["content"]
            if content.startswith("较长的原文"):
                phases.append("summary")
                return Turn(text="现场数据与实测条件")
            phases.append("selection")
            self.assertIn("长稿摘要：现场数据与实测条件", content)
            if phases.count("selection") == 1:
                raise ModelError("测试恢复")
            return Turn(text=CANDIDATE)

        from app.transcript import pipeline
        from app.transcript.media_prep import AudioChunk
        asr = {"mode": "openai_whisper", "base_url": "http://whisper", "model": "tiny"}
        chunks = [AudioChunk(path=audio, offset=0, duration=3, size_bytes=5)]
        engine = SimpleNamespace(risk=SimpleNamespace(preflight=lambda *_: SimpleNamespace(allowed=True)),
                                 enqueue_batch_content_downloads=Mock())
        with (
            patch.object(benchmark_preparation, "resolve_runtime_asr", return_value=asr),
            patch.object(pipeline, "extract_embedded_soft_subtitle", return_value=[]),
            patch.object(pipeline, "extract_and_slice_audio", return_value=(chunks, 3, True)),
            patch.object(pipeline, "resolve_runtime_asr", return_value=asr),
            patch.object(pipeline, "transcribe_audio_chunks", return_value={"text": "较长的原文" * 550}) as speech,
            patch.object(pipeline, "proofread_transcript", return_value=("较长的原文" * 550, "test-model")) as correct,
            patch.object(pipeline, "resolve_runtime_vision", side_effect=AssertionError("不应使用视觉")),
            patch.object(pipeline, "resolve_runtime_llm", side_effect=AssertionError("不应逐条分析")),
            patch.object(research_runtime.ModelSession, "complete", new=simulate),
        ):
            benchmark_preparation.prepare_benchmarks(engine)
            engine.enqueue_batch_content_downloads.assert_not_called()
            speech.assert_not_called()
            with get_session() as session:
                session.add(BenchmarkMetricSnapshot(content_id=record_id, captured_at=datetime.utcnow(),
                                                    source=PUBLIC_WORKS_METRIC_SOURCE, like_count=130))
                session.commit()
            benchmark_preparation.prepare_benchmarks(engine)
            engine.enqueue_batch_content_downloads.assert_called_once_with([record_id], interactive=False)
            with get_session() as session:
                record = session.get(ContentRecord, record_id)
                record.local_path, record.download_status = str(audio), "done"
                session.add(record)
                session.commit()
            benchmark_preparation.prepare_benchmarks(engine)
            benchmark_preparation.prepare_benchmarks(engine)
            before = (await self.client.get("/api/research/materials")).json()
            self.assertEqual(before["eligible"], 2)
            with get_session() as session:
                prepared = session.exec(select(ContentTranscript).where(ContentTranscript.source_id == record_id)).one()
                transcript_id = prepared.id
            self.assertTrue((await pipeline.wait_for_extract(transcript_id)).raw_transcript)
            correct.assert_awaited_once()
            self.assertEqual((await self.client.get("/api/research/materials")).json()["ready"], 2)
            self.assertEqual(phases, [])
            response = await self.client.post("/api/topic-runs", json={"request_id": "prepared"})
            self.assertEqual(response.status_code, 202, response.text)
            await research_runtime._running["prepared"]
            self.assertEqual(research_runtime.get_run("prepared")["status"], "failed")
            self.assertEqual((await self.client.post("/api/topic-runs/prepared/resume")).status_code, 202)
            await research_runtime._running["prepared"]
            done = research_runtime.get_run("prepared")
            self.assertEqual(done["status"], "completed", done)
            transcript = (await self.client.get(f"/api/topic-runs/prepared/references/b{record_id}/transcript")).json()
            self.assertEqual(transcript["text"], "较长的原文" * 550)
            speech.assert_awaited_once()
        self.assertEqual(phases, ["summary", "selection", "selection"])
