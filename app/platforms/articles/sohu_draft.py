"""通过搜狐号官方编辑页保存文章草稿。"""
import asyncio
import html
import inspect
import io
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageChops, ImageOps, ImageStat

from app.platforms.articles.publish import _paste_body


_LIST = 'https://mp.sohu.com/mpfe/v4/contentManagement/first/page'
_EDITOR = 'https://mp.sohu.com/mpfe/v4/contentManagement/news/addarticle'
_DRAFT_PATH = '/mpbp/bp/news/v4/news/draft/v2'
_TITLE = 'input[placeholder*="标题"]'
_BODY = '.ql-editor[contenteditable="true"]'
_ATTRIBUTES = frozenset(('观点评论', '故事传记', '消息资讯', '八卦爆料', '经验教程',
                         '知识科普', '测评盘点', '见闻记录', '运势', '搞笑段子', '美图', '美文'))
_STATEMENTS = frozenset(('无需声明', '含有虚构演绎内容', '含有AI生成内容',
                         '含有营销信息', '内容为转载', '内容为个人观点'))


def _topics(raw):
    return [item.strip().lstrip('#').strip() for item in re.split(r'[,，]', raw or '') if item.strip()]


def sohu_block_parts(options):
    """从有序正文块提取文字和图片路径，作为任务内容的唯一来源。"""
    blocks = (options or {}).get('body_blocks') or []
    if not isinstance(blocks, list):
        raise ValueError('搜狐正文块格式无效')
    texts, files = [], []
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError('搜狐正文块格式无效')
        kind, text, path = block.get('kind'), block.get('text') or '', block.get('path') or ''
        if kind == 'text' and isinstance(text, str) and not path:
            texts.append(text)
        elif kind == 'image' and isinstance(path, str) and path and not text:
            files.append(path)
        else:
            raise ValueError('搜狐正文块须为文字或已选择图片')
    return '\n\n'.join(text for text in texts if text.strip()), files


def validate_sohu_draft(title, body, files=(), *, cover_path='', topics='', sohu_options=None):
    """按搜狐已核对的表单范围校验，不能丢失用户指定内容。"""
    if not 5 <= len(title.strip()) <= 72:
        raise ValueError('搜狐文章标题须为 5 至 72 字')
    opts = sohu_options or {}
    block_text, block_files = sohu_block_parts(opts)
    if not block_text.strip():
        raise ValueError('搜狐文章正文不能为空')
    if body != block_text or list(files) != block_files:
        raise ValueError('搜狐正文与图片须按正文块提供')
    for raw in files:
        path = Path(raw)
        if not path.is_file() or path.suffix.lower() not in {'.jpg', '.jpeg', '.png', '.gif'}:
            raise ValueError('搜狐正文图片仅支持 JPG、PNG 或 GIF')
        if not 0 < path.stat().st_size <= 10 * 1024 * 1024:
            raise ValueError('搜狐正文图片大小须不超过 10 MB')
    if cover_path:
        path = Path(cover_path)
        if not path.is_file() or path.suffix.lower() not in {'.jpg', '.jpeg', '.png'}:
            raise ValueError('搜狐封面仅支持 JPG 或 PNG')
        if not 0 < path.stat().st_size <= 10 * 1024 * 1024:
            raise ValueError('搜狐封面大小须不超过 10 MB')
    names = _topics(topics)
    if len(names) != len(set(names)) or any(not name for name in names):
        raise ValueError('搜狐话题名称不能为空或重复')
    if len(str(opts.get('digest') or '')) > 120:
        raise ValueError('搜狐摘要不能超过 120 字')
    if opts.get('attribute') and opts['attribute'] not in _ATTRIBUTES:
        raise ValueError('搜狐文章属性无效')
    if opts.get('statement') and opts['statement'] not in _STATEMENTS:
        raise ValueError('搜狐创作声明无效')
    if opts.get('login_only') is True and len(''.join(body.split())) < 100:
        raise ValueError('搜狐仅登录可见需要正文至少 100 字')
    reference = str(opts.get('reference_url') or '').strip()
    if reference:
        parsed = urlsplit(reference)
        if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
            raise ValueError('搜狐引用来源须为完整的 HTTP 或 HTTPS 链接')


async def _notify(callback, message):
    if callback:
        result = callback(message)
        if inspect.isawaitable(result):
            await result


