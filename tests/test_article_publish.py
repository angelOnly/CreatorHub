"""文章发布不得覆盖已有内容，提交边界丢失回执时需要核对。"""
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from app.platforms.articles.publish import publish_article


class Field:
    def __init__(self, value='', editable=False):
        self.value, self.editable = value, editable

    async def evaluate(self, *args):
        return self.editable

    async def input_value(self):
        return self.value

    async def inner_text(self):
        return self.value

    async def fill(self, text):
        self.value = text


class Button:
    def __init__(self, page):
        self.page = page

    async def count(self):
        return 1

    async def is_visible(self):
        return True

    async def is_enabled(self):
        return True

    async def click(self, **kwargs):
        self.page.clicks += 1
        if not self.page.success:
            raise RuntimeError('连接中断')

    @property
    def first(self):
        return self


class Page:
    def __init__(self, success=True):
        self.success, self.clicks, self.closed = success, 0, False

    async def goto(self, *args, **kwargs):
        pass

    def locator(self, selector):
        return self

    @property
    def first(self):
        return self

    async def wait_for(self, **kwargs):
        pass

    async def count(self):
        return 0

    def get_by_role(self, *args, **kwargs):
        return Button(self)

    def get_by_text(self, *args, **kwargs):
        return Button(self)

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True


class Manager:
    resident_sessions = False

    def __init__(self, page):
        self.page = page

    @asynccontextmanager
    async def temporary_headed_context(self, identity, keep_context=False):
        yield object()

    async def acquire_headed_page(self, *args, **kwargs):
        return self.page


class ArticlePublishTests(unittest.IsolatedAsyncioTestCase):
    async def publish(self, page, title, body, marks):
        identity = type('Identity', (), {'platform': 'toutiao'})()
        async def paste(editor, text):
            await editor.fill(text)
        with patch('app.platforms.articles.publish._first_visible', return_value=title), \
             patch('app.platforms.articles.publish._editor', return_value=body), \
             patch('app.platforms.articles.publish._paste_body', side_effect=paste), \
             patch('app.platforms.articles.publish._set_toutiao_cover'), \
             patch('app.platforms.articles.publish._prepare_submit_button', return_value=Button(page)):
            return await publish_article(Manager(page), identity, '{}', 'article', '测试标题', '测试正文', [],
                                         on_submit=lambda channel: marks.append(channel))

    async def test_existing_draft_is_not_overwritten(self):
        page, title, body, marks = Page(), Field('已有草稿'), Field('', True), []
        result = await self.publish(page, title, body, marks)
        self.assertIn('已有未提交内容', result[2])
        self.assertEqual((title.value, page.clicks, marks), ('已有草稿', 0, []))

    async def test_interrupted_submission_is_uncertain(self):
        page, title, body, marks = Page(False), Field(), Field('', True), []
        result = await self.publish(page, title, body, marks)
        self.assertTrue(result[2].startswith('write_uncertain:'))
        self.assertEqual((page.clicks, marks), (1, ['browser']))

    async def test_empty_editor_hint_is_not_a_user_draft(self):
        page, title, body, marks = Page(), Field(), Field('请输入正文', True), []
        result = await self.publish(page, title, body, marks)
        self.assertTrue(result[0])
        self.assertEqual(body.value, '测试正文')

    async def test_success_requires_visible_receipt(self):
        page, title, body, marks = Page(), Field(), Field('', True), []
        result = await self.publish(page, title, body, marks)
        self.assertEqual(result, (True, '', ''))
        self.assertEqual((title.value, body.value, page.clicks, marks), ('测试标题', '测试正文', 1, ['browser']))
