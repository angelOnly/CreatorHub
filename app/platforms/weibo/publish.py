"""通过微博网页发布纯文字，发布结果不明确时交由用户核对。"""
import asyncio
import inspect
from urllib.parse import urlsplit


async def _notify(callback, text):
    if callback:
        result = callback(text)
        if inspect.isawaitable(result):
            await result


async def publish_weibo(mgr, identity, state, media_type, title, desc, files, *,
                        topics='', visibility='public', headed=True,
                        save_as_draft=False, on_submit=None, on_stage=None, on_page=None):
    if mgr is None or identity is None or not state:
        return False, '', '请先完成微博扫码登录'
    if files:
        return False, '', '微博图片和视频发布尚未完成验证，请先使用纯文字'
    if save_as_draft:
        return False, '', '微博暂不支持保存到平台草稿箱，可使用本地草稿'
    tags = ' '.join('#' + t.strip().strip('#') + '#' for t in topics.replace('，', ',').split(',') if t.strip().strip('#'))
    caption = '\n'.join(part.strip() for part in (title, desc, tags) if part.strip())
    if not caption:
        return False, '', '请填写微博正文'
    if visibility not in ('public', 'private', 'friends'):
        return False, '', '微博可见范围无效'

    result = {'url': '', 'error': '', 'accepted': False, 'verification': False}
    submitted = False

    async def on_response(response):
        try:
            if urlsplit(response.url).path != '/ajax/statuses/update':
                return
            payload = await response.json()
            if not isinstance(payload, dict):
                return
            if payload.get('ok') == 1:
                item = payload.get('data') or {}
                if isinstance(item, dict):
                    mid = str(item.get('mblogid') or item.get('bid') or '')
                    user = item.get('user') or {}
                    uid = str(user.get('idstr') or user.get('id') or '') if isinstance(user, dict) else ''
                    if mid and uid:
                        result['url'] = f'https://weibo.com/{uid}/{mid}'
                result['accepted'] = True
            elif payload.get('ok') in (0, -1):
                message = str(payload.get('msg') or payload.get('message') or '微博未接受发布')[:200]
                if any(word in message.lower() for word in ('验证', '验证码', 'captcha', 'verify')):
                    result['verification'] = True
                else:
                    result['error'] = message
        except Exception:
            pass

    retain = bool(headed and getattr(mgr, 'resident_sessions', False))
    async with mgr.temporary_headed_context(identity, keep_context=retain) as ctx:
        page = await mgr.acquire_headed_page(ctx, identity, reuse_task_page=retain)
        if on_page:
            on_page(page)
        page.on('response', on_response)
        try:
            await _notify(on_stage, '正在打开微博发布页面')
            await page.goto('https://weibo.com/', wait_until='domcontentloaded', timeout=45000)
            editor = page.locator('textarea[placeholder*="新鲜事"]').first
            try:
                await editor.wait_for(state='visible', timeout=20000)
            except Exception:
                return False, '', '未找到微博发布框，请检查登录状态或页面是否需要验证'
            await editor.fill(caption)
            scope = editor.locator('xpath=../../..')
            label = {'public': '公开', 'private': '仅自己可见', 'friends': '好友圈'}[visibility]
            chooser = scope.locator('[class*="_limits_"] .woo-pop-ctrl').first
            await chooser.click()
            await page.get_by_role('button', name=label, exact=True).click()
            current = (await scope.locator('[class*="_limits_"] [title]').first.get_attribute('title') or '').strip()
            if current != label:
                return False, '', f'无法确认微博可见范围为{label}，未提交'
            button = scope.get_by_role('button', name='发送', exact=True)
            if not await button.is_enabled():
                return False, '', '微博发送按钮不可用，请检查内容'
            await _notify(on_stage, '正在提交微博')
            # 点击前记录边界；中断或丢失回执时不能盲目重复发布。
            if on_submit:
                res = on_submit('browser')
                if inspect.isawaitable(res):
                    await res
            submitted = True
            await button.click(timeout=10000)
            deadline = asyncio.get_running_loop().time() + 180
            warned = False
            while asyncio.get_running_loop().time() < deadline:
                if result['accepted']:
                    return True, result['url'], ''
                if result['error']:
                    return False, '', result['error']
                if page.is_closed():
                    break
                if not warned:
                    if result['verification']:
                        warned = True
                        await _notify(on_stage, '需要人工安全验证，请在微博窗口中完成验证')
                    for word in ('安全验证', '短信验证码', '身份验证', '滑块验证'):
                        if not warned and await page.get_by_text(word, exact=False).count():
                            warned = True
                            await _notify(on_stage, '需要人工安全验证，请在微博窗口中完成验证')
                            break
                await asyncio.sleep(1)
            return False, '', 'write_uncertain:微博发布结果待核对，请先到微博主页确认'
        except Exception as exc:
            if submitted:
                return False, '', 'write_uncertain:微博发布已提交或点击中断，请先到微博主页核对'
            return False, '', f'微博发布前操作失败：{type(exc).__name__}'
        finally:
            page.remove_listener('response', on_response)
            if not retain and not page.is_closed():
                await page.close()
