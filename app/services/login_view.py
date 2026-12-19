"""只转发当前工作区登录、账号验证或发布任务实际使用的平台页面。"""
import asyncio
from contextlib import suppress

from fastapi import WebSocket, WebSocketDisconnect
from sqlmodel import select

from app import runtime
from app.browser.platform_urls import PLATFORM_HOSTS, platform_url_allowed
from app.db import get_session
from app.models import PublishTask

pages = {}
publish_pages = {}


def _publish_target(publish_id, batch_id):
    with get_session() as session:
        if batch_id is None:
            task = session.get(PublishTask, publish_id)
            if not task or task.archived:
                return None
        else:
            # 账号轮转、风控暂缓会改变实际执行顺序，不能按提交回执逐个等待。
            task = session.exec(select(
                PublishTask.id, PublishTask.platform, PublishTask.status, PublishTask.blocked_reason,
            ).where(
                PublishTask.batch_id == batch_id, PublishTask.archived.is_(False),
            ).order_by(
                (PublishTask.status == "publishing").desc(),
                (PublishTask.status == "pending").desc(), PublishTask.id,
            ).limit(1)).first()
            if not task:
                return None
        if task.status == "pending":
            message = task.blocked_reason or "任务正在排队，执行时将自动显示进度…"
        elif task.status == "publishing":
            message = runtime.engine.get_publish_stage(task.id) or "后台正在执行，等待平台页面或回执…"
        else:
            message = ""
        return task.platform, task.id, message


async def login_view(socket: WebSocket, task_id: str = "", account_id: int | None = None,
                     publish_id: int | None = None, batch_id: int | None = None):
    if sum((bool(task_id), account_id is not None, publish_id is not None, batch_id is not None)) != 1:
        await socket.close(code=1008)
        return
    lease = runtime.open_browsers.get(account_id) if account_id is not None else None
    publishing = publish_id is not None or batch_id is not None
    if publishing:
        target = _publish_target(publish_id, batch_id)
        platform = target[0] if target else None
    elif account_id is not None:
        platform = lease.platform if lease and lease.active else None
    else:
        platform = runtime.login_tasks.get(task_id, {}).get("platform")
    if platform not in PLATFORM_HOSTS:
        await socket.close(code=1008)
        return

    await socket.accept()
    pressed = None
    page = None
    current_id = None
    capture_failures = 0
    last_stage = None
    try:
        while True:
            event = await asyncio.wait_for(socket.receive_json(), 20)
            kind = event["type"]
            if publishing:
                # 只有排队、等待页面和切换任务时读库，连续截帧只访问内存。
                released = page is not None and publish_pages.get(current_id) is not page
                if released and batch_id is None:
                    await socket.close()
                    return
                if page is None or page.is_closed() or released:
                    if kind != "frame":
                        continue
                    if current_id is not None:
                        target = _publish_target(publish_id, batch_id)
                    if not target or not target[2]:
                        await socket.close()
                        return
                    platform, current_id, message = target
                    page = publish_pages.get(current_id)
                    if not page or page.is_closed() or page.url == "about:blank":
                        page = None
                        await socket.send_text(f"任务 #{current_id} · {message}" if batch_id is not None else message)
                        continue
                    last_stage = None
                # 切换账号后丢弃上一幅画面产生的输入。
                if batch_id is not None and kind != "frame" and event.get("publish_id") != current_id:
                    continue
            elif lease:
                if (runtime.open_browsers.get(account_id) is not lease or not lease.active
                        or not lease.page or lease.page.is_closed()):
                    await socket.close()
                    return
                page = lease.page
            else:
                if runtime.login_tasks.get(task_id, {}).get("status") not in {"opening", "waiting", "verification"}:
                    await socket.close()
                    return
                page = pages.get(task_id)
                if not page or page.is_closed() or page.url == "about:blank":
                    if kind == "frame":
                        await socket.send_text("正在加载登录页面…")
                    continue
            if not platform_url_allowed(platform, page.url, remote=True):
                await socket.close(code=1008)
                return
            if kind == "frame":
                # 客户端绘制完再请求下一帧，慢网络不会积压画面。
                try:
                    frame = await page.screenshot(type="jpeg", quality=82, scale="css", timeout=5000)
                except Exception:
                    capture_failures += 1
                    if capture_failures >= 5:
                        raise
                    await socket.send_text("正在等待平台页面显示…")
                    continue
                capture_failures = 0
                if not platform_url_allowed(platform, page.url, remote=True):
                    await socket.close(code=1008)
                    return
                if publishing:
                    if publish_pages.get(current_id) is not page:
                        await socket.send_text("正在更新发布进度…")
                        continue
                    stage = runtime.engine.get_publish_stage(current_id)
                    if stage != last_stage:
                        info = {"stage": stage}
                        if batch_id is not None:
                            info["publish_id"] = current_id
                        await socket.send_json(info)
                        last_stage = stage
                elif lease:
                    if runtime.open_browsers.get(account_id) is not lease or not lease.active:
                        await socket.close()
                        return
                elif pages.get(task_id) is not page:
                    await socket.send_text("正在更新登录页面…")
                    continue
                await socket.send_bytes(frame)
            elif kind in {"down", "move", "up"}:
                await page.mouse.move(float(event["x"]), float(event["y"]))
                if kind == "down":
                    await page.mouse.down()
                    pressed = page
                elif kind == "up":
                    await page.mouse.up()
                    pressed = None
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
        if pressed and not pressed.is_closed():
            with suppress(Exception):
                await pressed.mouse.up()
