"""通过微信公众平台官方页面登录公众号。"""
import asyncio
import json
from urllib.parse import urlsplit

from app.browser.login_common import _focus
from app.browser.login_platforms import _close_login_context
from app.browser.storage_state import capture_context_storage_state


async def interactive_wechat_mp_login(mgr, identity, timeout_seconds=600, force_reauth=False, on_page=None):
    ctx = await mgr.open_headed(identity)
    if force_reauth:
        await ctx.clear_cookies()
    page = await ctx.new_page()
    await _focus(page)
    try:
        await page.goto('https://mp.weixin.qq.com/', wait_until='domcontentloaded', timeout=45000)
        if on_page:
            on_page(page)
        await _focus(page)
        scan = page.get_by_text('扫码登录', exact=True).first
        if await scan.count() and await scan.is_visible():
            await scan.click()
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline and not page.is_closed():
            # 只有进入微信后台并看到账号名称，才保存登录态。
            name = page.locator('.weui-desktop__name, .weui-desktop_name').first
            host = urlsplit(page.url).hostname
            if host == 'mp.weixin.qq.com' and await name.count() and await name.is_visible():
                nickname = (await name.inner_text()).strip()
                if nickname:
                    state = await capture_context_storage_state(ctx, platform='wechat_mp', filter_cookies_by_platform=True)
                    return True, json.dumps(state, ensure_ascii=False), nickname
            await asyncio.sleep(1)
        return False, '', ''
    finally:
        await _close_login_context(mgr, identity, ctx)
