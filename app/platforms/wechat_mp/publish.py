"""通过公众号官方编辑页保存文章草稿。"""
import asyncio
import hashlib
import inspect
import mimetypes
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from patchright.async_api import TimeoutError as BrowserTimeoutError


_HOME = 'https://mp.weixin.qq.com/'
_TITLE = ".title-editor__input .ProseMirror[contenteditable='true']"
_BODY = ".rich_media_content .ProseMirror[contenteditable='true']"


class WechatCoverError(Exception):
    """封面流程失败时保留可定位的操作阶段。"""


class _ArticleHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.has_images = False
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'img':
            self.has_images = True
        if tag.lower() in ('script', 'style'):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag.lower() in ('script', 'style') and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data)


def validate_wechat_article(title, markup, files=(), topics='',
                            *, allow_incomplete=False):
    """校验公众号草稿目前已验证的输入范围。"""
    if files:
        raise ValueError('公众号正文图片尚未验证，请先移除')
    if topics:
        raise ValueError('公众号话题尚未验证，请先移除')
    if len(title.strip()) > 64:
        raise ValueError('公众号文章标题不能超过 64 字')
    parsed = _ArticleHTML()
    parsed.feed(markup or '')
    if parsed.has_images:
        raise ValueError('公众号正文图片尚未验证，请先移除')
    if not allow_incomplete and (not title.strip() or not parsed.parts):
        raise ValueError('公众号文章标题和正文均不能为空')
    return parsed.parts


def _editor_url(token, draft_id=''):
    params = {'t': 'media/appmsg_edit_v2', 'action': 'edit', 'type': '77'}
    params['appmsgid' if draft_id else 'isNew'] = draft_id or '1'
    params['token'] = token
    return _HOME + 'cgi-bin/appmsg?' + urlencode(params)


def _saved_draft_id(url, token):
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    if (parsed.scheme != 'https' or parsed.hostname != 'mp.weixin.qq.com'
            or parsed.path != '/cgi-bin/appmsg'
            or query.get('t', [''])[0] not in ('media/appmsg_edit_v2', 'media/appmsg_edit')
            or query.get('action', [''])[0] != 'edit'
            or query.get('token', [''])[0] != token):
        return ''
    draft_id = query.get('appmsgid', [''])[0]
    return draft_id if re.fullmatch(r'[1-9][0-9]*', draft_id) else ''


async def _notify(callback, message):
    if callback:
        value = callback(message)
        if inspect.isawaitable(value):
            await value


async def _visible(locator):
    for index in range(await locator.count()):
        item = locator.nth(index)
        if await item.is_visible() and await item.is_enabled():
            return item
    return None


async def _matches(page, title, chunks):
    return await page.evaluate('''({title, chunks, titleSelector, bodySelector}) => {
      const heading = document.querySelector(titleSelector);
      const body = document.querySelector(bodySelector);
      if (!heading || !body) return false;
      const norm = value => value.replace(/[\\s\\u200b\\ufeff]/g, "");
      if (norm(heading.textContent || "") !== norm(title)) return false;
      const actual = norm(body.textContent || "");
      let cursor = 0;
      for (const part of chunks) {
        const text = norm(part);
        if (!text) continue;
        const index = actual.indexOf(text, cursor);
        if (index < 0) return false;
        cursor = index + text.length;
      }
      return true;
    }''', {'title': title, 'chunks': chunks, 'titleSelector': _TITLE, 'bodySelector': _BODY})


async def _wait_matching(page, title, chunks, timeout=20):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline and not page.is_closed():
        try:
            if await _matches(page, title, chunks):
                return True
        except Exception:
            pass
        await asyncio.sleep(0.25)
    return False


async def _set_ai_source(page):
    await page.locator('#js_claim_source_area .js_claim_source_desc').click(timeout=10000)
    dialog = page.locator('.weui-desktop-dialog').filter(has_text='声明类型').last
    await dialog.wait_for(state='visible', timeout=10000)
    await dialog.get_by_text('含AI生成内容', exact=True).click(timeout=10000)
    await dialog.get_by_role('button', name='确认', exact=True).click(timeout=10000)
    await dialog.wait_for(state='hidden', timeout=10000)


def _cover_upload(path):
    source = Path(path).resolve()
    if (source.parent == Path('./data/uploads').resolve()
            and re.fullmatch(r'[0-9a-f]{32}', source.stem)):
        return source.name, str(source)
    # 用户自有文件名可能与图片库已有素材重名；按内容生成稳定名称。
    data = source.read_bytes()
    filename = f'creatorhub-{hashlib.sha256(data).hexdigest()[:32]}{source.suffix.lower()}'
    return filename, {
        'name': filename,
        'mimeType': mimetypes.guess_type(filename)[0] or 'application/octet-stream',
        'buffer': data,
    }


