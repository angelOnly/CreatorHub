"""微博发布的提交边界和可见范围回归。"""
import unittest
from contextlib import asynccontextmanager

from fastapi import HTTPException

from app.api.publishing import _validate_publish_media_for_platform
from app.platforms.weibo.publish import publish_weibo


class FakeLocator:
    def __init__(self, page, kind):
        self.page, self.kind = page, kind

    @property
    def first(self):
        return self

    def locator(self, selector):
        if selector.startswith('xpath='):
            return FakeLocator(self.page, 'scope')
        if '.woo-pop-ctrl' in selector:
            return FakeLocator(self.page, 'chooser')
        return FakeLocator(self.page, 'visibility')

    def get_by_role(self, role, name, exact=False):
        return FakeLocator(self.page, 'send')

    async def wait_for(self, **kwargs):
        pass

    async def fill(self, text):
        self.page.text = text

    async def click(self, **kwargs):
        if self.kind == 'send':
            self.page.clicks += 1
            if self.page.confirm:
                await self.page.response(FakeResponse())
            else:
                self.page.closed = True

    async def get_attribute(self, name):
        return self.page.visibility

    async def is_enabled(self):
        return True

    async def count(self):
        return 0


class FakeResponse:
    url = 'https://weibo.com/ajax/statuses/update'

    async def json(self):
        return {'ok': 1, 'data': {'mblogid': 'abc', 'user': {'idstr': '123'}}}


class FakePage:
    def __init__(self, visibility='仅自己可见', confirm=True):
        self.visibility, self.confirm = visibility, confirm
        self.clicks, self.closed, self.text = 0, False, ''

    def on(self, event, callback):
        self.response = callback

    def remove_listener(self, event, callback):
        pass

    def locator(self, selector):
        return FakeLocator(self, 'editor')

    def get_by_role(self, role, name, exact=False):
        return FakeLocator(self, 'choice')

    def get_by_text(self, *args, **kwargs):
        return FakeLocator(self, 'challenge')

    async def goto(self, *args, **kwargs):
        pass

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True


class FakeManager:
    resident_sessions = False

    def __init__(self, page):
        self.page = page

    @asynccontextmanager
    async def temporary_headed_context(self, identity, keep_context=False):
        yield object()

    async def acquire_headed_page(self, ctx, identity, reuse_task_page=False):
        return self.page


class WeiboPublishTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_success_marks_boundary_and_reads_result(self):
        page = FakePage()
        marks = []
        result = await publish_weibo(FakeManager(page), object(), '{}', 'images', '', '测试文字', [],
                                     visibility='private', on_submit=lambda channel: marks.append(channel))
        self.assertEqual(result, (True, 'https://weibo.com/123/abc', ''))
        self.assertEqual((page.text, page.clicks, marks), ('测试文字', 1, ['browser']))

    async def test_visibility_mismatch_never_submits(self):
        page = FakePage(visibility='公开')
        marks = []
        result = await publish_weibo(FakeManager(page), object(), '{}', 'images', '', '测试', [],
                                     visibility='private', on_submit=lambda channel: marks.append(channel))
        self.assertFalse(result[0])
        self.assertIn('未提交', result[2])
        self.assertEqual((page.clicks, marks), (0, []))

    async def test_unknown_result_requires_manual_check(self):
        page = FakePage(confirm=False)
        result = await publish_weibo(FakeManager(page), object(), '{}', 'images', '', '测试', [],
                                     visibility='private')
        self.assertFalse(result[0])
        self.assertTrue(result[2].startswith('write_uncertain:'))
        self.assertEqual(page.clicks, 1)

    def test_pure_text_validation(self):
        self.assertEqual(_validate_publish_media_for_platform('weibo', 'images', [], desc='正文'), [])
        with self.assertRaises(HTTPException):
            _validate_publish_media_for_platform('weibo', 'images', [])


if __name__ == '__main__':
    unittest.main()