def _draft_id(href):
    query = parse_qs(urlsplit(href or '').query)
    value = query.get('id', [''])[0]
    return value if value.isdigit() else ''


def _draft_request_data(request):
    parsed = urlsplit(request.url)
    if parsed.hostname != 'mp.sohu.com' or parsed.path != _DRAFT_PATH or request.method != 'POST':
        return None
    try:
        data = request.post_data_json
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _is_auto_response(response):
    data = _draft_request_data(response.request)
    return data is not None and data.get('auto') is True


async def _saved_auto_id(response):
    receipt = await response.json()
    draft_id = str(receipt.get('data') or '') if isinstance(receipt, dict) else ''
    if not response.ok or not isinstance(receipt, dict) or receipt.get('success') is not True or not draft_id.isdigit():
        raise ValueError('搜狐自动保存未返回草稿编号')
    return draft_id


async def _guard_draft_request(route, draft_id):
    data = _draft_request_data(route.request)
    if data is None or str(data.get('id') or '') != draft_id:
        # 自动保存一旦取得编号，后续请求不能再以新稿方式创建第二份。
        await route.abort()
    else:
        await route.continue_()


async def _wait_auto_settle(pending_auto):
    # 搜狐正文变更后约 5 秒触发自动保存，避免与最后一次手动保存并发。
    await asyncio.sleep(6)
    deadline = asyncio.get_running_loop().time() + 30
    while pending_auto and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.25)
    if pending_auto:
        raise ValueError('搜狐自动保存尚未结束')


async def _draft_cards(page, title):
    """读取当前页的同名草稿编号，不把其他状态的文章当作回执。"""
    cards = page.locator('li.content-item')
    result = {}
    for index in range(await cards.count()):
        card = cards.nth(index)
        name = card.locator('h3.title a')
        status = card.locator('.status-text-1')
        if (await name.count() != 1 or (await name.inner_text()).strip() != title
                or await status.count() != 1 or (await status.inner_text()).strip() != '草稿'):
            continue
        draft_id = _draft_id(await name.get_attribute('href'))
        if draft_id:
            result[draft_id] = card
    return result


async def _open_list(page):
    await page.goto(_LIST, wait_until='domcontentloaded', timeout=60000)
    await page.get_by_text('我的内容', exact=True).first.wait_for(
        state='visible', timeout=30000)
    try:
        await page.locator('li.content-item').first.wait_for(state='visible', timeout=15000)
    except Exception:
        empty = page.get_by_text('暂无', exact=False).first
        if not await empty.count() or not await empty.is_visible():
            raise ValueError('搜狐内容列表未加载，无法核对草稿')


def _image_key(url):
    return urlsplit(url or '').path.rstrip('/').rsplit('/', 1)[-1]


async def _body_text(editor):
    # 搜狐在图片节点内插入“图片描述/编辑”控件，不能把这些提示当正文。
    return await editor.evaluate('''el => {
      const copy = el.cloneNode(true);
      copy.querySelectorAll('.ql-image-container').forEach(node => node.remove());
      return copy.textContent || '';
    }''')


def _same_text(left, right):
    return ''.join(left.split()) == ''.join(right.split())


async def _image_keys(editor):
    urls = await editor.locator('img').evaluate_all('nodes => nodes.map(node => node.src)')
    return [_image_key(url) for url in urls]


async def _mixed_segments(editor):
    """以图片为分界读取文字段，忽略编辑器插入的图片操作控件。"""
    return await editor.evaluate('''el => {
      const parts = [''];
      for (const node of el.children) {
        if (node.matches('.ql-image-container')) {
          parts.push('');
        } else {
          parts[parts.length - 1] += node.textContent || '';
        }
      }
      return parts;
    }''')


def _expected_segments(blocks):
    parts = ['']
    for block in blocks:
        if block['kind'] == 'image':
            parts.append('')
        else:
            parts[-1] += block.get('text') or ''
    return parts


async def _paste_mixed_body(editor, blocks, image_urls):
    markup, texts, index = [], [], 0
    for block in blocks:
        if block['kind'] == 'text':
            value = block.get('text') or ''
            texts.append(value)
            for paragraph in value.split('\n\n'):
                if paragraph.strip():
                    markup.append('<p>' + '<br>'.join(html.escape(line) for line in paragraph.split('\n')) + '</p>')
        else:
            markup.append('<p><img src="' + html.escape(image_urls[index], quote=True) + '"></p>')
            index += 1
    await editor.click()
    await editor.evaluate('''(el, data) => {
      el.focus();
      const range = document.createRange(); range.selectNodeContents(el);
      const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
      const clip = new DataTransfer(); clip.setData('text/html', data.html); clip.setData('text/plain', data.text);
      el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: clip, bubbles: true, cancelable: true}));
    }''', {'html': ''.join(markup), 'text': '\n\n'.join(texts)})


