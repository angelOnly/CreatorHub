"""公众号草稿输入、保存回执和重复提交边界。"""
import unittest
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlmodel import Session, create_engine

from app.api.publishing import (
    PublishIn, PublishUpdate, WechatOptions, _validate_publish_media_for_platform,
    _validate_wechat_action, add_publish, update_publish,
)
from app.models import AccountIdReservation, DouyinAccount, PublishTask
from app.platforms.wechat_mp.publish import _cover_upload, _saved_draft_id, save_wechat_draft


class _Locator:
    @property
    def first(self):
        return self

    async def wait_for(self, **kwargs):
        pass

    def filter(self, **kwargs):
        return self


class _Page:
    def __init__(self):
        self.url = ''
        self.closed = False

    async def goto(self, url, **kwargs):
        self.url = 'https://mp.weixin.qq.com/cgi-bin/home?token=42' if url.endswith('.com/') else url

    def locator(self, selector):
        return _Locator()

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True


class _Manager:
    resident_sessions = False

    def __init__(self, page):
        self.page = page

    @asynccontextmanager
    async def temporary_headed_context(self, identity, keep_context=False):
        yield object()

    async def acquire_headed_page(self, *args, **kwargs):
        return self.page


class WechatDraftTests(unittest.IsolatedAsyncioTestCase):
    def test_only_text_html_draft_is_accepted(self):
        self.assertEqual(_validate_publish_media_for_platform(
            'wechat_mp', 'article', [], title='标题', desc='<p>正文<strong>加粗</strong></p>'), [])
        for markup in ('<p></p>', '<p>正文<img src="example.png"></p>'):
            with self.assertRaises(HTTPException):
                _validate_publish_media_for_platform(
                    'wechat_mp', 'article', [], title='标题', desc=markup)
        with self.assertRaises(HTTPException):
            _validate_wechat_action('wechat_mp', 'publish', '')

    def test_saved_id_requires_same_session_and_known_editor(self):
        url = ('https://mp.weixin.qq.com/cgi-bin/appmsg?'
               't=media/appmsg_edit&action=edit&token=42&appmsgid=812')
        self.assertEqual(_saved_draft_id(url, '42'), '812')
        self.assertEqual(_saved_draft_id(url, '99'), '')
        self.assertEqual(_saved_draft_id(url.replace('appmsg_edit', 'other'), '42'), '')

    def test_same_filename_different_covers_do_not_collide(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / 'first' / 'cover.jpg'
            second = Path(directory) / 'second' / 'cover.jpg'
            first.parent.mkdir()
            second.parent.mkdir()
            first.write_bytes(b'one')
            second.write_bytes(b'two')
            first_name, first_payload = _cover_upload(first)
            second_name, _ = _cover_upload(second)
            self.assertNotEqual(first_name, second_name)
            self.assertEqual(first_payload['buffer'], b'one')
            self.assertEqual(_cover_upload(first)[0], first_name)

    async def test_lost_click_response_is_uncertain(self):
        page = _Page()
        name = type('Name', (), {'inner_text': AsyncMock(return_value='测试公众号')})()
        heading = type('Heading', (), {
            'inner_text': AsyncMock(return_value=''), 'fill': AsyncMock(),
        })()
        body = type('Body', (), {
            'inner_text': AsyncMock(return_value=''), 'evaluate': AsyncMock(return_value=''),
        })()
        button = type('Button', (), {'click': AsyncMock(side_effect=RuntimeError('断开'))})()
        marks = []
        with patch('app.platforms.wechat_mp.publish._visible',
                   side_effect=[name, heading, body, button]), \
             patch('app.platforms.wechat_mp.publish._wait_matching', return_value=True):
            result = await save_wechat_draft(
                _Manager(page), object(), '{}', 'article', '标题', '<p>正文</p>', [],
                expected_name='测试公众号', save_as_draft=True,
                on_submit=lambda channel: marks.append(channel),
            )
        self.assertTrue(result[2].startswith('write_uncertain:'))
        self.assertEqual(marks, ['browser'])
        button.click.assert_awaited_once()

    async def test_existing_editor_text_is_not_overwritten(self):
        page = _Page()
        name = type('Name', (), {'inner_text': AsyncMock(return_value='测试公众号')})()
        heading = type('Heading', (), {
            'inner_text': AsyncMock(return_value=''), 'fill': AsyncMock(),
        })()
        body = type('Body', (), {'evaluate': AsyncMock(return_value='已有正文')})()
        marks = []
        with patch('app.platforms.wechat_mp.publish._visible',
                   side_effect=[name, heading, body]):
            result = await save_wechat_draft(
                _Manager(page), object(), '{}', 'article', '标题', '<p>正文</p>', [],
                expected_name='测试公众号', save_as_draft=True,
                on_submit=lambda channel: marks.append(channel),
            )
        self.assertIn('已有内容', result[2])
        heading.fill.assert_not_awaited()
        self.assertEqual(marks, [])

    async def test_cover_failure_stops_before_save(self):
        page = _Page()
        name = type('Name', (), {'inner_text': AsyncMock(return_value='测试公众号')})()
        heading = type('Heading', (), {
            'inner_text': AsyncMock(return_value=''), 'fill': AsyncMock(),
        })()
        body = type('Body', (), {'evaluate': AsyncMock(return_value='')})()
        marks = []
        with patch('app.platforms.wechat_mp.publish._visible',
                   side_effect=[name, heading, body]), \
             patch('app.platforms.wechat_mp.publish._wait_matching', return_value=True), \
             patch('app.platforms.wechat_mp.publish._set_cover',
                   side_effect=RuntimeError('封面上传失败')):
            result = await save_wechat_draft(
                _Manager(page), object(), '{}', 'article', '标题', '<p>正文</p>', [],
                expected_name='测试公众号', cover_path='cover.jpg', save_as_draft=True,
                on_submit=lambda channel: marks.append(channel),
            )
        self.assertIn('保存前操作失败', result[2])
        self.assertEqual(marks, [])

    async def test_unconfirmed_saved_metadata_is_uncertain(self):
        page = _Page()
        name = type('Name', (), {'inner_text': AsyncMock(return_value='测试公众号')})()
        heading = type('Heading', (), {
            'inner_text': AsyncMock(return_value=''), 'fill': AsyncMock(),
        })()
        body = type('Body', (), {'evaluate': AsyncMock(return_value='')})()
        async def click(**kwargs):
            page.url = ('https://mp.weixin.qq.com/cgi-bin/appmsg?'
                        't=media/appmsg_edit&action=edit&token=42&appmsgid=812')
        button = type('Button', (), {'click': AsyncMock(side_effect=click)})()
        marks = []
        with patch('app.platforms.wechat_mp.publish._visible',
                   side_effect=[name, heading, body, button]), \
             patch('app.platforms.wechat_mp.publish._wait_matching', return_value=True), \
             patch('app.platforms.wechat_mp.publish._wait_metadata',
                   side_effect=[True, False]):
            result = await save_wechat_draft(
                _Manager(page), object(), '{}', 'article', '标题', '<p>正文</p>', [],
                expected_name='测试公众号', save_as_draft=True,
                on_submit=lambda channel: marks.append(channel),
            )
        self.assertTrue(result[2].startswith('write_uncertain:'))
        self.assertEqual(marks, ['browser'])

    async def test_task_api_preserves_html_and_rejects_publish(self):
        engine = create_engine('sqlite://')
        AccountIdReservation.__table__.create(engine)
        DouyinAccount.__table__.create(engine)
        PublishTask.__table__.create(engine)
        with Session(engine) as session:
            session.add(DouyinAccount(id=1, platform='wechat_mp', nickname='测试公众号',
                                      storage_state='{}', creator_storage_state='{}'))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(engine) as session:
                yield session

        markup = '<p>正文<strong>加粗</strong></p>'
        with patch('app.api.publishing.get_session', isolated_session), \
             tempfile.NamedTemporaryFile(suffix='.jpg') as cover:
            cover.write(b'cover')
            cover.flush()
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(account_id=1, media_type='article',
                                            title='标题', desc=markup, publish_action='publish'))
            task = await add_publish(PublishIn(account_id=1, media_type='article',
                                               title='标题', desc=markup, publish_action='draft',
                                               cover_path=cover.name,
                                               wechat_options=WechatOptions(
                                                   author='测试作者', digest='测试摘要', ai_generated=True)))
            self.assertEqual((task['desc'], task['publish_action']), (markup, 'draft'))
            self.assertEqual(task['cover_path'], cover.name)
            self.assertEqual(task['wechat_options'], {
                'author': '测试作者', 'digest': '测试摘要', 'ai_generated': True,
            })
            edited = await update_publish(task['id'], PublishUpdate(
                wechat_options=WechatOptions(author='新作者', digest='新摘要', ai_generated=True),
                keep_draft=True,
            ))
            self.assertEqual(edited['wechat_options']['author'], '新作者')
            self.assertEqual(edited['wechat_options']['digest'], '新摘要')
            with self.assertRaises(HTTPException):
                await update_publish(task['id'], PublishUpdate(publish_action='publish'))
            with Session(engine) as session:
                self.assertEqual(session.get(PublishTask, task['id']).publish_action, 'draft')
        engine.dispose()
