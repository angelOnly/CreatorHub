"""在各平台官方创作后台完成交互式登录。"""
import asyncio
import json
from urllib.parse import urlsplit
from patchright.async_api import Error as BrowserError

from app.browser.login_common import _focus
from app.browser.login_platforms import _close_login_context
from app.browser.storage_state import capture_context_storage_state
from app.platforms.articles import ARTICLE_PLATFORMS


async def _dashboard_visible(page, platform):
    url = urlsplit(page.url)
    if url.hostname != ARTICLE_PLATFORMS[platform]['host']:
        return False
    path = url.path.lower()
    if any(word in path for word in ('login', 'auth', 'register')):
        return False
    if platform == 'toutiao' and not path.startswith('/profile_v4'):
        return False
    markers = {
        'toutiao': ['a[href*="graphic/publish"]', 'text=内容管理', 'text=创作中心'],
        'sohu': ['#menu-ic_publish', 'a[href*="contentManagement"]', 'text=内容管理', 'text=发布内容'],
        'qq_content': ['a[href*="/main/creation"]', 'text=内容管理', 'text=创作中心'],
    }[platform]
    for selector in markers:
        candidate = page.locator(selector).first
        if await candidate.count() and await candidate.is_visible():
            return True
    return False


async def interactive_article_login(mgr, identity, timeout_seconds=600, force_reauth=False, on_page=None):
    platform = identity.platform
    config = ARTICLE_PLATFORMS[platform]
    ctx = await mgr.open_headed(identity)
    if force_reauth:
        await ctx.clear_cookies()
    page = await ctx.new_page()
    await _focus(page)
    try:
        await page.goto(config['home'], wait_until='domcontentloaded', timeout=60000)
        if on_page:
            on_page(page)
        await _focus(page)
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            pages = [candidate for candidate in ctx.pages if not candidate.is_closed()]
            if not pages:
                break
            for candidate in pages:
                try:
                    ready = await _dashboard_visible(candidate, platform)
                except BrowserError:
                    # 登录跳转会销毁旧页面的执行环境，等新页面稳定后再判断。
                    continue
                if ready:
                    state = await capture_context_storage_state(
                        ctx, platform=platform, filter_cookies_by_platform=True)
                    if state['cookies']:
                        return True, json.dumps(state, ensure_ascii=False), config['name'] + '账号'
            await asyncio.sleep(1)
        return False, '', ''
    finally:
        await _close_login_context(mgr, identity, ctx)