async def _cover_url(page):
    element = page.locator('.cover-button .pic-cover')
    if not await element.count() or not await element.is_visible():
        return ''
    background = await element.evaluate('el => getComputedStyle(el).backgroundImage')
    match = re.fullmatch(r'url\(["\']?(.*?)["\']?\)', background or '')
    return match.group(1) if match else ''


async def _image_matches(page, url, path):
    if not url:
        return False
    response = await page.context.request.get(url, timeout=30000)
    if not response.ok:
        return False
    # 搜狐会为同一图片生成新地址；比较统一尺寸后的图像，而不是比较 URL。
    with Image.open(io.BytesIO(await response.body())) as remote, Image.open(path) as local:
        expected = ImageOps.fit(local.convert('RGB'), (128, 128), method=Image.Resampling.LANCZOS)
        actual = ImageOps.fit(remote.convert('RGB'), (128, 128), method=Image.Resampling.LANCZOS)
        difference = ImageStat.Stat(ImageChops.difference(expected, actual))
        return (sum(difference.mean) / len(difference.mean) <= 3
                and sum(difference.rms) / len(difference.rms) <= 5)


async def _cover_matches(page, path):
    return await _image_matches(page, await _cover_url(page), path)


async def _insert_images(page, editor, files):
    if not files:
        return []
    await editor.click()
    await editor.evaluate('''el => {
      const range = document.createRange(); range.selectNodeContents(el); range.collapse(false);
      const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
    }''')
    # 等 Quill 接收 selectionchange，确保图片追加在正文末尾。
    await asyncio.sleep(0.3)
    await page.locator('button.ql-image').click(timeout=10000)
    popup = page.locator('.win-mask:visible .local-upload')
    thumbnails = popup.locator('.img-wrapper img.upload-item')
    uploaded = []
    for index, path in enumerate(files):
        await popup.locator('input#new-file').set_input_files(path)
        await popup.get_by_text(
            re.compile(rf'已成功上传\s*{index + 1}\s*张图片')).wait_for(
                state='visible', timeout=90000)
        await thumbnails.nth(index).wait_for(state='visible', timeout=90000)
        urls = await thumbnails.evaluate_all('nodes => nodes.map(node => node.src)')
        keys = [_image_key(url) for url in urls]
        if len(keys) != index + 1 or keys[:index] != uploaded or not keys[-1]:
            raise ValueError('搜狐正文图片上传顺序或数量未确认')
        uploaded = keys
    await popup.locator('.bottom-buttons .positive-button').click(timeout=10000)
    await editor.locator('img').nth(len(files) - 1).wait_for(state='visible', timeout=30000)
    keys = await _image_keys(editor)
    if keys != uploaded:
        raise ValueError('搜狐正文图片插入顺序或数量未确认')
    return keys


async def _set_cover(page, path):
    if not path:
        return ''
    area = page.locator('.cover-button')
    # 已有自动封面时先移除当前文章的封面，再选择新图片；不会删除素材库文件。
    await area.evaluate('(el) => el.scrollIntoView({block:"center", behavior:"instant"})')
    preview = area.locator('.pic-cover')
    if await preview.is_visible():
        await area.hover(timeout=10000)
        await preview.locator('i.mp-icon-close').click(timeout=10000)
        await preview.wait_for(state='hidden', timeout=10000)
    await area.locator('.upload-file').click(timeout=10000)
    dialog = page.locator('.select-dialog:visible')
    await dialog.get_by_text('本地上传', exact=True).click(timeout=10000)
    await dialog.locator('input#new-file').set_input_files(path)
    await dialog.get_by_text('已选择1张', exact=False).wait_for(state='visible', timeout=90000)
    await dialog.locator('.bottom-buttons .positive-button').click(timeout=10000)
    await area.locator('.pic-cover').wait_for(state='visible', timeout=30000)
    if not await _cover_matches(page, path):
        raise ValueError('搜狐封面与所选图片不一致')


