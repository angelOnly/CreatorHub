"""微博矩阵群发使用隔离数据库验证任务创建与能力边界。"""
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException
from sqlmodel import Session, create_engine

from app.api.matrix import MatrixBatchPublishIn, create_matrix_batch_publish
from app.models import AccountIdReservation, DouyinAccount, PublishTask


class WeiboMatrixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        AccountIdReservation.__table__.create(self.engine)
        DouyinAccount.__table__.create(self.engine)
        PublishTask.__table__.create(self.engine)
        with Session(self.engine) as session:
            session.add(DouyinAccount(id=1, platform="weibo", storage_state="test"))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(self.engine) as session:
                yield session

        self.session_patch = patch("app.api.matrix.get_session", isolated_session)
        self.session_patch.start()

    def tearDown(self):
        self.session_patch.stop()
        self.engine.dispose()

    async def test_text_creates_pending_task_and_local_draft(self):
        result = await create_matrix_batch_publish(MatrixBatchPublishIn(account_ids=[1], desc="测试文字"))
        self.assertEqual(result["created_count"], 1)
        self.assertEqual((result["tasks"][0]["platform"], result["tasks"][0]["status"]), ("weibo", "pending"))
        draft = await create_matrix_batch_publish(MatrixBatchPublishIn(
            account_ids=[1], desc="草稿", save_as_draft=True, publish_action="draft"))
        self.assertEqual((draft["tasks"][0]["status"], draft["tasks"][0]["publish_action"]), ("draft", "publish"))

    async def test_rejects_media_platform_draft_and_empty_text(self):
        for fields, expected in [
            ({"desc": "正文", "media_paths": ["video.mp4"]}, "图片和视频"),
            ({"desc": "正文", "publish_action": "draft"}, "平台草稿箱"),
            ({}, "填写正文或标题"),
        ]:
            with self.subTest(fields=fields), self.assertRaises(HTTPException) as error:
                await create_matrix_batch_publish(MatrixBatchPublishIn(account_ids=[1], **fields))
            self.assertIn(expected, str(error.exception.detail))


if __name__ == "__main__":
    unittest.main()
