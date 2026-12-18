"""只转发当前工作区中的抖音登录、验证或发布页面。"""
import asyncio
from contextlib import suppress
from urllib.parse import urlsplit

from fastapi import WebSocket, WebSocketDisconnect

from app import runtime
from app.db import get_session
from app.models import PublishTask

pages = {}
publish_pages = {}


def _publish_wait(task_id):
    with get_session() as session:
        task = session.get(PublishTask, task_id)
        if not task or task.platform != "douyin" or task.archived:
            return None
        if task.status == "pending":
            return task.blocked_reason or "抖音任务正在排队，开始执行后将自动显示页面…"
        if task.status == "publishing":
            return runtime.engine.get_publish_stage(task_id) or "正在准备抖音发布环境…"
        return ""


def login_origin(page):
    host = urlsplit(page.url).hostname or ""
    return page.url.startswith("https://") and (host == "douyin.com" or host.endswith(".douyin.com"))


async def login_view(socket: WebSocket, task_id: str = "", account_id: int | None = None,
                     publish_id: int | None = None):
    # 验证窗口只接管当前工作区已经打开的抖音账号页面，不创建新的登录任务。
    lease = runtime.open_browsers.get(account_id) if account_id else None
    task = runtime.login_tasks.get(task_id)
    if publish_id is not None:
        allowed = not task_id and account_id is None and _publish_wait(publish_id) is not None
    elif account_id is not None:
        allowed = not task_id and lease and lease.platform == "douyin" and lease.active
    else:
        allowed = task and task.get("platform") == "douyin" and not task.get("creator")
    if not allowed:
        await socket.close(code=1008)
        return
    await socket.accept()
    pressed = False
    page = None
    capture_failures = 0
    try:
        while True:
            event = await asyncio.wait_for(socket.receive_json(), 20)
            kind = event["type"]
            if publish_id is not None:
                # 排队时不启动浏览器。窗口只跟随本次执行，断开不取消任务。
                current = publish_pages.get(publish_id)
                if page is not None and page is not current:
                    await socket.close()
                    return
                page = current
                if not page or page.is_closed() or page.url == "about:blank":
                    message = _publish_wait(publish_id)
                    if not message:
                        await socket.close()
                        return
                    await socket.send_text(message)
                    continue
                active = True
            elif lease:
                active = runtime.open_browsers.get(account_id) is lease and lease.active
                page = lease.page
                active = active and page and not page.is_closed()
            else:
                state = runtime.login_tasks.get(task_id, {}).get("status")
                active = state in {"opening", "waiting", "verification"}
                page = pages.get(task_id)
            if not active:
                await socket.close()
                return
            if not page or page.is_closed():
                await socket.send_text("正在加载抖音登录页…")
                continue
            if not login_origin(page):
                await socket.close(code=1008)
                return
            if kind == "frame":
                # 客户端绘制完成后再请求下一帧，慢网络不会积压画面。
                try:
                    frame = await page.screenshot(type="jpeg", quality=82, scale="css", timeout=5000)
                except Exception:
                    # 页面跳转或字体加载期间可能暂时无法截帧，保留同一窗口继续读取。
                    capture_failures += 1
                    if page.is_closed() or capture_failures >= 5:
                        raise
                    await socket.send_text("正在等待抖音页面显示…")
                    continue
                capture_failures = 0
                if not login_origin(page) or (publish_id is not None and publish_pages.get(publish_id) is not page):
                    await socket.close(code=1008)
                    return
                await socket.send_bytes(frame)
            elif kind in {"down", "move", "up"}:
                await page.mouse.move(float(event["x"]), float(event["y"]))
                if kind == "down":
                    await page.mouse.down()
                    pressed = True
                elif kind == "up":
                    await page.mouse.up()
                    pressed = False
            elif kind == "wheel":
                await page.mouse.wheel(0, float(event["delta"]))
            elif kind == "text":
                await page.keyboard.insert_text(event["value"][:128])
            elif kind == "key" and event["value"] in {
                "Enter", "Backspace", "Tab", "Delete", "Escape", "ArrowLeft", "ArrowRight",
            }:
                await page.keyboard.press(event["value"])
    except WebSocketDisconnect:
        return
    except Exception:
        # 页面可能在截帧中完成登录并关闭，最终结果由登录任务给出。
        with suppress(RuntimeError, OSError):
            await socket.close(code=1011)
    finally:
        if pressed and page and not page.is_closed():
            with suppress(Exception):
                await page.mouse.up()