async def _set_topics(page, names):
    for name in names:
        await page.locator('.select-topic .el-select').click(timeout=10000)
        await page.locator('.select-topic input.el-select__input').fill(name)
        options = page.locator('.el-select-dropdown:visible li.el-select-dropdown__item')
        exact = options.filter(has=page.get_by_text(name, exact=True))
        await exact.first.wait_for(state='visible', timeout=30000)
        if await exact.count() != 1:
            raise ValueError(f'搜狐话题无法唯一匹配：{name}')
        await exact.click(timeout=10000)


async def _set_options(page, options):
    if options.get('digest'):
        await page.locator('textarea.abstract-main-textarea').fill(options['digest'])
    if options.get('attribute'):
        await page.locator('.article-attr .select-main').click(timeout=10000)
        item = page.locator('.article-attr .select-list li').filter(
            has=page.get_by_text(options['attribute'], exact=True))
        if await item.count() != 1:
            raise ValueError('搜狐文章属性无法唯一匹配')
        await item.click(timeout=10000)
    if options.get('statement'):
        item = page.locator('.statement-panel .info-radio label').filter(
            has=page.get_by_text(options['statement'], exact=True))
        if await item.count() != 1:
            raise ValueError('搜狐创作声明无法唯一匹配')
        await item.click(timeout=10000)
    if options.get('login_only') is not None:
        checkbox = page.locator('.check-visible-box .mp-check')
        classes = (await checkbox.get_attribute('class') or '').split()
        if ('checked' in classes) != options['login_only']:
            if 'disabled' in classes:
                raise ValueError('搜狐登录可见选项不可用，请检查正文长度')
            await checkbox.click(timeout=10000)
    if options.get('reference_url'):
        label = page.locator('.statement-panel label').filter(
            has=page.get_by_text('引用声明', exact=True))
        if await label.count() != 1:
            raise ValueError('搜狐引用声明入口无法唯一匹配')
        await label.click(timeout=10000)
        await page.locator('#info-source-signature input[placeholder="请输入链接地址"]').fill(
            options['reference_url'])


async def _matches(page, title, desc, files, cover_path, names, options, *, on_mismatch=None):
    def mismatch(message):
        if on_mismatch:
            on_mismatch(message)
        return False

    heading, editor = page.locator(_TITLE), page.locator(_BODY)
    if await heading.count() != 1 or await editor.count() != 1:
        return mismatch('编辑器')
    if (await heading.input_value()).strip() != title:
        return mismatch('标题')
    if not _same_text(await _body_text(editor), desc):
        return mismatch('正文文字')
    image_urls = await editor.locator('img').evaluate_all('nodes => nodes.map(node => node.src)')
    if len(image_urls) != len(files):
        return mismatch('正文图片数量')
    actual_segments = await _mixed_segments(editor)
    expected_segments = _expected_segments(options.get('body_blocks') or [])
    if (len(actual_segments) != len(expected_segments)
            or any(not _same_text(actual, expected)
                   for actual, expected in zip(actual_segments, expected_segments))):
        return mismatch('图文顺序')
    tags = [(value or '').strip() for value in await page.locator(
        '.select-topic .el-select__tags-text').all_inner_texts()]
    # 搜狐重新打开草稿时可能调整话题顺序，只核对集合和数量。
    if len(tags) != len(names) or set(tags) != set(names):
        return mismatch('话题')
    if options.get('digest') and (await page.locator(
            'textarea.abstract-main-textarea').input_value()) != options['digest']:
        return mismatch('摘要')
    if options.get('attribute') and (await page.locator(
            '.article-attr .select-main').inner_text()).strip() != options['attribute']:
        return mismatch('文章属性')
    if options.get('statement'):
        selected = page.locator('.statement-panel .info-radio label').filter(
            has=page.get_by_text(options['statement'], exact=True)).locator('input')
        if await selected.count() != 1 or not await selected.is_checked():
            return mismatch('创作声明')
    if options.get('login_only') is not None:
        classes = (await page.locator('.check-visible-box .mp-check').get_attribute('class') or '').split()
        if ('checked' in classes) != options['login_only']:
            return mismatch('登录可见选项')
    if options.get('reference_url'):
        label = page.locator('.statement-panel label').filter(
            has=page.get_by_text('引用声明', exact=True)).locator('input')
        source = page.locator('#info-source-signature input[placeholder="请输入链接地址"]')
        if (await label.count() != 1 or not await label.is_checked()
                or await source.count() != 1 or await source.input_value() != options['reference_url']):
            return mismatch('引用声明')
    for image_url, path in zip(image_urls, files):
        if not await _image_matches(page, image_url, path):
            return mismatch('正文图片内容')
    if cover_path and not await _cover_matches(page, cover_path):
        return mismatch('封面')
    return True


