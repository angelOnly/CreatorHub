"""通过企鹅号官方编辑页保存纯文字文章草稿。"""
import asyncio
import inspect
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from app.platforms.articles.publish import _nonempty_lines, _paste_body


_EDITOR = 'https://om.qq.com/main/creation/article'
_LIST = 'https://om.qq.com/main/management/articleManage'
_TITLE = '.omui-articletitle__title1 .omui-inputautogrowing__inner'
_BODY = '.ProseMirror[contenteditable="true"]'
_DECLARATION = '#articlePublish-selfDeclaration .omui-contentbutton__title'
QQ_DECLARATIONS = frozenset({
    '无需标注', '该文章由AI生成', '该文章由AI辅助创作', '个人观点，仅供参考',
    '虚构演绎，仅供娱乐', '内容包含营销广告信息', '健康医疗分享，仅供参考',
    '危险行为，请勿模仿',
})


def validate_qq_draft(title, body, files=(), *, cover_path='', topics='', qq_options=None):
    if files or cover_path or topics:
        raise ValueError('企鹅号草稿暂不支持正文图片、封面和话题，请先移除')
    if not 5 <= len(title.strip()) <= 64:
        raise ValueError('企鹅号文章标题须为 5 至 64 字')
    if not body.strip():
        raise ValueError('企鹅号文章正文不能为空')
    if not isinstance(qq_options, dict) or qq_options.get('declaration') not in QQ_DECLARATIONS:
        raise ValueError('请选择与文章实际内容一致的企鹅号自主声明')


async def _notify(callback, message):
    if callback:
        result = callback(message)
        if inspect.isawaitable(result):
            await result


def _article_id(href):
    return parse_qs(urlsplit(href or '').query).get('articleId', [''])[0]


def _declaration_matches(actual, expected):
    return actual.strip().removeprefix('作者声明：').strip() == expected


async def _find_draft(page, article_id, title):
    await page.goto(_LIST, wait_until='domcontentloaded', timeout=60000)
    draft_filter = page.get_by_role('button', name='草稿', exact=True)
    await draft_filter.wait_for(state='visible', timeout=30000)
    async with page.expect_response(
        lambda response: (urlsplit(response.url).hostname == 'om.qq.com'
                          and urlsplit(response.url).path == '/marticle/article/list'
                          and response.request.method == 'GET'),
        timeout=30000,
    ):
        await draft_filter.click(timeout=10000)
    cards = page.locator('[class^="card-cls"]')
    deadline = asyncio.get_running_loop().time() + 30
    while asyncio.get_running_loop().time() < deadline:
        matches = []
        for index in range(await cards.count()):
            card = cards.nth(index)
            heading = card.locator('[class^="card__title-cls"]')
            edit = card.get_by_text('编辑', exact=True)
            if (await heading.count() != 1 or (await heading.inner_text()).strip() != title
                    or await card.get_by_text('草稿', exact=True).count() != 1
                    or await edit.count() != 1):
                continue
            href = await edit.get_attribute('href') or ''
            if _article_id(href) == article_id:
                matches.append(urljoin(_LIST, href))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return ''
        await asyncio.sleep(0.5)
    return ''


