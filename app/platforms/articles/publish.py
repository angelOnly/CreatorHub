"""文章平台网页发布执行器；提交后缺少明确回执时要求人工核对。"""
import asyncio
import base64
import inspect
import html
import mimetypes
from pathlib import Path

from app.platforms.articles import ARTICLE_PLATFORMS


_PAGES = {
    'toutiao': 'https://mp.toutiao.com/profile_v4/graphic/publish',
    'sohu': 'https://mp.sohu.com/mpfe/v4/contentManagement/news/addarticle',
    'qq_content': 'https://om.qq.com/main/creation/article',
}
_TITLE = {
    'toutiao': 'input[placeholder*="标题"], textarea[placeholder*="标题"]',
    'sohu': 'input[placeholder*="标题"], textarea[placeholder*="标题"]',
    'qq_content': '.omui-articletitle__title1 .omui-inputautogrowing__inner',
}
_EDITOR = {
    'toutiao': '.ProseMirror, .ql-editor, [class*="syl-editor"] [contenteditable="true"]',
    'sohu': '.ql-editor, .ProseMirror, [class*="editor"] [contenteditable="true"]',
    'qq_content': '.ProseMirror',
}
_EMPTY_EDITOR_HINTS = {'请输入正文', '请输入内容', '请输入文章内容', '请输入文章正文', '开始写文章吧', '请输入文字', '输入正文内容'}


class ArticlePublishError(Exception):
    """发布前能明确告知用户处理方式的错误。"""


async def _notify(callback, message):
    if callback:
        result = callback(message)
        if inspect.isawaitable(result):
            await result


async def _first_visible(page, selector):
    candidates = page.locator(selector)
    for index in range(await candidates.count()):
        item = candidates.nth(index)
        if await item.is_visible():
            return item
    return None


async def _editor(page, platform):
    for frame in page.frames:
        item = await _first_visible(frame, _EDITOR[platform])
        if item:
            return item
    return None


async def _paste_body(editor, text):
    # 文章按段落粘贴到富文本编辑器，让编辑器更新自身状态。
    blocks = [part for part in text.strip().split('\n\n') if part.strip()]
    markup = ''.join('<p>' + '<br>'.join(html.escape(line) for line in block.split('\n')) + '</p>' for block in blocks)
    await editor.click()
    await editor.evaluate('''(el, data) => {
      el.focus();
      const range = document.createRange(); range.selectNodeContents(el);
      const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
      const clip = new DataTransfer();
      clip.setData('text/html', data.html); clip.setData('text/plain', data.text);
      el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: clip, bubbles: true, cancelable: true}));
    }''', {'html': markup, 'text': text})


def _nonempty_lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


async def _prepare_submit_button(page, platform):
    if platform == 'toutiao':
        preview = page.get_by_role('button', name='预览并发布', exact=True)
        if await preview.count() != 1 or not await preview.is_visible() or not await preview.is_enabled():
            raise ArticlePublishError('未找到可用的文章预览按钮，请检查平台必填项')
        await preview.click(timeout=10000)
        confirm = page.get_by_role('button', name='确认发布', exact=True)
        await confirm.wait_for(state='visible', timeout=15000)
        return confirm
    return page.get_by_role('button', name='发布', exact=True)


async def _toutiao_published_count(page, title):
    # 比较提交前后的同名已发布文章数量，避免把历史文章当作本次回执。
    await page.goto('https://mp.toutiao.com/profile_v4/manage/content/all',
                    wait_until='domcontentloaded', timeout=60000)
    await page.get_by_text('草稿箱', exact=False).first.wait_for(state='visible', timeout=30000)
    await page.wait_for_load_state('networkidle', timeout=15000)
    cards = page.locator('.article-card')
    if not await cards.count():
        empty = page.get_by_text('暂无', exact=False).first
        if not await empty.count() or not await empty.is_visible():
            raise ArticlePublishError('头条内容管理列表尚未加载')
    count = 0
    for index in range(await cards.count()):
        card = cards.nth(index)
        name = card.locator('a.title').first
        if await name.count() and (await name.inner_text()).strip() == title:
            if await card.get_by_text('已发布', exact=True).count():
                count += 1
    return count


