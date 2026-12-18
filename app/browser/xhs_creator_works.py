"""读取小红书创作中心已发布笔记及指标。"""
import asyncio
import json
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from app.browser.hub_common import _num
from app.browser.xhs_fetcher import _visible_page_scope


def _normalize_xhs_creator(row):
    item_id = str(row.get("id") or "")
    if not item_id:
        raise ValueError("笔记缺少平台 ID")
    fields = {"play_count": "view_count", "like_count": "likes", "comment_count": "comments_count",
              "collect_count": "collected_count", "share_count": "shared_count"}
    availability = {key: isinstance(row.get(field), (int, float)) and not isinstance(row.get(field), bool)
                    and row[field] >= 0 for key, field in fields.items()}
    timestamp = _num(row.get("visible_time"))
    if not timestamp:
        try:
            timestamp = int(datetime.strptime(str(row.get("time") or ""), "%Y-%m-%d %H:%M")
                            .replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
        except ValueError:
            timestamp = 0
    images = row.get("images_list") or []
    token = str(row.get("xsec_token") or "")
    params = {"xsec_token": token} if token else {}
    if token and row.get("xsec_source"):
        params["xsec_source"] = row["xsec_source"]
    query = urlencode(params)
    return {"item_id": item_id, "desc": row.get("display_title") or "",
            "media_type": "video" if row.get("type") == "video" else "images",
            "cover_url": images[0].get("url", "") if images and isinstance(images[0], dict) else "",
            "source_url": f"https://www.xiaohongshu.com/explore/{item_id}" + (f"?{query}" if query else ""),
            "create_time": timestamp, "xsec_token": token,
            **{key: _num(row.get(field)) for key, field in fields.items()},
            "metric_availability_json": json.dumps(availability), "status": ""}


async def fetch_xhs_creator_works(mgr, identity):
    """由笔记管理页滚动触发平台分页，直至平台明确返回结束游标。"""
    queue = asyncio.Queue()
    tasks = set()

    async def capture(resp):
        try:
            url = urlsplit(resp.url)
            if url.path != "/api/galaxy/v2/creator/note/user/posted" or parse_qs(url.query).get("tab") != ["0"]:
                return
            payload = await resp.json()
            await queue.put(payload.get("data") if isinstance(payload, dict) else None)
        except Exception:
            await queue.put(None)

    def on_response(resp):
        task = asyncio.create_task(capture(resp))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    try:
        async with _visible_page_scope(mgr, identity, False) as page:
            page.on("response", on_response)
            try:
                await page.goto("https://creator.xiaohongshu.com/new/note-manager",
                                wait_until="domcontentloaded", timeout=45000)
                works, ids = [], set()
                for _ in range(200):
                    data = await asyncio.wait_for(queue.get(), timeout=20)
                    if not isinstance(data, dict) or not isinstance(data.get("notes"), list) or "page" not in data:
                        return [], "parse_error:小红书创作中心返回数据无法识别"
                    notes = data["notes"]
                    for row in notes:
                        work = _normalize_xhs_creator(row)
                        if work["item_id"] not in ids:
                            ids.add(work["item_id"])
                            works.append(work)
                    if data["page"] == -1:
                        return works, ("" if works else "empty_confirmed")
                    if not notes:
                        return [], "parse_error:小红书笔记列表提前结束"
                    # 创作中心内容在独立滚动容器内，滚到底后平台自行发起签名请求。
                    await asyncio.sleep(1)
                    moved = await page.evaluate("""() => { const e=document.querySelector('div.content');
                        if (!e) return false; e.scrollTop=e.scrollHeight; return true; }""")
                    if not moved:
                        return [], "parse_error:小红书笔记滚动区域未找到"
                return [], "parse_error:小红书笔记超过单次同步上限"
            finally:
                page.remove_listener("response", on_response)
                for task in tasks:
                    task.cancel()
    except asyncio.TimeoutError:
        return [], "browser_error:小红书笔记列表未加载完成，请检查创作中心登录状态"
    except Exception as exc:
        return [], f"browser_error:读取小红书创作中心失败：{type(exc).__name__}"
