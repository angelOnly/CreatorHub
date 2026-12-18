"""作品指标缺失、历史快照及平台分发的核心行为。"""
import unittest
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from sqlmodel import Session, SQLModel, create_engine, select

from app.browser.hub_works import _norm_douyin_work, _norm_xhs_work, fetch_account_works
from app.browser.douyin_creator_works import fetch_douyin_creator_works
from app.browser.creator_articles import _normalize, _unpack
from app.browser.xhs_creator_works import _normalize_xhs_creator
from app.models import AccountStatSnapshot, AccountWork, AccountWorkMetricSnapshot
from app.services.work_metrics import current_metrics, current_totals, update_snapshot_totals, upsert_works


class WorkMetricTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        SQLModel.metadata.create_all(self.engine, tables=[
            AccountWork.__table__, AccountWorkMetricSnapshot.__table__,
        ])

    def test_sync_keeps_history_and_distinguishes_zero_from_missing(self):
        first = _norm_douyin_work({"aweme_id": "101", "statistics": {
            "play_count": 0, "digg_count": 3,
        }})
        second = _norm_douyin_work({"aweme_id": "101", "statistics": {
            "play_count": 9, "digg_count": 4,
        }})
        at = datetime(2026, 1, 1)
        with Session(self.engine) as session:
            self.assertEqual(upsert_works(session, 1, "douyin", [first], at, "browser"), 1)
            self.assertEqual(upsert_works(session, 1, "douyin", [second], at + timedelta(days=1), "browser"), 0)
            self.assertEqual(upsert_works(session, 2, "douyin", [second], at, "browser"), 1)
            session.commit()
            works = session.exec(select(AccountWork).order_by(AccountWork.account_id)).all()
            samples = session.exec(select(AccountWorkMetricSnapshot)
                                   .where(AccountWorkMetricSnapshot.account_id == 1)
                                   .order_by(AccountWorkMetricSnapshot.captured_at)).all()
            self.assertEqual(len(works), 2)
            self.assertEqual([item.play_count for item in samples], [0, 9])
            self.assertIsNone(samples[0].comment_count)
            self.assertEqual(current_metrics(works[0])["play_count"], 9)
            self.assertIsNone(current_metrics(works[0])["comment_count"])

    def test_unavailable_xhs_play_and_old_metrics_are_unknown(self):
        parsed = _norm_xhs_work({"id": "note-1", "interact_info": {"liked_count": "0"}})
        work = AccountWork(platform="xhs", account_id=1, **parsed)
        self.assertIsNone(current_metrics(work)["play_count"])
        self.assertEqual(current_metrics(work)["like_count"], 0)
        self.assertIsNone(current_metrics(AccountWork(platform="douyin", account_id=1))["play_count"])
        malformed = _norm_douyin_work({"aweme_id": "99", "statistics": {"play_count": "加载中"}})
        self.assertIsNone(current_metrics(AccountWork(platform="douyin", account_id=1, **malformed))["play_count"])

    def test_creator_articles_preserve_platform_ids_and_missing_metrics(self):
        group = {"msgid": 12, "sent_info": {"time": 1700000000}, "appmsgex": [
            {"aid": "12_1", "title": "文章", "link": "https://mp.weixin.qq.com/s/example", "is_deleted": False},
            {"aid": "12_2", "title": "已删除", "is_deleted": True},
        ]}
        page = {"base_resp": {"ret": 0}, "publish_page": json.dumps({
            "total_count": 1, "publish_list": [{"publish_info": json.dumps(group)}],
        })}
        rows, total = _unpack("wechat_mp", page)
        works = _normalize("wechat_mp", rows)
        self.assertEqual(total, 1)
        self.assertEqual([w["item_id"] for w in works], ["12_1"])
        self.assertIsNone(current_metrics(AccountWork(platform="wechat_mp", account_id=1, **works[0]))["play_count"])
        availability = json.loads(works[0]["metric_availability_json"])
        availability["read_users"] = True
        works[0].update(read_users=6, read_users_start=100, read_users_end=200,
                        metric_availability_json=json.dumps(availability))
        with Session(self.engine) as session:
            upsert_works(session, 1, "wechat_mp", works, datetime(2026, 1, 1), "browser")
            session.commit()
            sample = session.exec(select(AccountWorkMetricSnapshot)).one()
            self.assertEqual((sample.read_users, sample.read_users_start, sample.read_users_end), (6, 100, 200))
            self.assertIsNone(sample.play_count)
        qq = _normalize("qq_content", [{"article_id": "a1", "status": "1", "read": 0,
                                        "like_count": 3, "pub_time": "2026-12-09 12:00:00"},
                                       {"article_id": "draft", "status": "0"}])
        self.assertEqual([w["item_id"] for w in qq], ["a1"])
        metrics = current_metrics(AccountWork(platform="qq_content", account_id=1, **qq[0]))
        self.assertEqual(metrics["play_count"], 0)
        self.assertIsNone(metrics["comment_count"])
        sohu = _normalize("sohu", [{"id": 91, "status": 4, "pv": 8, "cmt": 2, "postTime": 1700000000000}])
        self.assertEqual(sohu[0]["item_id"], "91")
        self.assertEqual(sohu[0]["create_time"], 1700000000)
        self.assertIsNone(current_metrics(AccountWork(platform="sohu", account_id=1, **sohu[0]))["like_count"])
        weibo = _normalize("weibo", [{"idstr": "19", "created_at": "Wed Dec 09 12:00:00 +0800 2026", "reads_count": 0}])
        self.assertEqual(current_metrics(AccountWork(platform="weibo", account_id=1, **weibo[0]))["play_count"], 0)
        toutiao = _normalize("toutiao", [{"assembleCell": {"itemCell": {
            "articleBase": {"gidStr": "88", "itemStatus": 20}, "itemCounter": {"readCount": 5},
            "containsElements": {"hasVideo": False}}}}])
        self.assertEqual(toutiao[0]["item_id"], "88")
        self.assertEqual(toutiao[0]["play_count"], 5)
        xhs = _normalize_xhs_creator({"id": "note-1", "view_count": 0, "likes": 4,
                                     "comments_count": 2, "time": "2026-12-09 12:00"})
        metrics = current_metrics(AccountWork(platform="xhs", account_id=1, **xhs))
        self.assertEqual(metrics["play_count"], 0)
        self.assertEqual(metrics["comment_count"], 2)
        self.assertIsNone(metrics["collect_count"])

    def test_bulk_sync_deduplicates_and_uses_one_snapshot_per_work(self):
        row = _norm_douyin_work({"aweme_id": "101", "statistics": {"play_count": 2}})
        with Session(self.engine) as session:
            self.assertEqual(upsert_works(session, 1, "douyin", [row, row], datetime(2026, 1, 1), "test"), 1)
            session.commit()
            self.assertEqual(len(session.exec(select(AccountWork)).all()), 1)
            self.assertEqual(len(session.exec(select(AccountWorkMetricSnapshot)).all()), 1)

    def test_incomplete_metrics_do_not_become_zero_totals(self):
        work = AccountWork(platform="douyin", account_id=1, **_norm_douyin_work({
            "aweme_id": "1", "statistics": {"play_count": 0, "digg_count": 5}}))
        snap = AccountStatSnapshot(account_id=1, date="2026-01-01")
        update_snapshot_totals(snap, [work])
        totals = current_totals(snap)
        self.assertEqual(totals["total_play"], 0)
        self.assertEqual(totals["total_like"], 5)
        self.assertIsNone(totals["total_comment"])
        self.assertIsNone(current_totals(AccountStatSnapshot(account_id=1, date="2025-01-01"))["total_play"])


class WorkDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_unimplemented_platform_does_not_use_douyin_fetcher(self):
        for platform in ("unknown_platform",):
            items, error = await fetch_account_works(None, None, platform, "123")
            self.assertEqual(items, [])
            self.assertTrue(error.startswith("unsupported:"))

    async def test_creator_collection_keeps_pages_and_rejects_incomplete_results(self):
        page = AsyncMock()
        cdp = AsyncMock()
        page.context.new_cdp_session.return_value = cdp
        cdp.send.side_effect = [
            {"result": {"value": {"items": [{"aweme_id": "101"}], "hasNext": False}}},
            {"result": {"value": {"items": [{"aweme_id": "102"}], "done": True}}},
        ]
        mgr = AsyncMock()
        mgr.new_page.return_value = page
        with patch("app.browser.douyin_creator_works.asyncio.sleep", new=AsyncMock()):
            works, err = await fetch_douyin_creator_works(mgr, None)
        self.assertEqual([w["aweme_id"] for w in works], ["101", "102"])
        self.assertEqual(err, "")
        page.close.assert_awaited_once()

        page.reset_mock()
        cdp.send.side_effect = [{"result": {"value": {"items": [{"aweme_id": "101"}]}}}] + [
            {"result": {"value": {"items": [{"aweme_id": "101"}]}}} for _ in range(15)
        ]
        with patch("app.browser.douyin_creator_works.asyncio.sleep", new=AsyncMock()):
            works, err = await fetch_douyin_creator_works(mgr, None)
        self.assertEqual(works, [])
        self.assertIn("未保存不完整结果", err)
