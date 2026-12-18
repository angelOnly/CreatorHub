"""文章平台只在创作者后台可见时确认登录。"""
import unittest
from unittest.mock import AsyncMock, patch

from patchright.async_api import Error as BrowserError
from app.platforms.articles.login import _dashboard_visible, interactive_article_login


class _Locator:
    def __init__(self, visible):
        self.visible = visible

    @property
    def first(self):
        return self

    async def count(self):
        return int(self.visible)

    async def is_visible(self):
        return self.visible


class _Page:
    def __init__(self, url, marker=True):
        self.url = url
        self.marker = marker

    def locator(self, selector):
        return _Locator(self.marker)

    async def goto(self, *args, **kwargs):
        pass

    def is_closed(self):
        return False


class ArticleLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_requires_expected_host_and_not_login(self):
        self.assertTrue(await _dashboard_visible(_Page('https://mp.toutiao.com/profile_v4/home'), 'toutiao'))
        self.assertFalse(await _dashboard_visible(_Page('https://mp.toutiao.com/auth/page/login'), 'toutiao'))
        self.assertFalse(await _dashboard_visible(_Page('https://other.example/profile_v4/home'), 'toutiao'))
        self.assertFalse(await _dashboard_visible(_Page('https://mp.toutiao.com/profile_v4/home', False), 'toutiao'))

    async def test_navigation_during_login_is_retried(self):
        page = _Page('https://mp.toutiao.com/profile_v4/home')
        context = type('Context', (), {'new_page': AsyncMock(return_value=page), 'pages': [page]})()
        manager = type('Manager', (), {'open_headed': AsyncMock(return_value=context)})()
        identity = type('Identity', (), {'platform': 'toutiao'})()
        with patch('app.platforms.articles.login._focus', new_callable=AsyncMock), \
             patch('app.platforms.articles.login._close_login_context', new_callable=AsyncMock), \
             patch('app.platforms.articles.login.asyncio.sleep', new_callable=AsyncMock), \
             patch('app.platforms.articles.login._dashboard_visible', new_callable=AsyncMock,
                   side_effect=[BrowserError('页面跳转'), True]), \
             patch('app.platforms.articles.login.capture_context_storage_state', new_callable=AsyncMock,
                   return_value={'cookies': [{'name': 'test'}], 'origins': []}):
            ok, _, _ = await interactive_article_login(manager, identity)
        self.assertTrue(ok)