async def _set_cover(page, path):
    phase = '打开封面菜单'
    try:
        await page.locator('#js_cover_area .js_cover_btn_area').first.click(timeout=10000)
        await page.locator('#js_cover_area .js_imagedialog:visible').first.click(timeout=10000)
        phase = '打开图片库'
        picker = page.locator('.weui-desktop-dialog').filter(has_text='选择图片').last
        await picker.wait_for(state='visible', timeout=30000)
        await picker.locator('.weui-desktop-img-picker__list__area').wait_for(
            state='visible', timeout=30000)
        filename, upload = _cover_upload(path)
        card = picker.locator('.weui-desktop-img-picker__item').filter(has_text=filename)
        try:
            # 图片库异步加载，先给已上传素材时间出现，避免误判后重复上传。
            await card.first.wait_for(state='visible', timeout=10000)
        except BrowserTimeoutError:
            phase = '上传图片并等待图片库'
            await picker.locator('.js_upload_btn_container input[type=file]').set_input_files(upload)
            await card.first.wait_for(state='visible', timeout=90000)
        phase = '选择图片'
        if 'selected' not in (await card.first.get_attribute('class') or '').split():
            await card.first.click(timeout=15000)
        await picker.get_by_role('button', name='下一步', exact=True).click(timeout=15000)
        phase = '裁剪封面'
        editor = page.locator('.weui-desktop-dialog').filter(has_text='编辑封面').last
        await editor.get_by_text('2.35:1', exact=False).first.wait_for(state='visible', timeout=60000)
        confirm = editor.get_by_role('button', name='确认', exact=True)
        await confirm.wait_for(state='visible', timeout=45000)
        await confirm.click(timeout=45000)
        await editor.wait_for(state='hidden', timeout=30000)
    except Exception as exc:
        raise WechatCoverError(f'{phase}：{type(exc).__name__}') from exc


async def _metadata_matches(page, options, cover_path):
    if options.get('author'):
        if (await page.locator('#author').input_value()).strip() != options['author']:
            return False
    if options.get('digest'):
        if (await page.locator('#js_description').input_value()).strip() != options['digest']:
            return False
    if options.get('ai_generated'):
        selected = page.locator('#js_claim_source_area .js_claim_source_selected')
        if not await selected.count() or '含AI生成内容' not in await selected.inner_text():
            return False
    if cover_path:
        cover = page.locator('#js_cover_area .js_cover_preview_new')
        if not await cover.count() or not await cover.first.is_visible():
            return False
        background = await cover.first.evaluate('(el) => getComputedStyle(el).backgroundImage')
        if not background or background == 'none':
            return False
    return True


async def _wait_metadata(page, options, cover_path, timeout=20):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline and not page.is_closed():
        try:
            if await _metadata_matches(page, options, cover_path):
                return True
        except Exception:
            pass
        await asyncio.sleep(0.25)
    return False


