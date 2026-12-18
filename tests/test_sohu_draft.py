"""搜狐号只存平台草稿及保存结果不确定时的处理。"""
import unittest
import tempfile
import io
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from PIL import Image, ImageDraw
from sqlmodel import Session, create_engine

from app.api.publishing import (
    PublishIn, PublishUpdate, SohuBodyBlock, SohuOptions, add_publish,
    enqueue_publish_draft, get_sohu_publish_media, run_publish, update_publish,
)
from app.engine.publish_jobs import PublishJobMixin
from app.models import AccountIdReservation, DouyinAccount, PublishTask
from app.platforms.articles.sohu_draft import (
    _cover_matches, _guard_draft_request, _matches, _set_cover, save_sohu_draft, sohu_block_parts,
)


def _text_options(text):
    return {'body_blocks': [{'kind': 'text', 'text': text}]}


class _Manager:
    resident_sessions = False

    def __init__(self, page):
        self.page = page

    @asynccontextmanager
    async def temporary_headed_context(self, identity, keep_context=False):
        yield object()

    async def acquire_headed_page(self, *args, **kwargs):
        return self.page


class _ResponseContext:
    def __init__(self, response=None):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    @property
    async def value(self):
        return self.response


def _browser_page(title, body, *, click_error=None):
    heading = MagicMock()
    heading.first = heading
    heading.wait_for = AsyncMock()
    heading.count = AsyncMock(return_value=1)
    heading.input_value = AsyncMock(side_effect=['', title, title])
    heading.fill = AsyncMock()
    editor = MagicMock()
    editor.count = AsyncMock(return_value=1)
    editor.inner_text = AsyncMock(side_effect=['', body, body])
    editor.locator.return_value.evaluate_all = AsyncMock(return_value=[])
    button = MagicMock()
    button.filter.return_value = button
    button.count = AsyncMock(return_value=1)
    button.is_visible = AsyncMock(return_value=True)
    button.inner_text = AsyncMock(return_value='存草稿')
    button.wait_for = AsyncMock()
    button.click = AsyncMock(side_effect=click_error)
    edit = MagicMock()
    edit.count = AsyncMock(return_value=1)
    edit.click = AsyncMock()
    card = MagicMock()
    card.get_by_text.return_value = edit
    response = MagicMock(ok=True)
    response.json = AsyncMock(return_value={'success': True, 'data': 123})
    page = MagicMock()
    page.url = 'https://mp.sohu.com/mpfe/v4/contentManagement/news/addarticle?id=123'
    page.goto = AsyncMock()
    page.wait_for_url = AsyncMock()
    page.is_closed.return_value = False
    page.close = AsyncMock()
    page.route = AsyncMock()
    page.unroute = AsyncMock()
    page.expect_response.return_value = _ResponseContext(response)
    page.expect_navigation.return_value = _ResponseContext()
    page.locator.side_effect = lambda selector: (
        heading if selector.startswith('input') else
        editor if selector.startswith('.ql-editor') else button
    )
    return page, button, card, edit