async def _upload_toutiao_drawer(page, path):
    drawer = page.locator('.mp-ic-img-drawer').first
    await drawer.wait_for(state='visible', timeout=10000)
    upload = drawer.locator('.btn-upload-handle input[type=file]')
    await upload.first.wait_for(state='attached', timeout=30000)
    if await upload.count() != 1:
        raise ArticlePublishError('无法识别头条图片上传入口')
    await upload.set_input_files(path)
    await drawer.get_by_text('已上传 1 张图片', exact=False).wait_for(state='visible', timeout=30000)
    confirm = drawer.get_by_role('button', name='确定', exact=True)
    if not await confirm.is_visible() or not await confirm.is_enabled():
        raise ArticlePublishError('图片上传面板尚未准备好，请检查图片')
    # 抽屉内部滚动会让按钮被页头覆盖；调用其原生点击并等待抽屉关闭。
    await confirm.evaluate('(el) => el.click()')
    await drawer.wait_for(state='hidden', timeout=10000)
    await asyncio.sleep(1)


async def _set_toutiao_cover(page, path):
    if not path:
        label = page.locator('.article-cover label').filter(has_text='无封面').first
        await label.click()
        if not await label.locator('input[type=radio]').is_checked():
            raise ArticlePublishError('无法确认头条无封面选项')
        return
    await page.get_by_text('单图', exact=True).click()
    await page.locator('.article-cover-add').first.click()
    await _upload_toutiao_drawer(page, path)
    await page.locator('.article-cover-images img').first.wait_for(state='visible', timeout=30000)


async def _paste_image(editor, image_path, platform):
    if platform == 'toutiao':
        # 头条同时保留隐藏模板和可见图片，只统计编辑器展示的图片。
        before = await editor.locator('mask .pgc-image img').count()
        await editor.click()
        await editor.evaluate('''el => {
          const selection = window.getSelection(); const range = document.createRange();
          range.selectNodeContents(el); range.collapse(false);
          selection.removeAllRanges(); selection.addRange(range);
        }''')
        # 定位已核实的正文图片图标，避免把图片传到封面入口。
        button = editor.page.locator('button.syl-toolbar-button:has(svg circle[cx="4.25"])')
        if await button.count() != 1 or not await button.is_visible():
            raise ArticlePublishError('未找到头条正文图片入口')
        await button.click()
        await _upload_toutiao_drawer(editor.page, image_path)
        deadline = asyncio.get_running_loop().time() + 30
        while asyncio.get_running_loop().time() < deadline:
            images = editor.locator('mask .pgc-image img')
            if await images.count() == before + 1:
                src = await images.last.get_attribute('src') or ''
                if src.startswith(('https://', 'http://')):
                    return
            await asyncio.sleep(1)
        raise ArticlePublishError('正文图片上传未确认，请检查平台编辑器')
    path = Path(image_path)
    mime = mimetypes.guess_type(path.name)[0] or 'image/png'
    encoded = base64.b64encode(path.read_bytes()).decode('ascii')
    before = await editor.locator('img').count()
    await editor.click()
    # 由编辑器接收粘贴事件，保留其自身的图片上传和文档状态管理。
    await editor.evaluate('''(el, data) => {
      const selection = window.getSelection();
      const range = document.createRange(); range.selectNodeContents(el); range.collapse(false);
      selection.removeAllRanges(); selection.addRange(range);
      const bytes = Uint8Array.from(atob(data.bytes), c => c.charCodeAt(0));
      const file = new File([bytes], data.name, {type: data.mime});
      const clip = new DataTransfer(); clip.items.add(file);
      el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: clip, bubbles: true, cancelable: true}));
    }''', {'bytes': encoded, 'name': path.name, 'mime': mime})
    deadline = asyncio.get_running_loop().time() + 30
    while asyncio.get_running_loop().time() < deadline:
        images = editor.locator('img')
        if await images.count() == before + 1:
            src = await images.last.get_attribute('src') or ''
            if src.startswith('https://'):
                return
        await asyncio.sleep(1)
    raise ArticlePublishError('正文图片上传未确认，请检查平台编辑器')