async def save_sohu_draft(mgr, identity, state, media_type, title, desc, files, *,
                          cover_path='', topics='', sohu_options=None, save_as_draft=False, headed=True,
                          on_submit=None, on_stage=None, on_page=None):
    if mgr is None or identity is None or identity.platform != 'sohu' or not state:
        return False, '', '请先完成搜狐号登录'
    if media_type != 'article' or not save_as_draft:
        return False, '', '搜狐号当前只支持保存文章到平台草稿箱'
    options = dict(sohu_options or {})
    names = _topics(topics)
    try:
        validate_sohu_draft(title, desc, files, cover_path=cover_path, topics=topics,
                            sohu_options=options)
    except ValueError as exc:
        return False, '', str(exc)

    submitted = False
    step = '检查内容列表'
    guard = None
    guard_pattern = f'**{_DRAFT_PATH}**'
    pending_auto = set()
    track = None
    finish = None
    retain = bool(headed and getattr(mgr, 'resident_sessions', False))
    async with mgr.temporary_headed_context(identity, keep_context=retain) as ctx:
        page = await mgr.acquire_headed_page(ctx, identity, reuse_task_page=retain)
        if on_page:
            on_page(page)
        try:
            await _notify(on_stage, '正在检查搜狐内容列表')
            await _open_list(page)
            before = set(await _draft_cards(page, title.strip()))

            step = '打开文章编辑器'
            await _notify(on_stage, '正在打开搜狐文章编辑器')
            await page.goto(_EDITOR, wait_until='domcontentloaded', timeout=60000)
            heading = page.locator(_TITLE)
            body = page.locator(_BODY)
            await heading.first.wait_for(state='visible', timeout=30000)
            if await heading.count() != 1 or await body.count() != 1:
                return False, '', '未找到唯一的搜狐标题和正文编辑框'
            if (await heading.input_value()).strip() or (await body.inner_text()).strip():
                return False, '', '搜狐编辑器已有内容，请先在平台处理'

            step = '填写标题和正文'
            await _notify(on_stage, '正在填写搜狐文章标题和正文')
            # 搜狐编辑器会自动保存，填写前就要记录提交边界，失败后不能自动重试。
            await _notify(on_submit, 'browser')
            submitted = True
            async with page.expect_response(_is_auto_response, timeout=45000) as pending:
                await heading.fill(title.strip())
                await _paste_body(body, desc.strip())
            draft_id = await _saved_auto_id(await pending.value)
            if draft_id in before:
                raise ValueError('搜狐自动保存复用了已有草稿')
            await page.locator('li.pre').filter(has_text='已保存').wait_for(
                state='visible', timeout=30000)

            # 阻止后续保存丢失编号；同时等待进行中的自动保存结束再手动保存。
            async def guard(route):
                await _guard_draft_request(route, draft_id)

            def track(request):
                data = _draft_request_data(request)
                if data is not None and data.get('auto') is True:
                    pending_auto.add(request)

            def finish(request):
                pending_auto.discard(request)

            await page.route(guard_pattern, guard)
            page.on('request', track)
            page.on('requestfinished', finish)
            page.on('requestfailed', finish)
            if ((await heading.input_value()).strip() != title.strip()
                    or not _same_text(await _body_text(body), desc)):
                return False, '', 'write_uncertain:搜狐标题或正文未正确填入，请先到草稿箱核对'
            step = '上传正文图片'
            if files:
                await _notify(on_stage, '正在上传搜狐正文图片')
                async with page.expect_response(_is_auto_response, timeout=180000) as pending:
                    await _insert_images(page, body, files)
                if await _saved_auto_id(await pending.value) != draft_id:
                    raise ValueError('搜狐正文图片自动保存的草稿编号不一致')
                image_urls = await body.locator('img').evaluate_all('nodes => nodes.map(node => node.src)')
                step = '按正文块调整图文顺序'
                await _notify(on_stage, '正在按正文块调整图文顺序')
                async with page.expect_response(_is_auto_response, timeout=45000) as pending:
                    await _paste_mixed_body(body, options['body_blocks'], image_urls)
                if await _saved_auto_id(await pending.value) != draft_id:
                    raise ValueError('搜狐图文混排自动保存的草稿编号不一致')
            step = '设置封面'
            if cover_path:
                await _notify(on_stage, '正在设置搜狐封面')
            await _set_cover(page, cover_path)
            step = '填写话题与文章选项'
            await _notify(on_stage, '正在填写搜狐话题和文章选项')
            await _set_topics(page, names)
            await _set_options(page, options)
            await _wait_auto_settle(pending_auto)
            mismatch = []
            if not await _matches(page, title.strip(), desc, files, cover_path, names, options,
                                  on_mismatch=mismatch.append):
                detail = mismatch[-1] if mismatch else '内容或选项'
                return False, '', f'write_uncertain:搜狐草稿{detail}未确认，请先到草稿箱核对'
            button = page.locator('li.publish-report-btn.negative-button').filter(
                has_text='存草稿')
            if (await button.count() != 1 or not await button.is_visible()
                    or (await button.inner_text()).strip() != '存草稿'):
                return False, '', 'write_uncertain:未找到搜狐存草稿按钮，请先到草稿箱核对'

            step = '保存草稿'
            await _notify(on_stage, '正在保存搜狐草稿')
            async with page.expect_response(
                lambda response: (
                    (data := _draft_request_data(response.request)) is not None
                    and data.get('auto') is not True
                    and str(data.get('id') or '') == draft_id),
                timeout=30000,
            ) as pending:
                await button.click(timeout=10000)
            response = await pending.value
            receipt = await response.json()
            if not response.ok or not isinstance(receipt, dict) or receipt.get('success') is not True:
                return False, '', 'write_uncertain:搜狐草稿保存回执异常，请先到草稿箱核对'
            if receipt.get('data') and str(receipt['data']) != draft_id:
                return False, '', 'write_uncertain:搜狐草稿回执编号不一致，请先到草稿箱核对'

            step = '核对草稿'
            await _notify(on_stage, '正在重新打开搜狐草稿核对内容')
            try:
                await page.wait_for_url('**/contentManagement/first/page**', timeout=15000)
            except Exception:
                await _open_list(page)
            deadline = asyncio.get_running_loop().time() + 30
            new_cards = {}
            while asyncio.get_running_loop().time() < deadline:
                new_cards = {key: card for key, card in (await _draft_cards(page, title.strip())).items()
                             if key not in before}
                if new_cards:
                    break
                await asyncio.sleep(0.5)
            if len(new_cards) != 1 or draft_id not in new_cards:
                return False, '', 'write_uncertain:无法唯一确认新增搜狐草稿，请先到草稿箱核对'
            card = new_cards[draft_id]
            edit = card.get_by_text('编辑', exact=True)
            if await edit.count() != 1:
                return False, '', 'write_uncertain:已找到草稿，但无法打开核对，请先到搜狐草稿箱检查'
            async with page.expect_navigation(wait_until='domcontentloaded', timeout=30000):
                await edit.click(timeout=10000)
            if _draft_id(page.url) != draft_id:
                return False, '', 'write_uncertain:打开的搜狐草稿编号不一致，请先到草稿箱核对'
            heading = page.locator(_TITLE)
            body = page.locator(_BODY)
            await heading.first.wait_for(state='visible', timeout=30000)
            deadline = asyncio.get_running_loop().time() + 30
            mismatch = []
            while asyncio.get_running_loop().time() < deadline:
                if await _matches(page, title.strip(), desc, files, cover_path, names, options,
                                  on_mismatch=mismatch.append):
                    return True, _LIST, ''
                await asyncio.sleep(0.5)
            detail = mismatch[-1] if mismatch else '内容或选项'
            return False, '', f'write_uncertain:搜狐草稿{detail}未确认，请先到草稿箱核对'
        except Exception as exc:
            if submitted:
                detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                return False, '', f'write_uncertain:搜狐草稿结果不明（{step}：{detail}），请先到草稿箱核对'
            return False, '', f'搜狐保存前操作失败（{step}，{type(exc).__name__}），未提交草稿'
        finally:
            if guard and not page.is_closed():
                await page.unroute(guard_pattern, guard)
            if track:
                page.remove_listener('request', track)
                page.remove_listener('requestfinished', finish)
                page.remove_listener('requestfailed', finish)
            if not retain and not page.is_closed():
                await page.close()
