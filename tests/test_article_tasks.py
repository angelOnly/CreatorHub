"""文章任务的内容校验与未完成适配器的提交边界。"""
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException
from sqlmodel import Session, create_engine

from app.api.publishing import _validate_publish_media_for_platform, enqueue_publish_draft
from app.models import AccountIdReservation, DouyinAccount, PublishTask


class ArticleTaskTests(unittest.IsolatedAsyncioTestCase):
    def test_article_requires_title_and_body_without_losing_media(self):
        for platform in ('toutiao', 'sohu', 'qq_content'):
            self.assertEqual(_validate_publish_media_for_platform(
                platform, 'article', [], title='示例标题', desc='示例正文'), [])
            with self.assertRaises(HTTPException):
                _validate_publish_media_for_platform(platform, 'article', [], title='', desc='正文')
            with self.assertRaises(HTTPException):
                _validate_publish_media_for_platform(platform, 'article', ['missing.jpg'], title='标题', desc='正文')
        with self.assertRaises(HTTPException):
            _validate_publish_media_for_platform('weibo', 'article', [], title='标题', desc='正文')

    async def test_qq_local_publish_draft_cannot_be_enqueued(self):
        engine = create_engine('sqlite://')
        AccountIdReservation.__table__.create(engine)
        DouyinAccount.__table__.create(engine)
        PublishTask.__table__.create(engine)
        with Session(engine) as session:
            session.add(PublishTask(id=1, platform='qq_content', media_type='article',
                                    title='标题', desc='正文', status='draft'))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(engine) as session:
                yield session
        with patch('app.api.publishing.get_session', isolated_session):
            with self.assertRaises(HTTPException) as error:
                await enqueue_publish_draft(1)
        self.assertIn('只支持', str(error.exception.detail))
        engine.dispose()
