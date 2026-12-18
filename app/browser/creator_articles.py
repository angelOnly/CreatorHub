"""从已登录创作中心读取作品列表；接口由页面本身发起并携带账号会话。"""
import asyncio
import json
from contextlib import suppress
from datetime import datetime
from urllib.parse import parse_qs, urljoin, urlsplit
from zoneinfo import ZoneInfo

from app.browser.hub_common import _num

_CONFIG = {
    "wechat_mp": ("https://mp.weixin.qq.com/", "/cgi-bin/appmsgpublish", 20),
    "qq_content": ("https://om.qq.com/main/management/articleManage", "/marticle/article/list", 50),
    "sohu": ("https://mp.sohu.com/mpfe/v4/contentManagement/first/page", "/mpbp/bp/news/v4/users/news", 50),
    "weibo": ("https://weibo.com/u/", "/ajax/statuses/mymblog", 0),
    "toutiao": ("https://mp.toutiao.com/profile_v4/manage/content/all", "/api/feed/mp_provider/v1/", 10),
}


def _available(item, fields):
    result = {}
    for name, field in fields.items():
        value = item.get(field) if field else None
        result[name] = isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
    return json.dumps(result)


def _local_timestamp(value):
    if not value:
        return 0
    try:
        return int(datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    except ValueError:
        return 0


def _unpack(platform, payload):
    """返回平台原始列表及其总数，格式不符时拒绝本次同步。"""
    if platform == "wechat_mp":
        if payload.get("base_resp", {}).get("ret") != 0:
            raise ValueError("公众号登录态失效或接口返回错误")
        page = json.loads(payload["publish_page"])
        return page["publish_list"], int(page["total_count"])
    if platform == "sohu":
        if not payload.get("success") or payload.get("code") != 2000000:
            raise ValueError("搜狐号列表接口返回错误")
        return payload["data"]["news"], int(payload["data"]["totalCount"])
    if platform == "weibo":
        if payload.get("ok") != 1:
            raise ValueError("微博列表接口返回错误")
        return payload["data"]["list"], int(payload["data"]["total"])
    if platform == "toutiao":
        if payload.get("login_status") != 1 or payload.get("message") != "success":
            raise ValueError("头条作品接口返回错误")
        return payload["data"], None
    if payload.get("response", {}).get("code") != 0:
        raise ValueError("企鹅号登录态失效或接口返回错误")
    data = payload["data"]
    return data["articles"], int(data["totalNumber"])


def _normalize(platform, rows):
    out = []
    for row in rows:
        if platform == "wechat_mp":
            group = json.loads(row["publish_info"])
            for item in group.get("appmsgex", []):
                item_id = str(item.get("aid") or "")
                if not item_id or item.get("is_deleted"):
                    continue
                out.append({"item_id": item_id, "desc": item.get("title") or "",
                    "media_type": "images", "cover_url": item.get("cover") or "",
                    "source_url": item.get("link") or "",
                    "create_time": _num(item.get("create_time") or (group.get("sent_info") or {}).get("time")),
                    "metric_availability_json": _available({}, {k: None for k in
                        ("play_count", "like_count", "comment_count", "collect_count", "share_count")}),
                    "status": ""})
        elif platform == "toutiao":
            cell = (row.get("assembleCell") or {}).get("itemCell") or {}
            article = cell.get("articleBase") or {}
            if article.get("itemStatus") != 20:
                continue
            item_id = str(article.get("gidStr") or "")
            if not item_id:
                raise ValueError("头条作品缺少平台 ID")
            stats = cell.get("itemCounter") or {}
            is_video = bool((cell.get("containsElements") or {}).get("hasVideo"))
            read_field = "videoWatchCount" if is_video else "readCount"
            fields = {"play_count": read_field, "like_count": "diggCount", "comment_count": "commentCount",
                      "collect_count": "repinCount", "share_count": None}
            out.append({"item_id": item_id, "desc": article.get("title") or article.get("content") or "",
                "media_type": "video" if is_video else "images", "cover_url": "",
                "source_url": article.get("articleURL") or article.get("displayURL") or "",
                "create_time": _num(article.get("publishTime") or article.get("createTime")),
                "play_count": _num(stats.get(read_field)), "like_count": _num(stats.get("diggCount")),
                "comment_count": _num(stats.get("commentCount")), "collect_count": _num(stats.get("repinCount")),
                "metric_availability_json": _available(stats, fields), "status": "已发布"})
        elif platform == "sohu":
            if str(row.get("status")) != "4":
                continue
            item_id = str(row.get("id") or "")
            if not item_id:
                raise ValueError("搜狐号作品缺少平台 ID")
            fields = {"play_count": "pv", "like_count": None, "comment_count": "cmt",
                      "collect_count": None, "share_count": None}
            timestamp = _num(row.get("postTime"))
            out.append({"item_id": item_id, "desc": row.get("title") or row.get("mobileTitle") or "",
                "media_type": "video" if row.get("type") == 2 else "images",
                "cover_url": row.get("cover") or "", "create_time": timestamp // 1000 if timestamp > 10**12 else timestamp,
                "play_count": _num(row.get("pv")), "comment_count": _num(row.get("cmt")),
                "metric_availability_json": _available(row, fields), "status": "已发布"})
        elif platform == "weibo":
            item_id = str(row.get("idstr") or "")
            if not item_id:
                raise ValueError("微博作品缺少平台 ID")
            fields = {"play_count": "reads_count", "like_count": "attitudes_count", "comment_count": "comments_count",
                      "collect_count": None, "share_count": "reposts_count"}
            try:
                created = int(datetime.strptime(row.get("created_at") or "", "%a %b %d %H:%M:%S %z %Y").timestamp())
            except ValueError:
                created = 0
            user_id = str((row.get("user") or {}).get("idstr") or "")
            mid = str(row.get("mblogid") or "")
            out.append({"item_id": item_id, "desc": row.get("text_raw") or "",
                "media_type": "images", "cover_url": "",
                "source_url": f"https://weibo.com/{user_id}/{mid}" if user_id and mid else "",
                "create_time": created, "play_count": _num(row.get("reads_count")),
                "like_count": _num(row.get("attitudes_count")), "comment_count": _num(row.get("comments_count")),
                "share_count": _num(row.get("reposts_count")), "metric_availability_json": _available(row, fields), "status": ""})
        else:
            # 创作中心列表中的 1 是已发布；草稿和审核中的条目不导入。
            if str(row.get("status")) != "1":
                continue
            item_id = str(row.get("article_id") or "")
            if not item_id:
                raise ValueError("企鹅号作品缺少平台 ID")
            fields = {"play_count": "read", "like_count": "like_count", "comment_count": "commentnum",
                      "collect_count": None, "share_count": None}
            out.append({"item_id": item_id, "desc": row.get("title") or row.get("ori_title") or "",
                "media_type": "video" if str(row.get("type")) == "56" else "images",
                "cover_url": (row.get("cover_pics") or [""])[0], "source_url": row.get("url") or "",
                "create_time": _local_timestamp(row.get("pub_time")),
                "play_count": _num(row.get("read")), "like_count": _num(row.get("like_count")),
                "comment_count": _num(row.get("commentnum")),
                "metric_availability_json": _available(row, fields), "status": "已发布"})
    return out


async def _wechat_read_users(page):
    """读取公众号内容分析页的统计区间阅读人数，不混入累计播放量。"""
    href = await page.locator('a[href*="/misc/appmsganalysis"]').first.get_attribute("href", timeout=10000)
    if not href:
        raise ValueError("未找到公众号内容分析入口")
    future = asyncio.get_running_loop().create_future()
    tasks = set()

    async def capture(resp):
        try:
            u = urlsplit(resp.url)
            if u.path != "/misc/appmsganalysis" or parse_qs(u.query).get("action") != ["get_article_list"] or future.done():
                return
            data = await resp.json()
            if not future.done():
                future.set_result((resp.url, data))
        except Exception:
            return

    def on_response(resp):
        task = asyncio.create_task(capture(resp))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    page.on("response", on_response)
    try:
        await page.goto(urljoin(page.url, href), wait_until="domcontentloaded", timeout=45000)
        template, data = await asyncio.wait_for(future, timeout=25)
        query = parse_qs(urlsplit(template).query)
        start = int(query["begin_timestamp"][0])
        end = int(query["end_timestamp"][0])
        out, offsets = {}, set()
        for _ in range(200):
            if data.get("base_resp", {}).get("ret") != 0 or not isinstance(data.get("article_list"), list):
                raise ValueError("公众号内容分析响应格式变化")
            for item in data["article_list"]:
                msg_id, item_idx, count = item.get("msg_id"), item.get("item_idx"), item.get("total_read_uv")
                if msg_id is not None and item_idx is not None and isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                    out[f"{msg_id}_{item_idx}"] = (count, start, end)
            offset = int(data.get("next_offset") or 0)
            if not offset:
                return out
            if offset in offsets:
                raise ValueError("公众号内容分析分页重复")
            offsets.add(offset)
            result = await page.evaluate("""async ({url, offset}) => {const u=new URL(url);
                u.searchParams.set('offset',String(offset)); const r=await fetch(u.toString(),{credentials:'include'});
                return {status:r.status,data:await r.json()}; }""", {"url": template, "offset": offset})
            if result.get("status") != 200:
                raise ValueError("公众号内容分析请求失败")
            data = result["data"]
        raise ValueError("公众号内容分析分页超过上限")
    finally:
        page.remove_listener("response", on_response)
        for task in tasks:
            task.cancel()


async def fetch_creator_articles(mgr, identity, platform, uid="", max_pages=500):
    """监听页面列表请求，复用同源会话逐页读取，未读完整则不返回部分结果。"""
    home, target_path, size = _CONFIG[platform]
    if platform == "weibo":
        if not uid or not str(uid).isdigit():
            return [], "missing_uid:微博账号缺少本人 UID，请刷新账号资料"
        home += str(uid)
    page = await mgr.new_page(identity, False)
    future = asyncio.get_running_loop().create_future()
    callbacks = set()

    async def capture(resp):
        try:
            parts = urlsplit(resp.url)
            if parts.path != target_path or future.done():
                return
            if platform == "wechat_mp" and parse_qs(parts.query).get("sub") != ["list"]:
                return
            data = await resp.json()
            request_headers = await resp.request.all_headers()
            headers = {k: v for k, v in request_headers.items() if k in {"x-requested-with", "dv-id", "sp-cm"}}
            if not future.done():
                future.set_result((resp.url, data, headers))
        except Exception:
            return

    def on_response(resp):
        task = asyncio.create_task(capture(resp))
        callbacks.add(task)
        task.add_done_callback(callbacks.discard)

    page.on("response", on_response)
    try:
        await page.goto(home, wait_until="domcontentloaded", timeout=45000)
        template, _, headers = await asyncio.wait_for(future, timeout=25)
        gathered, seen = [], set()
        position = 0
        cursor = "0"
        author_id = parse_qs(urlsplit(template).query).get("visited_uid", [""])[0] if platform == "toutiao" else ""
        if platform == "toutiao" and not author_id:
            return [], "parse_error:头条作品请求缺少账号 ID"
        for page_number in range(1, max_pages + 1):
            updates = ({"begin": str(position), "count": str(size)} if platform == "wechat_mp"
                       else {"pno": str(page_number), "psize": str(size)} if platform == "sohu"
                       else {"page": str(page_number)} if platform == "weibo"
                       else {"offset": cursor} if platform == "toutiao"
                       else {"index": str(page_number), "num": str(size)})
            result = await page.evaluate("""async ({url, updates, headers}) => {
                const u = new URL(url);
                for (const [key, value] of Object.entries(updates)) u.searchParams.set(key, value);
                const response = await fetch(u.toString(), {credentials:'include', headers});
                return {status:response.status, data:await response.json()};
            }""", {"url": template, "updates": updates, "headers": headers})
            if result.get("status") != 200:
                return [], "browser_error:创作中心请求失败"
            rows, total = _unpack(platform, result["data"])
            if not isinstance(rows, list):
                return [], "parse_error:创作中心作品列表格式变化"
            if not rows:
                if platform == "toutiao" and not result["data"].get("has_more"):
                    break
                if position >= total:
                    break
                return [], "parse_error:作品列表提前结束，未保存不完整结果"
            # 以平台 ID 验证分页未重复；公众号每个群发包含多篇文章。
            id_field = {"qq_content": "article_id", "sohu": "id", "weibo": "idstr"}.get(platform)
            if platform == "toutiao":
                cells = [(row.get("assembleCell") or {}).get("itemCell") or {} for row in rows]
                if any(str((cell.get("userInfo") or {}).get("userID") or "") != author_id for cell in cells):
                    return [], "parse_error:头条作品作者与所选账号不一致"
                keys = [str((cell.get("articleBase") or {}).get("gidStr") or "") for cell in cells]
            else:
                keys = [str(json.loads(row["publish_info"]).get("msgid") or "") for row in rows] if platform == "wechat_mp" else [str(row.get(id_field) or "") for row in rows]
            if any(not key for key in keys) or all(key in seen for key in keys):
                return [], f"parse_error:第 {page_number} 页缺少作品 ID 或整页重复，未保存不完整结果"
            for key, row in zip(keys, rows):
                if key not in seen:
                    seen.add(key)
                    gathered.append(row)
            position += len(rows)
            if platform == "toutiao":
                if not result["data"].get("has_more"):
                    break
                next_cursor = str(result["data"].get("offset") or "")
                if not next_cursor or next_cursor == cursor:
                    return [], "parse_error:头条分页游标未更新，未保存不完整结果"
                cursor = next_cursor
            elif position >= total:
                break
            await asyncio.sleep(.2)
        else:
            return [], "parse_error:作品超过单次同步上限，未保存不完整结果"
        works = _normalize(platform, gathered)
        warning = ""
        if platform == "wechat_mp" and works:
            try:
                metrics = await _wechat_read_users(page)
                for work in works:
                    value = metrics.get(work["item_id"])
                    if value is not None:
                        work["read_users"], work["read_users_start"], work["read_users_end"] = value
                        availability = json.loads(work["metric_availability_json"])
                        availability["read_users"] = True
                        work["metric_availability_json"] = json.dumps(availability)
            except Exception:
                warning = "partial:公众号作品已同步，但内容分析数据未能读取"
        return works, (warning if works else "empty_confirmed")
    except asyncio.TimeoutError:
        return [], "browser_error:创作中心列表未加载，请检查登录状态"
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return [], "parse_error:创作中心返回数据无法识别，未保存不完整结果"
    except Exception as exc:
        return [], f"browser_error:读取创作中心失败：{type(exc).__name__}"
    finally:
        page.remove_listener("response", on_response)
        for task in callbacks:
            task.cancel()
        with suppress(Exception):
            await page.close()
