"""只在当前工作区内转发扫码任务的页面，不共享整个桌面。"""
import asyncio
from contextlib import suppress
from urllib.parse import urlsplit

from fastapi import WebSocket, WebSocketDisconnect

from app import runtime

pages = {}


def login_origin(page):
    host = urlsplit(page.url).hostname or ""
    return page.url.startswith("https://") and (host == "douyin.com" or host.endswith(".douyin.com"))


async def login_view(socket: WebSocket, task_id: str):
    task = runtime.login_tasks.get(task_id)
    if not task or task.get("platform") != "douyin" or task.get("creator"):
        await socket.close(code=1008)
        return
    await socket.accept()
    pressed = False
    page = None
    try:
        while True:
            event = await asyncio.wait_for(socket.receive_json(), 20)
            kind = event["type"]
            state = runtime.login_tasks.get(task_id, {}).get("status")
            if state not in {"opening", "waiting", "verification"}:
                await socket.close()
                return
            page = pages.get(task_id)
            if not page or page.is_closed():
                await socket.send_text("正在加载抖音登录页…")
                continue
            if not login_origin(page):
                await socket.close(code=1008)
                return
            if kind == "frame":
                # 客户端绘制完成后再请求下一帧，慢网络不会积压画面。
                frame = await page.screenshot(type="jpeg", quality=82, scale="css", timeout=5000)
                if login_origin(page):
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
