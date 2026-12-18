"""从抖音创作者后台读取本人作品与统计。

卡片及 React 数据定位参考 mdldm-maitian 的 account-douyin.mjs，MIT 许可见
licenses/mdldm-maitian.txt。页面结构变化时返回错误，不保存不完整结果。
"""
import asyncio
from contextlib import suppress

_PAGE_DATA = r"""() => {
  const text = document.body?.innerText || '';
  const cards = [...document.querySelectorAll('[class*=video-card-]')];
  if (!cards.length) {
    if (/扫码登录|登录后查看|请先登录/.test(text)) return {error:'logged_out:请登录抖音创作者中心'};
    if (/暂无作品|暂无视频|还没有作品/.test(text)) return {items:[], done:true};
    return null;
  }
  const items = [];
  for (const card of cards) {
    let fiber = card[Object.keys(card).find(k => k.startsWith('__reactFiber'))];
    let item = null;
    for (let i = 0; fiber && i < 25; i++, fiber = fiber.return) {
      item = Object.values(fiber.memoizedProps || {}).find(v => v && typeof v === 'object' && v.aweme_id && v.desc !== undefined);
      if (item) break;
    }
    if (!item || !/^\d+$/.test(String(item.aweme_id)) || !item.statistics)
      return {error:'parse_error:抖音作品卡片结构发生变化'};
    const published = Number(item.publish_time || item.create_time || 0);
    if (item.status?.in_reviewing || published * 1000 > Date.now()) continue;
    items.push({aweme_id:String(item.aweme_id), desc:String(item.item_title || item.desc || ''),
      create_time:published, statistics:item.statistics, video:item.video || {}, images:item.images || null});
  }
  const next = document.querySelector('[aria-label="下一页"],[title="下一页"],[aria-label="Next Page"],[title="Next Page"],[class*="page-next"]');
  const disabled = next && (next.disabled || next.getAttribute('aria-disabled') === 'true' || /disabled/.test(String(next.className) + ' ' + String(next.parentElement?.className || '')));
  const root = document.querySelector('[class*="pagination"],[class*="page-item"],[class*="list-header"]');
  const total = ((root?.innerText || '').match(/共\s*(\d+)\s*(?:条|个)/) || [])[1];
  return {items, hasNext:!!next, done:!!disabled || /没有更多|全部加载完成|到底了/.test(text), total:total == null ? null : Number(total)};
}"""


async def fetch_douyin_creator_works(mgr, identity, max_steps=150):
    """只返回确认读完的作品列表；页面异常不以空作品成功处理。"""
    page = await mgr.new_page(identity, False)
    collected = {}
    cdp = None
    try:
        await page.goto("https://creator.douyin.com/creator-micro/content/manage",
                        wait_until="domcontentloaded", timeout=45000)
        # Patchright 的页面求值处于隔离世界，React 属性必须从页面主世界读取。
        cdp = await page.context.new_cdp_session(page)
        previous = None
        for _ in range(max_steps):
            data = None
            for _ in range(15):
                result = await cdp.send("Runtime.evaluate", {
                    "expression": f"({_PAGE_DATA})()", "returnByValue": True,
                })
                if result.get("exceptionDetails"):
                    return [], "parse_error:抖音页面数据读取失败"
                data = result.get("result", {}).get("value")
                if data and (data.get("error") or data.get("done") or previous is None
                             or tuple(row["aweme_id"] for row in data.get("items") or []) != previous):
                    break
                await asyncio.sleep(1)
            if not data:
                return [], "parse_error:抖音创作者中心列表未加载"
            if data.get("error"):
                return [], data["error"]
            rows = data.get("items") or []
            signature = tuple(row["aweme_id"] for row in rows)
            if previous is not None and signature == previous:
                return [], "parse_error:抖音作品列表未继续加载，未保存不完整结果"
            for row in rows:
                collected[row["aweme_id"]] = row
            total = data.get("total")
            if data.get("done") or (total is not None and len(collected) >= total):
                return list(collected.values()), ("" if collected else "empty_confirmed")
            previous = signature
            if data.get("hasNext"):
                await page.locator('[aria-label="下一页"],[title="下一页"],[aria-label="Next Page"],[title="Next Page"],[class*="page-next"]').first.click()
            else:
                await page.evaluate("""() => { const el = document.querySelector('div[class*="list-scroll"]'); if (el) el.scrollTop = el.scrollHeight; else window.scrollTo(0, document.body.scrollHeight); }""")
            await asyncio.sleep(2)
        return [], "parse_error:抖音作品数量超过单次采集上限，未保存不完整结果"
    except Exception as exc:
        return [], f"browser_error:读取抖音创作者中心失败：{type(exc).__name__}"
    finally:
        if cdp is not None:
            with suppress(Exception):
                await cdp.detach()
        with suppress(Exception):
            await page.close()
