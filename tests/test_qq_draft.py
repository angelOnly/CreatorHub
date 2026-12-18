"""企鹅号只保存草稿、声明必选及结果不确定处理。"""
import unittest
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from sqlmodel import Session, create_engine

from app.api.publishing import (
    PublishIn, PublishUpdate, add_publish, enqueue_publish_draft, run_publish, update_publish,
)
from app.engine.publish_jobs import PublishJobMixin
from app.models import AccountIdReservation, DouyinAccount, PublishTask
from app.platforms.articles.qq_draft import save_qq_draft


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
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    @property
    async def value(self):
        response = MagicMock(ok=True)
        response.json = AsyncMock(return_value={
            'response': {'code': 0}, 'data': {'articleId': '20261209A123'},
        })
        return response


def _page(title, body, *, click_error=None):
    heading = MagicMock()
    heading.first = heading
    heading.wait_for = AsyncMock()
    heading.count = AsyncMock(return_value=1)
    heading.inner_text = AsyncMock(side_effect=['', title, title])
    heading.fill = AsyncMock()
    editor = MagicMock()
    editor.count = AsyncMock(return_value=1)
    editor.inner_text = AsyncMock(side_effect=['', body, body])
    selected = MagicMock()
    selected.wait_for = AsyncMock()
    selected.count = AsyncMock(return_value=1)
    selected.inner_text = AsyncMock(side_effect=['作者声明：该文章由AI生成', '该文章由AI生成'])
    choice = MagicMock()
    choice.filter.return_value = choice
    choice.count = AsyncMock(return_value=1)
    choice.click = AsyncMock()
    choice.locator.return_value.is_checked = AsyncMock(return_value=True)
    buttons = {}
    for name in ('添加内容自主声明', '确认', '存草稿'):
        button = MagicMock()
        button.count = AsyncMock(return_value=1)
        button.click = AsyncMock(side_effect=click_error if name == '存草稿' else None)
        button.is_visible = AsyncMock(return_value=True)
        button.is_enabled = AsyncMock(return_value=True)
        buttons[name] = button
    page = MagicMock()
    page.goto = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    page.is_closed.return_value = False
    page.close = AsyncMock()
    page.expect_response.return_value = _ResponseContext()
    page.get_by_role.side_effect = lambda role, name, exact: buttons[name]
    page.locator.side_effect = lambda selector: (
        heading if selector.startswith('.omui-articletitle') else
        editor if selector.startswith('.ProseMirror') else
        choice if selector == 'label' else selected
    )
    return page, buttons


class QQDraftTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_draft_with_explicit_declaration_can_be_queued(self):
        engine = create_engine('sqlite://')
        for model in (AccountIdReservation, DouyinAccount, PublishTask):
            model.__table__.create(engine)
        with Session(engine) as session:
            session.add(DouyinAccount(id=1, platform='qq_content', storage_state='{}'))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(engine) as session:
                yield session

        fields = dict(account_id=1, media_type='article', title='企鹅草稿测试标题', desc='正文')
        with patch('app.api.publishing.get_session', isolated_session):
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(**fields, publish_action='publish',
                                            qq_options={'declaration': '该文章由AI生成'}))
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(**fields, publish_action='draft'))
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(**fields, publish_action='draft',
                                            qq_options={'declaration': '内容为转载'}))
            with self.assertRaises(HTTPException):
                await add_publish(PublishIn(**fields, publish_action='draft', topics='话题',
                                            qq_options={'declaration': '该文章由AI生成'}))
            task = await add_publish(PublishIn(**fields, publish_action='draft',
                                               qq_options={'declaration': '该文章由AI生成'}))
            self.assertEqual((task['status'], task['publish_action']), ('pending', 'draft'))
            self.assertEqual(task['qq_options']['declaration'], '该文章由AI生成')
            with self.assertRaises(HTTPException):
                await update_publish(task['id'], PublishUpdate(publish_action='publish'))
            local = await add_publish(PublishIn(**fields, save_as_draft=True))
            with self.assertRaises(HTTPException):
                await enqueue_publish_draft(local['id'])
            with patch('app.api.publishing.app_runtime.engine', object()):
                self.assertIn('只支持', (await run_publish(local['id']))['error'])
        engine.dispose()

    async def test_save_reopens_matching_draft_and_never_clicks_publish(self):
        title, body = '企鹅草稿测试标题', '测试正文'
        page, buttons = _page(title, body)
        marks = []
        with patch('app.platforms.articles.qq_draft._paste_body', new_callable=AsyncMock), \
             patch('app.platforms.articles.qq_draft._find_draft', new_callable=AsyncMock,
                   return_value='https://om.qq.com/main/creation/article?articleId=20261209A123'):
            result = await save_qq_draft(
                _Manager(page), SimpleNamespace(platform='qq_content'), '{}', 'article',
                title, body, [], qq_options={'declaration': '该文章由AI生成'},
                save_as_draft=True, on_submit=lambda channel: marks.append(channel),
            )
        self.assertTrue(result[0])
        self.assertEqual(marks, ['browser'])
        buttons['存草稿'].click.assert_awaited_once()
        self.assertNotIn('发布', [call.kwargs.get('name') for call in page.get_by_role.call_args_list])

    async def test_existing_editor_content_is_not_overwritten(self):
        title, body = '企鹅草稿测试标题', '测试正文'
        page, buttons = _page(title, body)
        heading = page.locator('.omui-articletitle__title1 .omui-inputautogrowing__inner')
        heading.inner_text = AsyncMock(return_value='其他未处理的内容')
        marks = []
        result = await save_qq_draft(
            _Manager(page), SimpleNamespace(platform='qq_content'), '{}', 'article',
            title, body, [], qq_options={'declaration': '该文章由AI生成'},
            save_as_draft=True, on_submit=lambda channel: marks.append(channel),
        )
        self.assertIn('已有自动保存内容', result[2])
        self.assertEqual(marks, [])
        heading.fill.assert_not_awaited()
        buttons['存草稿'].click.assert_not_awaited()

    async def test_lost_save_response_is_uncertain_without_retry(self):
        title, body = '企鹅草稿测试标题', '测试正文'
        page, buttons = _page(title, body, click_error=RuntimeError('断线'))
        marks = []
        with patch('app.platforms.articles.qq_draft._paste_body', new_callable=AsyncMock):
            result = await save_qq_draft(
                _Manager(page), SimpleNamespace(platform='qq_content'), '{}', 'article',
                title, body, [], qq_options={'declaration': '该文章由AI生成'},
                save_as_draft=True, on_submit=lambda channel: marks.append(channel),
            )
        self.assertTrue(result[2].startswith('write_uncertain:'))
        self.assertEqual(marks, ['browser'])
        buttons['存草稿'].click.assert_awaited_once()

    async def test_engine_blocks_formal_publish_before_opening_browser(self):
        engine = create_engine('sqlite://')
        for model in (AccountIdReservation, DouyinAccount, PublishTask):
            model.__table__.create(engine)
        with Session(engine) as session:
            session.add(DouyinAccount(id=1, platform='qq_content', storage_state='{}'))
            session.add(PublishTask(id=1, platform='qq_content', account_id=1,
                                    media_type='article', status='pending',
                                    publish_action='publish'))
            session.commit()

        @contextmanager
        def isolated_session():
            with Session(engine) as session:
                yield session

        runner = SimpleNamespace(_task_deferral=lambda task: None, _proxy_bad=lambda account: False)
        with patch('app.engine.publish_jobs.get_session', isolated_session):
            result = await PublishJobMixin._publish_task_locked(runner, 1)
        self.assertIn('只支持', result['error'])
        with Session(engine) as session:
            self.assertEqual(session.get(PublishTask, 1).status, 'failed')
        engine.dispose()