async def publish_article(mgr, identity, state, media_type, title, desc, files, *,
                          cover_path='', topics='', save_as_draft=False, headed=True,
                          on_submit=None, on_stage=None, on_page=None):
    platform = identity.platform if identity else ''
    if platform not in ARTICLE_PLATFORMS or not state:
        return False, '', '请先完成文章平台登录'
    if media_type != 'article' or not title.strip() or not desc.strip():
        return False, '', '文章标题和正文均不能为空'
    if save_as_draft:
        return False, '', '平台草稿箱尚未验证，请使用本地草稿'
    if topics:
        return False, '', '文章话题尚未验证，请先移除话题'
    if cover_path and platform != 'toutiao':
        return False, '', '自定义封面尚未验证，请先移除封面'

    submitted = False
    check_page = None
    published_before = None
    retain = bool(headed and getattr(mgr, 'resident_sessions', False))
    async with mgr.temporary_headed_context(identity, keep_context=retain) as ctx:
        page = await mgr.acquire_headed_page(ctx, identity, reuse_task_page=retain)
        if on_page:
            on_page(page)
        try:
            await _notify(on_stage, '正在打开文章编辑页面')
            await page.goto(_PAGES[platform], wait_until='domcontentloaded', timeout=60000)
            await page.locator(_TITLE[platform]).first.wait_for(state='visible', timeout=30000)
            title_field = await _first_visible(page, _TITLE[platform])
            body_field = await _editor(page, platform)
            if not title_field or not body_field:
                return False, '', '未找到文章编辑器，请检查登录状态和页面'
            if platform == 'toutiao':
                drawer_mask = page.locator('.ai-assistant-drawer .byte-drawer-mask').first
                if await drawer_mask.count() and await drawer_mask.is_visible():
                    close_button = page.locator('.ai-assistant-drawer svg.close-btn').first
                    if not await close_button.count() or not await close_button.is_visible():
                        return False, '', '头条 AI 助手遮挡编辑器，请在平台窗口关闭后重试'
                    await close_button.click(timeout=5000)
                    try:
                        await drawer_mask.wait_for(state='hidden', timeout=3000)
                    except Exception:
                        return False, '', '头条 AI 助手遮挡编辑器，请在平台窗口关闭后重试'
            editable_title = await title_field.evaluate('(el) => el.isContentEditable')
            previous_title = (await title_field.inner_text() if editable_title else await title_field.input_value()).strip()
            previous_body = (await body_field.inner_text()).strip()
            # 部分平台把默认提示写成编辑器文本；只有标题为空时才视为占位内容。
            if previous_title or (previous_body and previous_body not in _EMPTY_EDITOR_HINTS):
                return False, '', '编辑器中已有未提交内容，请先在平台处理后重试'
            await _notify(on_stage, '正在填写文章标题和正文')
            await title_field.fill(title.strip())
            await _paste_body(body_field, desc.strip())
            if title.strip() != (await title_field.inner_text() if editable_title else await title_field.input_value()).strip():
                return False, '', '文章标题未正确写入，未提交'
            if _nonempty_lines(desc) != _nonempty_lines(await body_field.inner_text()):
                return False, '', '文章正文未正确写入，未提交'
            if platform == 'toutiao':
                await _notify(on_stage, '正在设置文章封面')
                await _set_toutiao_cover(page, cover_path)
            for file in files:
                await _notify(on_stage, '正在上传正文图片')
                await _paste_image(body_field, file, platform)
            await _notify(on_stage, '正在检查文章预览')
            button = await _prepare_submit_button(page, platform)
            if await button.count() != 1 or not await button.is_visible() or not await button.is_enabled():
                return False, '', '未找到可用的发布按钮，请检查平台要求'
            if platform == 'toutiao':
                try:
                    check_page = await ctx.new_page()
                    published_before = await _toutiao_published_count(check_page, title.strip())
                except Exception:
                    # 基线不可用时保留原有回执检查，不能把旧文章误判为本次发布。
                    published_before = None
            await _notify(on_stage, '正在提交文章；如需验证请在平台窗口处理')
            if on_submit:
                result = on_submit('browser')
                if inspect.isawaitable(result):
                    await result
            submitted = True
            await button.click(timeout=10000)
            deadline = asyncio.get_running_loop().time() + 180
            next_check = asyncio.get_running_loop().time() + 10
            while asyncio.get_running_loop().time() < deadline and not page.is_closed():
                notice = page.get_by_text('发布成功', exact=False).first
                if await notice.count() and await notice.is_visible():
                    return True, '', ''
                if published_before is not None and asyncio.get_running_loop().time() >= next_check:
                    try:
                        if await _toutiao_published_count(check_page, title.strip()) > published_before:
                            return True, '', ''
                    except Exception:
                        pass
                    next_check = asyncio.get_running_loop().time() + 20
                await asyncio.sleep(1)
            return False, '', 'write_uncertain:文章已提交，结果请先到平台内容管理中核对'
        except ArticlePublishError as exc:
            if submitted:
                return False, '', 'write_uncertain:文章提交结果不明，请先到平台内容管理中核对'
            return False, '', str(exc)
        except Exception as exc:
            if submitted:
                return False, '', 'write_uncertain:文章提交结果不明，请先到平台内容管理中核对'
            return False, '', f'文章发布前操作失败：{type(exc).__name__}'
        finally:
            if check_page and not check_page.is_closed():
                await check_page.close()
            if not retain and not page.is_closed():
                await page.close()