class SohuDraftTests(unittest.IsolatedAsyncioTestCase):
    async def test_later_draft_requests_must_reuse_existing_id(self):
        request = MagicMock()
        request.url = 'https://mp.sohu.com/mpbp/bp/news/v4/news/draft/v2'
        request.method = 'POST'
        route = MagicMock(request=request)
        route.abort = AsyncMock()
        route.continue_ = AsyncMock()
        request.post_data_json = {'id': 0, 'auto': True}
        await _guard_draft_request(route, '123')
        route.abort.assert_awaited_once()
        route.continue_.assert_not_awaited()
        request.post_data_json = {'id': 123}
        await _guard_draft_request(route, '123')
        route.continue_.assert_awaited_once()

    async def test_reopened_topics_can_be_reordered_but_not_lost(self):
        title, body = '搜狐草稿测试标题', '测试正文'
        page, _, _, _ = _browser_page(title, body)
        heading, editor = page.locator('input'), page.locator('.ql-editor')
        heading.input_value = AsyncMock(return_value=title)
        tags = MagicMock()
        tags.all_inner_texts = AsyncMock(side_effect=[['话题二', '话题一'], ['话题二']])
        page.locator.side_effect = lambda selector: (
            heading if selector.startswith('input') else
            editor if selector.startswith('.ql-editor') else tags
        )
        with patch('app.platforms.articles.sohu_draft._body_text',
                   new_callable=AsyncMock, return_value=body), \
             patch('app.platforms.articles.sohu_draft._mixed_segments',
                   new_callable=AsyncMock, return_value=[body]):
            self.assertTrue(await _matches(page, title, body, [], '', ['话题一', '话题二'], _text_options(body)))
            self.assertFalse(await _matches(page, title, body, [], '', ['话题一', '话题二'], _text_options(body)))

    def test_body_blocks_preserve_order_and_reject_missing_images(self):
        blocks = [
            {'kind': 'text', 'text': '第一段'},
            {'kind': 'image', 'path': 'first.png'},
            {'kind': 'text', 'text': '第二段'},
            {'kind': 'image', 'path': 'second.png'},
        ]
        self.assertEqual(sohu_block_parts({'body_blocks': blocks}),
                         ('第一段\n\n第二段', ['first.png', 'second.png']))
        with self.assertRaises(ValueError):
            sohu_block_parts({'body_blocks': [{'kind': 'image', 'path': ''}]})

    async def test_reopened_image_position_must_match_body_blocks(self):
        title, body = '搜狐图文草稿测试', '第一段\n\n第二段'
        page, _, _, _ = _browser_page(title, body)
        heading, editor = page.locator('input'), page.locator('.ql-editor')
        heading.input_value = AsyncMock(return_value=title)
        tags = MagicMock()
        tags.all_inner_texts = AsyncMock(return_value=[])
        page.locator.side_effect = lambda selector: (
            heading if selector.startswith('input') else
            editor if selector.startswith('.ql-editor') else tags
        )
        options = {'body_blocks': [
            {'kind': 'text', 'text': '第一段'},
            {'kind': 'image', 'path': 'one.png'},
            {'kind': 'text', 'text': '第二段'},
        ]}
        editor.locator.return_value.evaluate_all = AsyncMock(return_value=['https://example.org/image'])
        with patch('app.platforms.articles.sohu_draft._body_text', new_callable=AsyncMock, return_value=body), \
             patch('app.platforms.articles.sohu_draft._image_matches', new_callable=AsyncMock, return_value=True), \
             patch('app.platforms.articles.sohu_draft._mixed_segments',
                   new_callable=AsyncMock, side_effect=[['第一段', '第二段'], ['第一段第二段', '']]):
            self.assertTrue(await _matches(page, title, body, ['one.png'], '', [], options))
            self.assertFalse(await _matches(page, title, body, ['one.png'], '', [], options))

    async def test_cover_verification_compares_images_not_urls(self):
        response = MagicMock(ok=True)
        content = io.BytesIO()
        Image.new('RGB', (800, 600), '#34618a').save(content, format='PNG')
        response.body = AsyncMock(return_value=content.getvalue())
        cover = MagicMock()
        cover.count = AsyncMock(return_value=1)
        cover.is_visible = AsyncMock(return_value=True)
        cover.evaluate = AsyncMock(return_value='url("https://example.com/platform-version")')
        page = MagicMock()
        page.locator.return_value = cover
        page.context.request.get = AsyncMock(return_value=response)
        with tempfile.TemporaryDirectory() as folder:
            image = str(Path(folder) / 'cover.png')
            Image.new('RGB', (1200, 900), '#34618a').save(image)
            self.assertTrue(await _cover_matches(page, image))
            similar = Image.new('RGB', (1200, 900), '#34618a')
            ImageDraw.Draw(similar).rectangle((300, 300, 430, 350), fill='white')
            similar.save(image)
            self.assertFalse(await _cover_matches(page, image))
            Image.new('RGB', (1200, 900), '#7d4d40').save(image)
            self.assertFalse(await _cover_matches(page, image))

    async def test_existing_cover_is_cleared_before_upload(self):
        preview = MagicMock()
        preview.is_visible = AsyncMock(return_value=True)
        preview.wait_for = AsyncMock()
        opener = MagicMock()
        opener.click = AsyncMock()
        clear = MagicMock()
        clear.click = AsyncMock()
        preview.locator.return_value = clear
        area = MagicMock()
        area.evaluate = AsyncMock()
        area.hover = AsyncMock()
        area.locator.side_effect = lambda selector: (
            preview if selector == '.pic-cover' else opener
        )
        entry = MagicMock()
        entry.click = AsyncMock()
        entry.wait_for = AsyncMock()
        entry.set_input_files = AsyncMock()
        dialog = MagicMock()
        dialog.get_by_text.return_value = entry
        dialog.locator.return_value = entry
        page = MagicMock()
        page.locator.side_effect = lambda selector: area if selector == '.cover-button' else dialog
        with patch('app.platforms.articles.sohu_draft._cover_matches', new_callable=AsyncMock, return_value=True):
            await _set_cover(page, 'cover.png')
        clear.click.assert_awaited_once()
        opener.click.assert_awaited_once()

    async def test_platform_draft_is_saved_and_reopened(self):
        title, body = '搜狐草稿测试标题', '测试正文'
        page, button, card, edit = _browser_page(title, body)
        identity = type('Identity', (), {'platform': 'sohu'})()
        marks = []
        with patch('app.platforms.articles.sohu_draft._open_list', new_callable=AsyncMock), \
             patch('app.platforms.articles.sohu_draft._draft_cards',
                   new_callable=AsyncMock, side_effect=[{}, {'123': card}]), \
             patch('app.platforms.articles.sohu_draft._paste_body', new_callable=AsyncMock), \
             patch('app.platforms.articles.sohu_draft._body_text', new_callable=AsyncMock, return_value=body), \
             patch('app.platforms.articles.sohu_draft._matches', new_callable=AsyncMock, return_value=True), \
             patch('app.platforms.articles.sohu_draft._wait_auto_settle', new_callable=AsyncMock):
            result = await save_sohu_draft(
                _Manager(page), identity, '{}', 'article', title, body, [],
                save_as_draft=True, sohu_options=_text_options(body),
                on_submit=lambda channel: marks.append(channel),
            )
        self.assertTrue(result[0])
        self.assertEqual(marks, ['browser'])
        button.click.assert_awaited_once()
        edit.click.assert_awaited_once()
        card.get_by_text.assert_called_once_with('编辑', exact=True)

    async def test_lost_save_response_is_uncertain_without_retry(self):
        title, body = '搜狐草稿测试标题', '测试正文'
        page, button, _, _ = _browser_page(title, body, click_error=RuntimeError('断线'))
        identity = type('Identity', (), {'platform': 'sohu'})()
        marks = []
        with patch('app.platforms.articles.sohu_draft._open_list', new_callable=AsyncMock), \
             patch('app.platforms.articles.sohu_draft._draft_cards',
                   new_callable=AsyncMock, return_value={}), \
             patch('app.platforms.articles.sohu_draft._paste_body', new_callable=AsyncMock), \
             patch('app.platforms.articles.sohu_draft._body_text', new_callable=AsyncMock, return_value=body), \
             patch('app.platforms.articles.sohu_draft._matches', new_callable=AsyncMock, return_value=True), \
             patch('app.platforms.articles.sohu_draft._wait_auto_settle', new_callable=AsyncMock):
            result = await save_sohu_draft(
                _Manager(page), identity, '{}', 'article', title, body, [],
                save_as_draft=True, sohu_options=_text_options(body),
                on_submit=lambda channel: marks.append(channel),
            )
        self.assertTrue(result[2].startswith('write_uncertain:'))
        self.assertEqual(marks, ['browser'])
        button.click.assert_awaited_once()

    async def test_failure_after_first_edit_is_uncertain_before_save_click(self):
        title, body = '搜狐草稿测试标题', '测试正文'
        page, button, _, _ = _browser_page(title, body)
        heading = page.locator('input')
        heading.fill.side_effect = RuntimeError('编辑器断线')
        identity = type('Identity', (), {'platform': 'sohu'})()
        marks = []
        with patch('app.platforms.articles.sohu_draft._open_list', new_callable=AsyncMock), \
             patch('app.platforms.articles.sohu_draft._draft_cards',
                   new_callable=AsyncMock, return_value={}):
            result = await save_sohu_draft(
                _Manager(page), identity, '{}', 'article', title, body, [],
                save_as_draft=True, sohu_options=_text_options(body),
                on_submit=lambda channel: marks.append(channel),
            )
        self.assertTrue(result[2].startswith('write_uncertain:'))
        self.assertEqual(marks, ['browser'])
        button.click.assert_not_awaited()

    async def test_rejects_publish_before_opening_browser(self):
        page = MagicMock()
        identity = type('Identity', (), {'platform': 'sohu'})()
        result = await save_sohu_draft(
            _Manager(page), identity, '{}', 'article', '搜狐草稿测试标题', '正文', [],
            save_as_draft=False,
        )
        self.assertIn('只支持', result[2])
        page.goto.assert_not_called()

    async def test_task_api_allows_only_draft_and_keeps_old_local_draft_safe(self):
        engine = create_engine('sqlite://')
        for model in (AccountIdReservation, DouyinAccount, PublishTask):
            model.__table__.create(engine)
        with Session(engine) as session:
            session.add(DouyinAccount(id=1, platform='sohu', storage_state='{}'))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(engine) as session:
                yield session

        with patch('app.api.publishing.get_session', isolated_session):
            fields = dict(account_id=1, media_type='article', title='搜狐草稿测试标题', desc='正文',
                          sohu_options=SohuOptions(body_blocks=[SohuBodyBlock(kind='text', text='正文')]))
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(**fields, publish_action='publish'))
            task = await add_publish(PublishIn(**fields, publish_action='draft'))
            self.assertEqual((task['status'], task['publish_action']), ('pending', 'draft'))
            with self.assertRaises(HTTPException):
                await update_publish(task['id'], PublishUpdate(publish_action='publish'))
            local = await add_publish(PublishIn(**fields, publish_action='publish', save_as_draft=True))
            with self.assertRaises(HTTPException):
                await enqueue_publish_draft(local['id'])
            with patch('app.api.publishing.app_runtime.engine', object()):
                self.assertIn('只支持', (await run_publish(local['id']))['error'])
            with Session(engine) as session:
                row = session.get(PublishTask, local['id'])
                row.status = 'pending'
                session.add(row)
                session.commit()
            runner = type('Runner', (), {
                '_task_deferral': lambda self, task: None,
                '_proxy_bad': lambda self, account: False,
            })()
            with patch('app.engine.publish_jobs.get_session', isolated_session):
                self.assertIn('只支持', (await PublishJobMixin._publish_task_locked(
                    runner, local['id']))['error'])
            saved = await update_publish(local['id'], PublishUpdate(publish_action='draft', keep_draft=True))
            self.assertEqual(saved['status'], 'draft')
            queued = await enqueue_publish_draft(local['id'])
            self.assertEqual((queued['status'], queued['publish_action']), ('pending', 'draft'))
        engine.dispose()

    async def test_task_preserves_media_topics_and_sohu_options(self):
        engine = create_engine('sqlite://')
        for model in (AccountIdReservation, DouyinAccount, PublishTask):
            model.__table__.create(engine)
        with Session(engine) as session:
            session.add(DouyinAccount(id=1, platform='sohu', storage_state='{}'))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(engine) as session:
                yield session

        with patch('app.api.publishing.get_session', isolated_session), \
             tempfile.NamedTemporaryFile(suffix='.png') as image:
            image.write(b'fixture')
            image.flush()
            blocks = [SohuBodyBlock(kind='text', text='测试正文' * 30),
                      SohuBodyBlock(kind='image', path=image.name)]
            opts = SohuOptions(digest='摘要', attribute='知识科普',
                               statement='含有AI生成内容', login_only=True,
                               reference_url='https://example.org/', body_blocks=blocks)
            task = await add_publish(PublishIn(
                account_id=1, media_type='article', title='搜狐草稿测试标题',
                desc='测试正文' * 30, media_paths=[image.name], cover_path=image.name,
                topics='资本AI动力', publish_action='draft', sohu_options=opts,
            ))
            self.assertEqual((task['media_count'], task['cover_path'], task['topics']),
                             (1, image.name, '资本AI动力'))
            self.assertEqual(task['sohu_options'], opts.model_dump())
            changed = SohuOptions(digest='新摘要', attribute='经验教程',
                                  statement='含有AI生成内容', login_only=False,
                                  reference_url='https://example.org/', body_blocks=blocks)
            edited = await update_publish(task['id'], PublishUpdate(
                sohu_options=changed, keep_draft=True,
            ))
            self.assertEqual((edited['status'], edited['sohu_options']),
                             ('draft', changed.model_dump()))
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(
                    account_id=1, media_type='article', title='搜狐草稿测试标题',
                    desc='正文太短', publish_action='draft',
                    sohu_options=SohuOptions(login_only=True, body_blocks=[
                        SohuBodyBlock(kind='text', text='正文太短')]),
                ))
        engine.dispose()

    async def test_mixed_blocks_are_the_task_content_and_can_be_reordered(self):
        engine = create_engine('sqlite://')
        for model in (AccountIdReservation, DouyinAccount, PublishTask):
            model.__table__.create(engine)
        with Session(engine) as session:
            session.add(DouyinAccount(id=1, platform='sohu', storage_state='{}'))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(engine) as session:
                yield session

        with patch('app.api.publishing.get_session', isolated_session), \
             tempfile.NamedTemporaryFile(suffix='.png') as first, \
             tempfile.NamedTemporaryFile(suffix='.png') as second:
            first.write(b'first'); first.flush()
            second.write(b'second'); second.flush()
            blocks = [
                SohuBodyBlock(kind='text', text='第一段'),
                SohuBodyBlock(kind='image', path=first.name),
                SohuBodyBlock(kind='text', text='第二段'),
                SohuBodyBlock(kind='image', path=second.name),
            ]
            options = SohuOptions(body_blocks=blocks, reference_url='https://example.org/source')
            task = await add_publish(PublishIn(
                account_id=1, media_type='article', title='搜狐图文草稿测试',
                publish_action='draft', sohu_options=options,
            ))
            self.assertEqual(task['desc'], '第一段\n\n第二段')
            self.assertEqual(task['media_count'], 2)
            self.assertEqual(task['sohu_options']['reference_url'], 'https://example.org/source')
            self.assertEqual(str((await get_sohu_publish_media(task['id'], 0)).path), first.name)
            partial = await update_publish(task['id'], PublishUpdate(
                keep_draft=True, sohu_options=SohuOptions(digest='更新摘要'),
            ))
            self.assertEqual(partial['desc'], '第一段\n\n第二段')
            self.assertEqual(partial['media_count'], 2)
            self.assertEqual(partial['sohu_options']['reference_url'], 'https://example.org/source')
            blocks[1], blocks[3] = blocks[3], blocks[1]
            edited = await update_publish(task['id'], PublishUpdate(
                keep_draft=True, sohu_options=SohuOptions(body_blocks=blocks),
            ))
            self.assertEqual(edited['sohu_options']['body_blocks'][1]['path'], second.name)
            self.assertEqual(str((await get_sohu_publish_media(task['id'], 0)).path), second.name)
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(
                    account_id=1, media_type='article', title='搜狐图文草稿测试',
                    desc='与正文块不一致', publish_action='draft', sohu_options=options,
                ))
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(
                    account_id=1, media_type='article', title='搜狐图文草稿测试',
                    publish_action='draft',
                    sohu_options=SohuOptions(body_blocks=blocks, reference_url='不是链接'),
                ))
        engine.dispose()

    async def test_partial_options_edit_does_not_erase_old_format_draft(self):
        engine = create_engine('sqlite://')
        PublishTask.__table__.create(engine)
        with Session(engine) as session:
            session.add(PublishTask(id=1, platform='sohu', media_type='article',
                                    title='历史搜狐草稿标题', desc='原有正文',
                                    media_json='[]', sohu_options_json='{}', status='draft'))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(engine) as session:
                yield session

        with patch('app.api.publishing.get_session', isolated_session):
            with self.assertRaises(HTTPException):
                await update_publish(1, PublishUpdate(
                    keep_draft=True, sohu_options=SohuOptions(digest='新摘要'),
                ))
        with Session(engine) as session:
            self.assertEqual(session.get(PublishTask, 1).desc, '原有正文')
        engine.dispose()