async def save_qq_draft(mgr, identity, state, media_type, title, desc, files, *,
                        cover_path='', topics='', qq_options=None, save_as_draft=False,
                        headed=True, on_submit=None, on_stage=None, on_page=None):
    if mgr is None or identity is None or identity.platform != 'qq_content' or not state:
        return False, '', '请先完成企鹅号登录'
    if media_type != 'article' or not save_as_draft:
        return False, '', '企鹅号当前只支持保存文章到平台草稿箱'
    try:
        validate_qq_draft(title, desc, files, cover_path=cover_path, topics=topics,
                          qq_options=qq_options)
    except ValueError as exc:
        return False, '', str(exc)

    declaration = qq_options['declaration']
    submitted = False
    step = '打开文章编辑器'
    retain = bool(headed and getattr(mgr, 'resident_sessions', False))
    async with mgr.temporary_headed_context(identity, keep_context=retain) as ctx:
        page = await mgr.acquire_headed_page(ctx, identity, reuse_task_page=retain)
        if on_page:
            on_page(page)
        try:
            await _notify(on_stage, '正在打开企鹅号文章编辑器')
            # 等待编辑器初始化及网络安静，让自动保存缓存先恢复。
            async with page.expect_response(
                lambda response: (urlsplit(response.url).hostname == 'om.qq.com'
                                  and urlsplit(response.url).path == '/marticle/creation/initInfo'
                                  and response.request.method == 'GET'),
                timeout=30000,
            ) as init_pending:
                await page.goto(_EDITOR, wait_until='domcontentloaded', timeout=60000)
            if not (await init_pending.value).ok:
                return False, '', '企鹅号编辑器初始化失败，请先在平台检查'
            await page.wait_for_load_state('networkidle', timeout=30000)
            heading = page.locator(_TITLE)
            body = page.locator(_BODY)
            await heading.first.wait_for(state='visible', timeout=30000)
            await asyncio.sleep(1)
            if await heading.count() != 1 or await body.count() != 1:
                return False, '', '未找到唯一的企鹅号标题和正文编辑框'
            if (await heading.inner_text()).strip() or (await body.inner_text()).strip():
                return False, '', '企鹅号编辑器已有自动保存内容，请先在平台处理'

            step = '填写标题和正文'
            await _notify(on_stage, '正在填写企鹅号文章标题和正文')
            # 编辑器会自动保存，填写前就记录边界，断线后先核对平台。
            await _notify(on_submit, 'browser')
            submitted = True
            await heading.fill(title.strip())
            await _paste_body(body, desc.strip())
            if ((await heading.inner_text()).strip() != title.strip()
                    or _nonempty_lines(await body.inner_text()) != _nonempty_lines(desc)):
                return False, '', 'write_uncertain:企鹅号标题或正文未正确填入，请先到草稿箱核对'

            step = '设置自主声明'
            await _notify(on_stage, '正在设置企鹅号自主声明')
            await page.get_by_role('button', name='添加内容自主声明', exact=True).click(timeout=10000)
            choice = page.locator('label').filter(has_text=re.compile(
                '^' + re.escape(declaration) + '$'))
            confirm = page.get_by_role('button', name='确认', exact=True)
            if await choice.count() != 1 or await confirm.count() != 1:
                return False, '', 'write_uncertain:未找到唯一的企鹅号自主声明选项，请先到草稿箱核对'
            await choice.click(timeout=10000)
            if not await choice.locator('input').is_checked():
                return False, '', 'write_uncertain:企鹅号自主声明未正确选中，请先到草稿箱核对'
            await confirm.click(timeout=10000)
            selected = page.locator(_DECLARATION)
            await selected.wait_for(state='visible', timeout=10000)
            if not _declaration_matches(await selected.inner_text(), declaration):
                return False, '', 'write_uncertain:企鹅号自主声明未确认，请先到草稿箱核对'

            step = '保存草稿'
            button = page.get_by_role('button', name='存草稿', exact=True)
            if (await button.count() != 1 or not await button.is_visible()
                    or not await button.is_enabled()):
                return False, '', 'write_uncertain:未找到企鹅号存草稿按钮，请先到草稿箱核对'
            await _notify(on_stage, '正在保存企鹅号草稿')
            async with page.expect_response(
                lambda response: (urlsplit(response.url).hostname == 'om.qq.com'
                                  and urlsplit(response.url).path == '/marticlepublish/omSave'
                                  and response.request.method == 'POST'),
                timeout=30000,
            ) as pending:
                await button.click(timeout=10000)
            response = await pending.value
            receipt = await response.json()
            result = receipt.get('response', {}) if isinstance(receipt, dict) else {}
            data = receipt.get('data', {}) if isinstance(receipt, dict) else {}
            article_id = str(data.get('articleId', '')) if isinstance(data, dict) else ''
            if (not response.ok or not isinstance(result, dict) or str(result.get('code')) != '0'
                    or not re.fullmatch(r'[A-Za-z0-9]+', article_id)):
                return False, '', 'write_uncertain:企鹅号草稿保存回执异常，请先到草稿箱核对'

            step = '核对草稿'
            await _notify(on_stage, '正在重新打开企鹅号草稿核对内容')
            edit_url = await _find_draft(page, article_id, title.strip())
            if not edit_url or urlsplit(edit_url).hostname != 'om.qq.com':
                return False, '', 'write_uncertain:未能在企鹅号草稿列表确认新增草稿，请先核对'
            await page.goto(edit_url, wait_until='domcontentloaded', timeout=60000)
            heading = page.locator(_TITLE)
            body = page.locator(_BODY)
            selected = page.locator(_DECLARATION)
            await heading.first.wait_for(state='visible', timeout=30000)
            deadline = asyncio.get_running_loop().time() + 30
            while asyncio.get_running_loop().time() < deadline:
                if (await heading.count() == 1 and await body.count() == 1
                        and await selected.count() == 1
                        and (await heading.inner_text()).strip() == title.strip()
                        and _nonempty_lines(await body.inner_text()) == _nonempty_lines(desc)
                        and _declaration_matches(await selected.inner_text(), declaration)):
                    return True, _LIST, ''
                await asyncio.sleep(0.5)
            return False, '', 'write_uncertain:企鹅号草稿内容或声明未确认，请先到草稿箱核对'
        except Exception as exc:
            if submitted:
                return False, '', 'write_uncertain:企鹅号草稿保存结果不明，请先到草稿箱核对'
            return False, '', f'企鹅号保存前操作失败（{step}，{type(exc).__name__}），未提交草稿'
        finally:
            if not retain and not page.is_closed():
                await page.close()