async def save_wechat_draft(mgr, identity, state, media_type, title, markup, files, *,
                            expected_name='', cover_path='', topics='', wechat_options=None,
                            save_as_draft=False,
                            headed=True, on_submit=None, on_stage=None, on_page=None):
    if mgr is None or identity is None or not state:
        return False, '', '请先完成公众号扫码登录'
    if media_type != 'article' or not save_as_draft:
        return False, '', '公众号当前仅支持保存文章到平台草稿箱'
    try:
        chunks = validate_wechat_article(title, markup, files, topics)
    except ValueError as exc:
        return False, '', str(exc)
    options = {
        'author': str((wechat_options or {}).get('author') or '').strip(),
        'digest': str((wechat_options or {}).get('digest') or '').strip(),
        'ai_generated': bool((wechat_options or {}).get('ai_generated')),
    }

    submitted = False
    step = '登录检查'
    retain = bool(headed and getattr(mgr, 'resident_sessions', False))
    async with mgr.temporary_headed_context(identity, keep_context=retain) as ctx:
        page = await mgr.acquire_headed_page(ctx, identity, reuse_task_page=retain)
        if on_page:
            on_page(page)
        try:
            await _notify(on_stage, '正在检查公众号登录状态')
            await page.goto(_HOME, wait_until='domcontentloaded', timeout=60000)
            name = await _visible(page.locator('.weui-desktop__name, .weui-desktop_name'))
            if not name:
                return False, '', '公众号登录已失效，请重新扫码'
            if expected_name and (await name.inner_text()).strip() != expected_name.strip():
                return False, '', '当前公众号与任务账号不一致，请重新扫码核对'
            home_url = urlsplit(page.url)
            token = parse_qs(home_url.query).get('token', [''])[0]
            if home_url.hostname != 'mp.weixin.qq.com' or not re.fullmatch(r'[1-9][0-9]*', token):
                return False, '', '无法确认公众号登录状态，请重新扫码'
            await _notify(on_stage, '正在打开公众号文章编辑器')
            step = '打开编辑器'
            await page.goto(_editor_url(token), wait_until='domcontentloaded', timeout=60000)
            await page.locator(_TITLE).first.wait_for(state='visible', timeout=30000)
            await page.locator(_BODY).first.wait_for(state='visible', timeout=30000)
            query = parse_qs(urlsplit(page.url).query)
            if query.get('appmsgid') or query.get('token', [''])[0] != token:
                return False, '', '未打开新的公众号文章，请检查平台页面'
            heading = await _visible(page.locator(_TITLE))
            body = await _visible(page.locator(_BODY))
            if not heading or not body:
                return False, '', '未找到可用的公众号标题或正文编辑框'
            # 微信的新建编辑器把占位提示作为不可编辑节点放在正文里。
            existing_body = await body.evaluate('''el => {
              const copy = el.cloneNode(true);
              copy.querySelectorAll(".editor_content_placeholder").forEach(node => node.remove());
              return copy.textContent || "";
            }''')
            if (await heading.inner_text()).strip() or existing_body.strip():
                return False, '', '编辑器中已有内容，请先在公众号后台处理'
            await _notify(on_stage, '正在填写公众号标题和正文')
            step = '填写标题和正文'
            await heading.fill(title.strip())
            await body.evaluate('''(el, data) => {
              el.focus();
              const range = document.createRange();
              range.selectNodeContents(el);
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              const clipboard = new DataTransfer();
              clipboard.setData("text/html", data.html);
              clipboard.setData("text/plain", data.text);
              el.dispatchEvent(new ClipboardEvent("paste", {
                clipboardData: clipboard, bubbles: true, cancelable: true
              }));
            }''', {'html': markup, 'text': '\n'.join(chunks)})
            if not await _wait_matching(page, title.strip(), chunks):
                return False, '', '公众号标题或正文未正确填入，未保存'
            step = '填写作者和摘要'
            if options['author']:
                await page.locator('#author').fill(options['author'])
            if options['digest']:
                await page.locator('#js_description').fill(options['digest'])
            if options['ai_generated']:
                await _notify(on_stage, '正在设置公众号创作来源')
                step = '设置创作来源'
                await _set_ai_source(page)
            if cover_path:
                await _notify(on_stage, '正在上传并设置公众号封面')
                step = '上传和设置封面'
                await _set_cover(page, cover_path)
            if not await _wait_metadata(page, options, cover_path):
                return False, '', '公众号作者、摘要或创作来源未正确填写，未保存'
            button = await _visible(page.locator(
                "button, a[role='button'], [role='button'], #js_submit"
            ).filter(has_text=re.compile(r'^(保存为草稿|保存草稿)$')))
            if not button:
                return False, '', '未找到可用的公众号保存草稿按钮'
            await _notify(on_stage, '正在保存公众号草稿')
            # 持久记录点击边界，保存后断开时不能重复创建草稿。
            await _notify(on_submit, 'browser')
            submitted = True
            await button.click(timeout=10000)
            deadline = asyncio.get_running_loop().time() + 30
            draft_id = ''
            while asyncio.get_running_loop().time() < deadline and not page.is_closed():
                draft_id = _saved_draft_id(page.url, token)
                if draft_id:
                    break
                await asyncio.sleep(0.25)
            if not draft_id:
                return False, '', 'write_uncertain:草稿已提交但未确认编号，请先到公众号草稿箱核对'
            await _notify(on_stage, '正在重新打开草稿核对内容')
            await page.goto(_editor_url(token, draft_id), wait_until='domcontentloaded', timeout=60000)
            if not await _wait_matching(page, title.strip(), chunks, timeout=30):
                return False, '', 'write_uncertain:已取得草稿编号，但重新读取内容未确认，请先到公众号草稿箱核对'
            if not await _wait_metadata(page, options, cover_path, timeout=30):
                return False, '', 'write_uncertain:草稿资料未确认，请先到公众号草稿箱核对'
            return True, _HOME, ''
        except Exception as exc:
            if submitted:
                return False, '', 'write_uncertain:公众号草稿保存结果不明，请先到草稿箱核对'
            if isinstance(exc, WechatCoverError):
                return False, '', f'公众号保存前操作失败（{exc}），未提交草稿'
            return False, '', f'公众号保存前操作失败（{step}，{type(exc).__name__}），未提交草稿'
        finally:
            if not retain and not page.is_closed():
                await page.close()
