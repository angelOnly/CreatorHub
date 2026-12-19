"""验证正式首页、HTTP 来稿与真实的发布任务提交边界。"""
from contextlib import asynccontextmanager
import asyncio
from datetime import datetime, timedelta, timezone
import json
import multiprocessing
import threading
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from anyio.from_thread import start_blocking_portal
import httpx
from sqlmodel import select

from app import runtime
from app.api import contents, monitors, pages, publishing, studio_data, studio_drafts, topics
from app.config import Config
from app.studio_workers import Workspaces, _serve_workspace
from app.agent.providers import ModelSession, Turn
from app.agent.research_config import seed_research_model
from app.browser.fetcher import exact_douyin_user
from app.db import get_session, init_db
from app.engine.monitor import MonitorEngine
from app.models import AccountWork, BenchmarkExclusion, BenchmarkMetricSnapshot, ContentRecord, ContentTranscript, DouyinAccount, MonitorTarget, PublishTask
from app.platforms.douyin.extract import Aweme, MediaItem, PUBLIC_WORKS_METRIC_SOURCE
from app.progress_hub import ProgressHub
from app.services.share_native import DouyinDownloadSource
from app.services.research_data import selection_inputs
from app.services.source_binding import pending_lookups, identify_source


class StudioWorkbenchTests(IsolatedAsyncioTestCase):
    async def test_content_lookup_returns_download_url_and_transcript(self):
        video = Path(self.directory.name) / "test.mp4"
        video.write_bytes(b"test video")
        with get_session() as session:
            target = MonitorTarget(platform="douyin", sec_uid="test")
            session.add(target)
            session.flush()
            record = ContentRecord(target_id=target.id, aweme_id="7719441401070488866",
                                   local_path=str(video), download_status="done")
            session.add(record)
            session.flush()
            content_id = record.id
            session.add(ContentTranscript(source_kind="monitor", source_id=content_id,
                                          extract_source="asr_api", raw_transcript="测试逐字稿", status="done"))
            session.add(ContentRecord(target_id=target.id, aweme_id="missing-transcript"))
            session.commit()
        url = "/api/contents?platform=douyin&q=7719441401070488866"
        row = (await self.client.get(url)).json()[0]
        self.assertEqual(row["video_url"], f"http://127.0.0.1:18766/api/contents/{content_id}/local-media")
        self.assertEqual(row["transcript"], "测试逐字稿")
        self.assertNotIn("local_path", row)
        self.assertEqual((await self.client.get(row["video_url"])).content, b"test video")
        video.unlink()
        row = (await self.client.get(url)).json()[0]
        self.assertIsNone(row["video_url"])
        self.assertEqual(row["transcript"], "测试逐字稿")
        self.assertIsNone((await self.client.get("/api/contents?q=missing-transcript")).json()[0]["transcript"])

    def test_exact_douyin_user_does_not_guess_similar_accounts(self):
        payload = {"data":[
            {"user_info":{"unique_id":"3323378641","sec_uid":"MS4w-similar"}},
            {"user_info":{"short_id":"332337864","sec_uid":"MS4w-exact","nickname":"真实卡片"}},
        ]}
        self.assertEqual(exact_douyin_user([payload],"332337864"),
                         {"sec_uid":"MS4w-exact","nickname":"真实卡片"})
        self.assertIsNone(exact_douyin_user([payload],"33233786"))
        self.assertIsNone(exact_douyin_user([payload,{"user_info":{
            "unique_id":"332337864","sec_uid":"MS4w-conflict"}}],"332337864"))

    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.db_path = str(Path(self.directory.name) / "studio.db")
        self.engine = init_db(self.db_path)
        self.config = patch.object(runtime.cfg, "db_path", self.db_path)
        self.config.start()
        app = FastAPI()
        app.include_router(pages.router)
        app.include_router(studio_drafts.router)
        app.include_router(publishing.router)
        app.include_router(studio_data.router)
        app.include_router(contents.router)
        app.include_router(monitors.router)
        app.include_router(topics.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18766")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.config.stop()
        self.engine.dispose()
        self.directory.cleanup()

    def add_accounts(self):
        with get_session() as session:
            rows = [DouyinAccount(platform=platform, nickname="测试号", storage_state="{}", status="active")
                    for platform in ("douyin", "douyin", "shipinhao")]
            session.add_all(rows)
            session.flush()
            ids = [row.id for row in rows]
            session.commit()
            return ids

    async def test_collect_enabled_targets_reports_actual_results(self):
        account_id = self.add_accounts()[0]
        with get_session() as session:
            targets = [MonitorTarget(platform="douyin", sec_uid=str(index), account_id=account_id,
                                     enabled=index != 3) for index in (1,2,3)]
            session.add_all(targets)
            session.flush()
            ids = [row.id for row in targets]
            session.commit()

        release = asyncio.Event()
        reads = []

        async def scan(target_id):
            reads.append(target_id)
            await release.wait()
            if target_id == ids[0]:
                return {"ok":True, "new":2}
            return {"ok":True, "skipped":True, "reason":"平台要求人工验证", "signal":"manual_review_required"}

        jobs = set()
        with patch.object(runtime, "engine", SimpleNamespace(scan_target=scan)), \
                patch.object(runtime, "_background_tasks", jobs), \
                patch("app.services.benchmark_collection.progress_hub", ProgressHub()):
            first = await self.client.post("/api/studio/collect", json={})
            self.assertEqual(first.status_code, 202, first.text)
            self.assertEqual(first.json()["target_ids"], ids[:2])
            self.assertEqual((await self.client.post("/api/studio/collect", json={})).status_code, 409)
            release.set()
            await asyncio.gather(*jobs)
            result = (await self.client.get("/api/studio/collect")).json()
        self.assertEqual(reads, ids[:2])
        self.assertEqual([(row["status"],row["new"]) for row in result["results"]], [("completed",2),("skipped",0)])
        self.assertEqual(result["results"][1]["reason"], "平台要求人工验证")

    async def test_late_job_receipt_belongs_to_its_own_collection(self):
        from app import workspace_jobs
        from app.models import WorkspaceJob
        from app.services import benchmark_collection
        account_id = self.add_accounts()[0]
        with get_session() as db:
            targets = [MonitorTarget(sec_uid=str(i), account_id=account_id) for i in (1, 2)]
            db.add_all(targets)
            db.add(WorkspaceJob(id="first", role="browser", operation="collect", status="running"))
            db.flush()
            ids = [t.id for t in targets]
            db.commit()
        hub = ProgressHub()
        engine = SimpleNamespace(scan_target=AsyncMock(return_value={"ok":True}), _inflight={ids[0]})
        jobs = set()
        with patch.object(runtime, "engine", engine), patch.object(runtime, "_background_tasks", jobs), \
                patch.object(benchmark_collection, "progress_hub", hub), patch.object(workspace_jobs, "progress_hub", hub):
            busy = await self.client.post(f"/api/monitors/{ids[0]}/run-now")
            self.assertEqual(busy.status_code, 409)
            receipts = []
            for tid in ids:
                reply = await self.client.post("/api/studio/collect", json={"target_ids":[tid]})
                receipts.append(reply.json())
                await asyncio.gather(*jobs)
            # 第一批的观察者在第二批结束后才读取终态。
            await workspace_jobs.follow_progress("first", receipts[0]["task_key"], json.dumps(receipts[0]))
            result = workspace_jobs.job_detail("first")["result"]
            self.assertEqual(result["results"][0]["target_id"], ids[0])
            self.assertEqual(benchmark_collection.collection_status()["target_ids"], [ids[1]])

    async def test_douyin_work_links_and_benchmark_play_count(self):
        account_id = self.add_accounts()[0]
        with get_session() as session:
            session.add_all([
                AccountWork(account_id=account_id, platform="douyin", item_id="10001", media_type="video"),
                AccountWork(account_id=account_id, platform="douyin", item_id="10002", media_type="images"),
            ])
            target = MonitorTarget(platform="douyin", sec_uid="monitor")
            session.add(target)
            session.flush()
            benchmark = ContentRecord(target_id=target.id, aweme_id="10003")
            session.add(benchmark)
            session.flush()
            content_id = benchmark.id
            session.add(BenchmarkMetricSnapshot(content_id=content_id, captured_at=datetime.utcnow(),
                       source=PUBLIC_WORKS_METRIC_SOURCE, play_count=0, like_count=23, share_count=0))
            session.commit()
        mine = (await self.client.get("/api/studio/own-works")).json()
        self.assertEqual({row["item_id"]:row["source_url"] for row in mine["items"]}, {
            "10001":"https://www.douyin.com/video/10001", "10002":"https://www.douyin.com/note/10002",
        })
        latest = (await self.client.get(f"/api/studio/benchmark-metrics?ids={content_id}")).json()[str(content_id)]
        detail = (await self.client.get(f"/api/studio/benchmark/{content_id}")).json()
        listing = (await self.client.get("/api/contents?paginate=true")).json()["items"][0]
        self.assertEqual(listing["source_url"], "https://www.douyin.com/video/10003")
        self.assertEqual(listing["source_url"], detail["source_url"])
        self.assertEqual(latest, detail["snapshots"][0])
        self.assertIsNone(latest["play_count"])
        self.assertEqual((latest["like_count"], latest["share_count"]), (23, 0))

    async def test_screening_uses_saved_positioning_before_storage(self):
        account_id = self.add_accounts()[0]
        with get_session() as session:
            target = MonitorTarget(sec_uid="test", account_id=account_id, initial_backfill_count=-1,
                                   download_enabled=False)
            session.add(target)
            session.flush()
            target_id = target.id
            session.commit()
        seed_research_model()
        result = await self.client.put("/api/research/model", json={
            "base_url": "https://model.example/v1", "model": "test", "api_key": "test"})
        self.assertEqual(result.status_code, 200, result.text)
        first = (await self.client.put("/api/me/positioning", json={
            "version": 0, "markdown": "# 热点解说\n关注消费者权益，不做商品推荐。"})).json()
        videos = [{"aweme_id": key, "desc": desc, "create_time": int(datetime.now(timezone.utc).timestamp()),
                   "statistics": {"digg_count": 180}, "video": {"duration": 40000,
                   "play_addr": {"url_list": ["https://media.example/test.mp4"]}}}
                  for key, desc in [("101", "垃圾袋 #家居好物分享"), ("102", "垃圾袋抽检结果")]]
        requests = []

        async def complete(model, tools):
            packet = json.loads(model.history[-1]["content"])
            requests.append(packet)
            return Turn(text=json.dumps({"items": [
                {"id": item["id"], "decision": "exclude" if item["id"] == "douyin/101"
                 and packet["positioning"] == first else "keep", "reason": "商品推荐" if
                 item["id"] == "douyin/101" else "消费者权益"} for item in packet["items"]]}))

        engine = MonitorEngine(runtime.cfg, SimpleNamespace())
        with (patch("app.engine.target_scans.resolve_transport", return_value={"effective_mode":"browser"}),
              patch("app.engine.target_scans.fetch_videos", return_value=(videos, None, "")),
              patch.object(ModelSession, "complete", new=complete), patch.object(engine, "_notify_new")):
            scan = await engine._scan_target_locked(target_id)
            self.assertEqual((scan["new"], scan["ai_filtered"]), (1, 1))
            self.assertEqual(requests[0]["positioning"], first)
            self.assertEqual({w["desc"] for w in requests[0]["items"]}, {v["desc"] for v in videos})
            with get_session() as session:
                self.assertEqual(session.exec(select(ContentRecord.aweme_id)).all(), ["102"])
                self.assertEqual(session.exec(select(BenchmarkExclusion.reason)).all(), ["商品推荐"])
                self.assertEqual(len(session.exec(select(BenchmarkMetricSnapshot)).all()), 1)
            await engine._scan_target_locked(target_id)
            self.assertEqual(len(requests), 1)
            second = (await self.client.put("/api/me/positioning", json={
                "version": first["version"], "markdown": "家居好物推荐"})).json()
            self.assertEqual((await engine._scan_target_locked(target_id))["new"], 1)
            self.assertEqual(requests[-1]["positioning"], second)
            self.assertEqual([w["id"] for w in requests[-1]["items"]], ["douyin/101"])

    async def test_benchmark_skips_long_videos_before_storage(self):
        account_id = self.add_accounts()[0]
        now = datetime.now(timezone.utc)
        with get_session() as session:
            target = MonitorTarget(platform="douyin", sec_uid="monitor", account_id=account_id,
                                   initial_backfill_count=-1, download_enabled=False)
            session.add(target)
            session.flush()
            target_id = target.id
            previous = ContentRecord(target_id=target_id, aweme_id="10000", desc="早已入库的长视频",
                                     duration=900, create_time=int(now.timestamp()), download_status="done")
            session.add(previous)
            session.flush()
            previous_id = previous.id
            session.add(BenchmarkMetricSnapshot(content_id=previous_id, source=PUBLIC_WORKS_METRIC_SOURCE,
                                                like_count=1000, captured_at=now.replace(tzinfo=None)))
            session.commit()

        items = [
            {"aweme_id": str(video_id), "desc": "测试作品", "create_time": int(now.timestamp()),
             "statistics": {"digg_count": 150},
             "video": {"duration": duration, "play_addr": {"url_list": ["https://media.example/test.mp4"]}}}
            for video_id, duration in ((10000, 900000), (10001, 599999), (10002, 600000),
                                       (10003, 600001), (10004, 780000))
        ]
        items.append({**items[-1], "aweme_id": "10005", "images": [{"url_list": ["https://media.example/test.jpg"]}]})
        engine = MonitorEngine(runtime.cfg, SimpleNamespace())
        with patch("app.engine.target_scans.resolve_transport", return_value={"effective_mode":"browser"}), \
                patch("app.engine.target_scans.fetch_videos", return_value=(items, None, "")):
            result = await engine._scan_target_locked(target_id)
        self.assertEqual(result["new"], 3)
        with get_session() as session:
            saved_ids = {row.aweme_id for row in session.exec(select(ContentRecord))}
            self.assertEqual(saved_ids, {"10000", "10001", "10002", "10005"})
            old_samples = session.exec(select(BenchmarkMetricSnapshot).where(
                BenchmarkMetricSnapshot.content_id == previous_id)).all()
            self.assertEqual(len(old_samples), 1)
            ready_to_prepare, _, _ = selection_inputs(session, datetime.utcnow())
            self.assertEqual({row.aweme_id for row, _, _ in ready_to_prepare}, {"10001", "10002"})

        url = "/api/contents?paginate=true"
        library = (await self.client.get(url + "&max_video_seconds=600")).json()
        self.assertEqual(library["total"], 3)
        self.assertEqual({row["aweme_id"] for row in library["items"]}, {"10001", "10002", "10005"})
        self.assertEqual((await self.client.get(f"/api/studio/benchmark/{previous_id}")).status_code, 200)

        removed = next(row["id"] for row in library["items"] if row["aweme_id"] == "10001")
        await self.client.post("/api/contents/batch-delete", json={"ids":[removed]})
        with patch("app.engine.target_scans.resolve_transport", return_value={"effective_mode":"browser"}), \
                patch("app.engine.target_scans.fetch_videos", return_value=(items, None, "")):
            self.assertEqual((await engine._scan_target_locked(target_id))["new"], 0)
        with get_session() as session:
            eligible, _, _ = selection_inputs(session, datetime.utcnow())
            self.assertEqual({row.aweme_id for row, _, _ in eligible}, {"10002"})

    async def test_benchmark_works_follow_source_status(self):
        account_id = self.add_accounts()[0]
        now = datetime.now(timezone.utc)
        with get_session() as session:
            first, second = [MonitorTarget(sec_uid=f"source-{index}", account_id=account_id)
                             for index in (1, 2)]
            session.add_all([first, second])
            session.flush()
            source_id = second.id
            for index, target in enumerate((first, second), 1):
                work = ContentRecord(target_id=target.id, aweme_id=str(index), desc="已采集作品",
                                     create_time=int(now.timestamp()) - index, duration=60)
                session.add(work)
                session.flush()
                session.add(BenchmarkMetricSnapshot(content_id=work.id, like_count=150,
                                                    source=PUBLIC_WORKS_METRIC_SOURCE,
                                                    captured_at=now.replace(tzinfo=None)))
            retained_id = work.id
            session.commit()

        listing = "/api/contents?paginate=true&active_benchmarks=true&page_size=1"
        monitor = f"/api/monitors/{source_id}"

        async def check_visible(expected):
            page = (await self.client.get(listing)).json()
            self.assertEqual(page["total"], expected)
            self.assertEqual(page["has_next"], expected > 1)
            direct = (await self.client.get(f"{listing}&target_id={source_id}")).json()
            self.assertEqual(len(direct["items"]), expected - 1)
            self.assertEqual((await self.client.get("/api/contents?paginate=true")).json()["total"], 2)
            with get_session() as session:
                eligible, _, _ = selection_inputs(session, datetime.utcnow())
                self.assertEqual({row.aweme_id for row, _, _ in eligible},
                                 {"1", "2"} if expected == 2 else {"1"})

        await check_visible(2)
        self.assertFalse((await self.client.post(monitor + "/toggle")).json()["enabled"])
        await check_visible(1)
        self.assertTrue((await self.client.post(monitor + "/toggle")).json()["enabled"])
        await check_visible(2)
        self.assertEqual((await self.client.delete(monitor)).status_code, 200)
        await check_visible(1)
        self.assertEqual((await self.client.get(f"/api/studio/benchmark/{retained_id}")).status_code, 200)

    async def test_delete_works_keeps_identity_and_shared_files(self):
        root = Path(self.directory.name)
        video, shared = root / "a.mp4", root / "b.mp4"
        video.write_bytes(b"video")
        shared.write_bytes(b"shared")
        with get_session() as session:
            target = MonitorTarget(sec_uid="creator")
            session.add(target)
            session.flush()
            rows = [ContentRecord(target_id=target.id, aweme_id=str(n), local_path=str(path),
                                  create_time=int(datetime.now().timestamp()) - 10,
                                  download_status="downloading" if n == 2 else "done")
                    for n, path in enumerate([video, shared, shared])]
            session.add_all(rows)
            session.flush()
            ids = [row.id for row in rows]
            session.add(PublishTask(media_json=json.dumps([str(shared)])))
            session.commit()
        result = (await self.client.post("/api/contents/batch-delete", json={"ids": ids})).json()
        self.assertEqual(result["deleted"], 2)
        self.assertEqual([item["id"] for item in result["failed"]], [ids[2]])
        self.assertFalse(video.exists())
        self.assertTrue(shared.exists())
        listing = await self.client.get("/api/contents?active_benchmarks=true&paginate=true")
        self.assertEqual(listing.json()["total"], 1)
        with get_session() as session:
            self.assertEqual(set(session.exec(select(ContentRecord.aweme_id))), {"0", "1", "2"})
            self.assertEqual(selection_inputs(session, datetime.utcnow())[1], 1)
            session.get(ContentRecord, ids[2]).download_status = "done"
            session.commit()
        self.assertEqual((await self.client.delete(f"/api/contents/{ids[2]}")).status_code, 200)
        self.assertTrue(shared.exists())

    async def test_interrupted_download_is_recoverable_from_work_detail(self):
        now = datetime(2026, 12, 18, 2, 0)
        original_error = "SSL_connect: Connection closed abruptly (媒体签名测试值)"
        with get_session() as session:
            target = MonitorTarget(platform="douyin", sec_uid="monitor")
            session.add(target)
            session.flush()
            work = ContentRecord(target_id=target.id, aweme_id="10003", media_type="video",
                                 download_status="downloading", retry_count=2, error=original_error)
            session.add(work)
            session.flush()
            content_id = work.id
            session.commit()

        engine = MonitorEngine(runtime.cfg, SimpleNamespace())
        self.assertEqual(engine.recover_interrupted_tasks(now=now), 1)
        self.assertEqual(engine.recover_interrupted_tasks(now=now), 0)
        with get_session() as session:
            work = session.get(ContentRecord, content_id)
            self.assertEqual(work.retry_count, 2)
            self.assertEqual(work.error, original_error)
            self.assertEqual(work.next_retry_at, now + timedelta(minutes=5))

        before = await self.client.get(f"/api/studio/benchmark/{content_id}")
        self.assertEqual(before.status_code, 200)
        self.assertNotIn("媒体签名测试值", before.text)
        self.assertEqual(before.json()["media_status"], "failed")
        self.assertEqual(before.json()["media_error"], "下载时与视频服务器的连接中断")
        self.assertIsNone(before.json()["local_video"])

    async def test_retry_reads_fresh_douyin_media_after_http_403(self):
        account_id = self.add_accounts()[0]
        stale_url = "https://media.example/old.mp4"
        fresh_url = "https://media.example/current.mp4"
        with get_session() as session:
            target = MonitorTarget(platform="douyin", sec_uid="monitor", account_id=account_id)
            session.add(target)
            session.flush()
            work = ContentRecord(target_id=target.id, aweme_id="10003", download_status="failed",
                                 error="下载失败(HTTP 403)", media_json=json.dumps([
                                     {"url": stale_url, "kind": "video", "ext": "mp4"},
                                 ]))
            session.add(work)
            session.flush()
            content_id = work.id
            session.commit()

        video = Path(self.directory.name) / "current.mp4"
        video.write_bytes(b"media")
        fresh = Aweme("10003", "测试视频", 0, "对标号", "video", [MediaItem(fresh_url, "video", "mp4")])
        source = DouyinDownloadSource(fresh, {}, "test-ua", "api", {}, False)
        engine = MonitorEngine(runtime.cfg, SimpleNamespace())
        download = AsyncMock(return_value=(True, str(video), ""))
        jobs = set()
        with patch.object(runtime, "engine", engine), patch.object(runtime, "_background_tasks", jobs), \
                patch.object(engine.downloader, "download_aweme", download), \
                patch("app.services.share_native.resolve_douyin_download_source", return_value=source) as read:
            response = await self.client.post("/api/contents/batch-download", json={"ids": [content_id]})
            self.assertEqual(response.json()["queued"], 1)
            await asyncio.gather(*jobs)

        self.assertEqual(read.call_args.args[0], "https://www.douyin.com/video/10003")
        self.assertEqual(read.call_args.kwargs["account_id"], account_id)
        download.assert_awaited_once()
        self.assertEqual(download.call_args.args[0].medias[0].url, fresh_url)
        with get_session() as session:
            saved = session.get(ContentRecord, content_id)
            self.assertEqual(saved.download_status, "done")
            self.assertEqual(json.loads(saved.media_json)[0]["url"], fresh_url)
        detail = (await self.client.get(f"/api/studio/benchmark/{content_id}")).json()
        self.assertEqual(detail["media_status"], "ready")
        self.assertEqual(detail["local_video"], f"/api/contents/{content_id}/local-media")

    async def test_workbench_stays_responsive_during_blocking_publish(self):
        account = self.add_accounts()[0]
        payload = {"request_id":"blocking-fixture", "content":{"type":"video", "title":"后台发布",
                   "media":[{"filename":"clip.mp4"}]}, "targets":[{"account_id":account, "platform":"douyin"}]}
        draft = (await self.client.post("/api/inbox", data={"manifest":json.dumps(payload)},
                    files={"files":("clip.mp4", b"video-fixture","video/mp4")})).json()["id"]
        base = "/api/drafts/" + draft
        args = {"version":(await self.client.get(base)).json()["version"]}
        args["plan_hash"] = (await self.client.post(base + "/preview", json=args)).json()["plan_hash"]
        started, release, second = threading.Event(), threading.Event(), threading.Event()
        calls = []

        async def publisher(*_, on_stage, on_submit, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                on_stage("正在上传视频（65%）")
                started.set()
                release.wait(8)  # 故意阻塞整个引擎线程，不能靠协程让出执行权通过测试。
                on_submit()
                raise TimeoutError("模拟提交后丢失回执")
            second.set()
            return True, "https://www.douyin.com/video/123", ""

        cfg = Config(db_path=self.db_path)
        cfg.engine.media_dir = self.directory.name
        cfg.risk_control.enabled = False
        engine = MonitorEngine(cfg, SimpleNamespace(lock_for=lambda key: asyncio.Lock()))
        workers = Workspaces(self.directory.name)
        parent, child = multiprocessing.Pipe()
        workers.worker = AsyncMock(return_value=parent)
        app = FastAPI()
        app.include_router(studio_drafts.router)
        app.include_router(publishing.router)
        app.include_router(contents.router)
        app.include_router(studio_data.router)
        app.state.workers = SimpleNamespace(notify=lambda role, message: engine.nudge_publish_queue())
        transport = httpx.ASGITransport(app=partial(workers.dispatch,1))
        with start_blocking_portal() as background, patch.object(runtime,"engine",engine), \
                patch.object(engine,"_loop",new=AsyncMock()), \
                patch("app.engine.publish_jobs.publish_douyin",new=publisher):
            background.call(engine.start)
            worker = asyncio.create_task(_serve_workspace(child,app))
            try:
                self.assertTrue(await asyncio.to_thread(parent.recv))
                async with httpx.AsyncClient(transport=transport,base_url="http://127.0.0.1:18766") as client:
                    async def submit(key):
                        result = await asyncio.wait_for(client.post(base+"/publish",json=args,
                            headers={"Idempotency-Key":key}),2)
                        self.assertEqual(result.status_code,202,result.text)
                        return result.json()
                    await submit("blocking-first-submit")
                    self.assertTrue(await asyncio.to_thread(started.wait,2))
                    # 发布线程尚未释放时，切换到对标作品也应能读取列表和进度。
                    works = "/api/contents?paginate=true&active_benchmarks=true&sort=create_desc&max_video_seconds=600&page=1&page_size=6"
                    results = await asyncio.wait_for(asyncio.gather(*(client.get(url) for url in (
                        works, "/api/studio/collect", "/api/studio/benchmark-metrics?ids=1",
                        "/api/studio/own-works?page=1&page_size=6",
                    ))), 2)
                    self.assertEqual([r.status_code for r in results], [200] * 4)
                    self.assertEqual(results[0].json()["page_size"], 6)
                    records = "/api/publish?draft_id=" + draft
                    tasks, shelf = await asyncio.wait_for(asyncio.gather(client.get(records),client.get("/api/drafts")),2)
                    self.assertEqual(tasks.json()[0]["live_stage"],"正在上传视频（65%）")
                    self.assertEqual(shelf.json()["items"][0]["publish_history"][0]["status"],"publishing")
                    self.assertTrue((await submit("blocking-first-submit"))["replayed"])
                    await submit("blocking-second-submit")
                    release.set()
                    self.assertTrue(await asyncio.to_thread(second.wait,2))
                    for _ in range(30):
                        rows = (await client.get(records)).json()
                        if rows[0]["status"] == "done":
                            break
                        await asyncio.sleep(.05)
                    self.assertEqual([row["status"] for row in rows],["done","uncertain"])
                    self.assertEqual(len(calls),2)
            finally:
                release.set()
                parent.send(None)
                await worker
                parent.close()
                child.close()
                background.call(engine.stop)

    async def test_default_shell_and_real_batch_from_one_video(self):
        response = await self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="studio-root"', response.text)
        self.assertNotIn('data-tab="autocomment"', response.text)
        ids = self.add_accounts()
        payload = {"request_id": "integration-clip",
                   "content": {"type":"video", "title":"一份视频", "body":"演示同稿",
                               "media":[{"filename":"clip.mp4"}]},
                   "targets": [{"account_id": account, "platform": platform}
                               for account, platform in zip(ids, ("douyin", "douyin", "shipinhao"))]}
        post = {"data":{"manifest":json.dumps(payload)}, "files":[("files",("clip.mp4", b"video-fixture","video/mp4"))]}
        first = await self.client.post("/api/inbox", **post)
        self.assertEqual(first.status_code, 200, first.text)
        draft_id = first.json()["id"]
        self.assertEqual((await self.client.post("/api/inbox", **post)).json()["id"], draft_id)
        base = f"/api/drafts/{draft_id}"
        draft = (await self.client.get(base)).json()
        self.assertEqual(draft["targets"], ids)
        update = await self.client.patch(base, json={
            "version":draft["version"], "content":draft["content"], "targets":ids,
            "overrides":{str(ids[1]):{"title":"第二号专用标题"}},
        })
        self.assertEqual(update.status_code, 200, update.text)
        args = {"version":update.json()["version"], "scheduled_at":"2080-06-05T09:00:00+08:00"}
        preview = await self.client.post(base + "/preview", json=args)
        self.assertTrue(preview.json()["ready"], preview.text)
        with get_session() as session:
            self.assertEqual(session.exec(select(PublishTask)).all(), [])
        args["plan_hash"] = preview.json()["plan_hash"]
        headers = {"Idempotency-Key":"integration-studio-confirm-01"}
        sent = await self.client.post(base + "/publish", json=args, headers=headers)
        self.assertEqual(sent.status_code, 202, sent.text)
        self.assertEqual(len(sent.json()["tasks"]), 3)
        self.assertEqual(sent.json()["tasks"][1]["title"],"第二号专用标题")
        replay = await self.client.post(base + "/publish", json=args, headers=headers)
        self.assertTrue(replay.json()["replayed"])
        history = (await self.client.get("/api/drafts")).json()["items"][0]["publish_history"]
        self.assertEqual({(row["platform"],row["status"]) for row in history},
                         {("douyin","scheduled"),("shipinhao","scheduled")})
        with get_session() as session:
            self.assertEqual(len(session.exec(select(PublishTask)).all()), 3)

        copy = (await self.client.post(base + "/copy")).json()
        self.assertNotEqual(copy["id"], draft_id)
        self.assertEqual((await self.client.get("/api/publish?draft_id=" + copy["id"])).json(), [])
        self.assertEqual(copy["overrides"][str(ids[1])]["title"], "第二号专用标题")
        removed = await self.client.post("/api/drafts/batch-delete", json={"ids":[draft_id]})
        self.assertEqual(removed.json()["deleted"], 1)
        self.assertEqual((await self.client.get(base)).status_code, 404)
        self.assertEqual(len((await self.client.get("/api/publish?draft_id=" + draft_id)).json()),3)
        asset = copy["assets"][copy["content"]["media"]]
        self.assertEqual((await self.client.get(asset["url"])).content, b"video-fixture")
        with get_session() as session:
            tasks = session.exec(select(PublishTask)).all()
            self.assertEqual(len(tasks), 3)
            self.assertTrue(all(Path(json.loads(task.media_json)[0]).is_file() for task in tasks))

    async def test_article_asset_order_and_inbox_collision(self):
        payload = {"request_id":"article-fixture", "content":{"type":"article","title":"图文编排",
            "blocks":[{"type":"text","text":"开始"},{"type":"image","filename":"a.png"},
                      {"type":"text","text":"下一段"},{"type":"image","filename":"b.png"}]}}
        files = [("files",("a.png",b"first","image/png")),("files",("b.png",b"second","image/png"))]
        got = await self.client.post("/api/inbox", data={"manifest":json.dumps(payload)}, files=files)
        self.assertEqual(got.status_code, 200, got.text)
        data = (await self.client.get("/api/drafts/" + got.json()["id"])).json()
        self.assertEqual([row["type"] for row in data["content"]["blocks"]], ["text","image","text","image"])
        self.assertEqual([data["assets"][row["asset"]]["name"] for row in data["content"]["blocks"]
                          if row["type"] == "image"], ["a.png","b.png"])
        image = await self.client.get(data["assets"][data["content"]["blocks"][1]["asset"]]["url"])
        self.assertEqual(image.content, b"first")
        payload["content"]["title"] = "不应覆盖原稿"
        duplicate = await self.client.post("/api/inbox", data={"manifest":json.dumps(payload)}, files=files)
        self.assertEqual(duplicate.status_code, 409)

    async def test_yaml_duplicate_rolls_back_transaction(self):
        with get_session() as session:
            session.add(MonitorTarget(platform="douyin", sec_uid="fixture:stable", alias="原名",
                                      enabled=False, account_id=None))
            session.commit()
        raw = (await self.client.get("/api/studio/sources.yml")).text
        good = raw.replace("原名","新名")
        invalid = good + good.split("sources:\n",1)[1]
        url = "/api/studio/sources-import"
        failed = await self.client.post(url, files={"file":("src.yml",invalid,"application/yaml")})
        self.assertEqual(failed.status_code,422,failed.text)
        self.assertIn("原名",(await self.client.get("/api/studio/sources.yml")).text)
        done = await self.client.post(url, files={"file":("src.yml",good,"application/yaml")})
        self.assertEqual(done.status_code,200,done.text)
        self.assertIn("新名",(await self.client.get("/api/studio/sources.yml")).text)

    async def test_reimport_name_after_filling_home_skips_only_that_row(self):
        async def upload(*rows):
            body = json.dumps({"sources":[{"platform":"bilibili", **r} for r in rows]})
            return (await self.client.post("/api/studio/sources-import", files={"file":("list.yml",body)})).json()
        draft = {"author":"同名"}
        await upload(draft)
        await upload({**draft, "home":"123456"})
        result = await upload(draft, {"author":"新增"})
        self.assertEqual(result, {"added":1, "updated":0, "skipped":[1]})
        rows = (await self.client.get("/api/monitors")).json()
        self.assertCountEqual([(r["alias"], r["sec_uid"]) for r in rows], [("同名","123456"), ("新增","")])

    async def test_rebind_preserves_author_and_excludes_paused_targets(self):
        from app.account_lifecycle import retire_account_tasks
        old, new, _ = self.add_accounts()
        with get_session() as db:
            active = MonitorTarget(sec_uid="old-author", account_id=old)
            paused = MonitorTarget(sec_uid="paused", account_id=old, enabled=False)
            fresh = MonitorTarget(sec_uid="new-author", enabled=False, binding_pending=True)
            db.add_all([active, paused, fresh])
            db.flush()
            tid, paused_id, fresh_id = active.id, paused.id, fresh.id
            db.add(ContentRecord(target_id=tid, aweme_id="historical"))
            retire_account_tasks(db, old)
            db.commit()
        url = f"/api/monitors/{tid}"
        changed = await self.client.put(url, json={"account_id":new, "url_or_secuid":"other",
                                                   "enable_after_binding":True})
        self.assertEqual(changed.status_code, 409)
        bind = "/api/studio/sources-binding"
        stale = await self.client.post(bind, json={"account_id":new, "target_ids":[fresh_id, paused_id]})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual((await self.client.post(bind, json={"account_id":new})).json(), {"bound":1})
        rebound = await self.client.post(bind, json={"account_id":new, "rebind":True, "target_ids":[tid]})
        self.assertEqual(rebound.json(), {"bound":1})
        rows = {r["id"]:r for r in (await self.client.get("/api/monitors")).json()}
        self.assertTrue(rows[tid]["enabled"] and rows[fresh_id]["enabled"])
        self.assertFalse(rows[paused_id]["enabled"] or rows[paused_id]["account_id"])
        self.assertFalse(rows[tid]["rebind_required"])
        self.assertEqual((await self.client.get(url + "/contents")).json()[0]["source"]["name"], "old-author")

    async def test_pending_sources_bind_on_their_own_platform(self):
        url = "/api/studio/sources-import"
        raw = """sources:
- {platform: 哔哩哔哩, home: 'https://space.bilibili.com/123456', reader: null, enabled: true}
- {platform: 小红书, author: 甲, home: ''}
- {platform: 小红书, author: 乙}
"""
        files = {"file": ("新增.yml", raw)}
        with patch("app.api.monitors.resolve_monitor", side_effect=AssertionError("未绑定时不访问平台")):
            result = await self.client.post(url, files=files)
            self.assertEqual(result.json(), {"added": 3, "updated": 0})
        created = await self.client.post("/api/monitors", json={"platform":"shipinhao", "alias":"丙", "url_or_secuid":""})
        self.assertEqual(created.status_code, 200, created.text)
        rows = (await self.client.get("/api/monitors")).json()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(not row["enabled"] and not row["account_id"] for row in rows))
        target = next(row for row in rows if row["platform"] == "bilibili")
        path = f"/api/monitors/{target['id']}"
        self.assertEqual(target["sec_uid"], "123456")
        with get_session() as session:
            reader = DouyinAccount(platform="bilibili", nickname="测试", status="active")
            session.add(reader)
            session.flush()
            rid = reader.id
            session.commit()
        self.assertEqual(pending_lookups(), [])
        self.assertTrue((await self.client.get("/api/monitors?platform=bilibili")).json()[0]["enabled"])
        repeat = await self.client.post(url, files=files)
        self.assertEqual(repeat.json(), {"added":0, "updated":3})
        row = (await self.client.get("/api/monitors?platform=bilibili")).json()[0]
        self.assertTrue(row["enabled"])
        self.assertEqual(row["account_id"], rid)

    async def test_batch_binding_and_background_failure_isolation(self):
        first, second, _ = self.add_accounts()
        url = "/api/studio/sources-import"
        homes = ["test_one", "test_two", "test_three"]
        incoming = {"sources":[{"platform":"抖音","home":home} for home in homes]}
        incoming["sources"].append({"platform":"抖音", "home":"paused", "enabled":False})
        with patch("app.api.monitors._resolve_douyin_number") as lookup:
            response = await self.client.post(url, files={"file":("douyin.yml",json.dumps(incoming))})
            self.assertEqual(response.json()["added"], 4)
            self.assertEqual(pending_lookups(), [])
            rows = (await self.client.get("/api/monitors")).json()
            ids = [row["id"] for row in rows if row["home"] in homes]
            response = await self.client.post("/api/studio/sources-binding",
                json={"account_id": second, "target_ids":ids})
            self.assertEqual(response.json(), {"bound":3})
            lookup.assert_not_awaited()
            lookup.side_effect = [HTTPException(422, "未匹配"), {"sec_uid":"MS4wLjAB-test-resolved-id"}]
            await identify_source(*pending_lookups()[0])
            await identify_source(*pending_lookups()[0])
            lookup.assert_awaited_with("test_two",second)
        work = pending_lookups()[0]
        async def pause_before_result(*args):
            await self.client.post(f"/api/monitors/{work[0]}/toggle")
            return {"sec_uid":"MS4wLjAB-test-late-result"}
        with patch("app.api.monitors._resolve_douyin_number", side_effect=pause_before_result):
            await identify_source(*work)
        self.assertEqual(pending_lookups(), [])
        rows = {r["home"]:r for r in (await self.client.get("/api/monitors")).json()}
        self.assertEqual(rows["test_one"]["last_error"],"未匹配")
        self.assertTrue(rows["test_two"]["enabled"])
        self.assertFalse(rows["test_three"]["enabled"])
        self.assertFalse(rows["paused"]["account_id"])

    async def test_import_100_without_platform_lookup(self):
        rid = self.add_accounts()[0]
        incoming = [{"platform":"抖音", "home":f"https://www.douyin.com/user/MS4wLjAB{n:025d}", "reader":rid}
                    for n in range(99)]
        incoming.append({"platform":"抖音","home":"public123","reader":rid})
        with patch("app.api.monitors.resolve_monitor", side_effect=AssertionError("导入不得联网")):
            response = await self.client.post("/api/studio/sources-import",
                files={"file":("新增.yml",json.dumps({"sources":incoming}))})
            self.assertEqual(response.json(), {"added":100, "updated":0})
        rows = (await self.client.get("/api/monitors")).json()
        self.assertEqual(sum(row["enabled"] for row in rows), 99)
        self.assertEqual(pending_lookups()[0][2], "public123")
        # 同一账号第一条未成功也应轮换，不让其余首次采集一直排队。
        engine = SimpleNamespace(_last_first_scan={}, _periodic_due=lambda *_: True,
            browser=SimpleNamespace(lock_for=lambda _:asyncio.Lock()), scan_target=AsyncMock())
        with patch("app.services.login_sessions.has_active_open_browser", return_value=False):
            await MonitorEngine._scan_once(engine)
            await MonitorEngine._scan_once(engine)
        calls = engine.scan_target.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0].args, calls[1].args)
