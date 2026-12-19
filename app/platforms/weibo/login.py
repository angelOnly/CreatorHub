"""在账号独立浏览器中让用户完成微博网页登录。"""
import asyncio
import json

from app.browser.login_common import _focus, _open_first_environment_check
from app.browser.login_platforms import _close_login_context
from app.browser.storage_state import capture_context_storage_state


async def interactive_weibo_login(mgr, identity, timeout_seconds=300, force_reauth=False, on_page=None):
    ctx = await mgr.open_headed(identity)
    if force_reauth:
        await ctx.clear_cookies()
    await _open_first_environment_check(mgr, identity, ctx)
    page = await ctx.new_page()
    await _focus(page)
    try:
        await page.goto('https://weibo.com/', wait_until='domcontentloaded', timeout=45000)
        if on_page:
            on_page(page)
        await _focus(page)
        # 页面可能先进入游客首页，由用户点击登录/注册并扫码。
        button = page.get_by_role('button', name='登录/注册')
        if await button.count() and await button.first.is_visible():
            await button.first.click()
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline and not page.is_closed():
            # 只认顶部导航的本人主页和已登录会话，避免把信息流作者当成自己。
            profile = page.locator('.woo-tab-nav a[href^="/u/"]').first
            cookies = await ctx.cookies('https://weibo.com/')
            if any(c.get('name') == 'SUB' and c.get('value') for c in cookies) and await profile.count():
                href = await profile.get_attribute('href') or ''
                nickname = await profile.get_attribute('title') or '微博账号'
                uid = href.rsplit('/', 1)[-1]
                if uid.isdigit():
                    identity.observed_login_profile = {'uid': uid, 'nickname': nickname}
                    state = await capture_context_storage_state(ctx, platform='weibo', filter_cookies_by_platform=True)
                    return True, json.dumps(state, ensure_ascii=False), nickname
            await asyncio.sleep(1)
        return False, '', ''
    finally:
        await _close_login_context(mgr, identity, ctx)
