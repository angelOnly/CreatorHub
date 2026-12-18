"""公众号扫码登录只在确认后台账号后保存会话。"""
import json
import unittest
from unittest.mock import AsyncMock, patch

from app.platforms.wechat_mp.login import interactive_wechat_mp_login


class _Locator:
    def __init__(self, visible=False, text=''):
        self.visible, self.text = visible, text

    @property
    def first(self):
        return self

    async def count(self):
        return int(self.visible)

    async def is_visible(self):
        return self.visible

    async def inner_text(self):
        return self.text


class _Page:
    def __init__(self, url, nickname):
        self.url, self.nickname = url, nickname

    async def goto(self, *args, **kwargs):
        pass

    def get_by_text(self, *args, **kwargs):
        return _Locator()

    def locator(self, *args, **kwargs):
        return _Locator(bool(self.nickname), self.nickname)

    def is_closed(self):
        return False


class _Context:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page


class WechatLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_account_is_saved(self):
        context = _Context(_Page('https://mp.weixin.qq.com/cgi-bin/home', '测试公众号'))
        manager = type('Manager', (), {'open_headed': AsyncMock(return_value=context)})()
        with patch('app.platforms.wechat_mp.login._focus', new_callable=AsyncMock), \
             patch('app.platforms.wechat_mp.login._close_login_context', new_callable=AsyncMock), \
             patch('app.platforms.wechat_mp.login.capture_context_storage_state', new_callable=AsyncMock,
                   return_value={'cookies': [], 'origins': []}) as capture:
            ok, state, nickname = await interactive_wechat_mp_login(manager, object())
        self.assertTrue(ok)
        self.assertEqual(nickname, '测试公众号')
        self.assertEqual(json.loads(state), {'cookies': [], 'origins': []})
        self.assertEqual(capture.await_args.kwargs['platform'], 'wechat_mp')

    async def test_timeout_does_not_save_session(self):
        context = _Context(_Page('https://mp.weixin.qq.com/', ''))
        manager = type('Manager', (), {'open_headed': AsyncMock(return_value=context)})()
        with patch('app.platforms.wechat_mp.login._focus', new_callable=AsyncMock), \
             patch('app.platforms.wechat_mp.login._close_login_context', new_callable=AsyncMock), \
             patch('app.platforms.wechat_mp.login.capture_context_storage_state', new_callable=AsyncMock) as capture:
            result = await interactive_wechat_mp_login(manager, object(), timeout_seconds=0)
        self.assertEqual(result, (False, '', ''))
        capture.assert_not_awaited()
