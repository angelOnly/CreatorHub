"""从网页入口经过工作区套接字验证扫码画面和输入隔离。"""
import asyncio
import os
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine
from starlette.websockets import WebSocketDisconnect

from app import runtime
from app.main import create_app
from app.models import PublishTask
from app.services.login_view import login_view, pages, publish_pages
from app.studio_workers import Workspaces, serve_request
from app.workspace_app import create_workspace_app


class LoginViewTest(TestCase):
    def test_workspace_view(self):
        app = create_app()
        workspace = create_workspace_app(member=True)
        workers = app.state.workspaces = Workspaces(".")
        app.state.users = Mock()
        app.state.users.identify.return_value = {"id": 2}
        async def forward(uid, message):
            self.assertEqual(uid, 2)
            asyncio.create_task(serve_request(workspace, message[1].dup()))
        workers.send = AsyncMock(side_effect=forward)
        page = Mock(url="https://www.douyin.com/")
        page.is_closed.return_value = False
        page.screenshot = AsyncMock(return_value=b"frame")
        page.mouse = AsyncMock()
        task = {"status": "waiting", "platform": "douyin"}
        url = "ws://studio.test/api/login/browser/view?task_id=mine"
        headers = {"origin": "https://studio.test"}
        with patch.dict(os.environ, CREATORHUB_TRUSTED_PROXY="testclient",
                        CREATORHUB_PUBLIC_URL="https://studio.test"), patch.dict(
                            runtime.login_tasks, mine=task), patch.dict(pages, mine=page):
            client = TestClient(app)
            with self.assertRaises(WebSocketDisconnect):
                with client.websocket_connect(url, headers={"origin": "https://other.test"}):
                    pass
            with self.assertRaises(WebSocketDisconnect):
                with client.websocket_connect(url + "other", headers=headers):
                    pass
            with client.websocket_connect(url, headers=headers) as ws:
                ws.send_json({"type": "down", "x": 50, "y": 100})
                ws.send_json({"type": "frame"})
                self.assertEqual(ws.receive_bytes(), b"frame")
                page.mouse.move.assert_awaited_once_with(50, 100)
                workers.send.assert_awaited()
                task["status"] = "confirmed"
                ws.send_json({"type": "frame"})
                self.assertEqual(ws.receive()["type"], "websocket.close")
            account_url = url.split("?")[0] + "?account_id=7"
            publish_url = url.split("?")[0] + "?publish_id=21"
            publish = Mock(id=21, platform="douyin", status="pending", archived=False, blocked_reason="")
            with patch("app.services.login_view.get_session") as session, patch.dict(publish_pages, {}), \
                    patch.object(runtime, "engine", Mock(get_publish_stage=Mock(return_value="正在上传"))):
                session.return_value.__enter__.return_value.get.return_value = publish
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(publish_url + "&account_id=7", headers=headers):
                        pass
                with client.websocket_connect(publish_url, headers=headers) as ws:
                    ws.send_json({"type":"frame"})
                    self.assertIn("排队", ws.receive_text())
                    publish.status = "publishing"
                    publish_pages[21] = page
                    ws.send_json({"type":"frame"})
                    self.assertEqual(ws.receive_json(), {"stage": "正在上传"})
                    self.assertEqual(ws.receive_bytes(), b"frame")
                # 关窗不触碰发布页，重新连接仍能操作同一任务。
                with client.websocket_connect(publish_url, headers=headers) as ws:
                    ws.send_json({"type":"frame"})
                    self.assertEqual(ws.receive_json(), {"stage": "正在上传"})
                    self.assertEqual(ws.receive_bytes(), b"frame")
                    page.keyboard = AsyncMock()
                    ws.send_json({"type":"key","value":"Tab"})
                    ws.send_json({"type":"frame"})
                    self.assertEqual(ws.receive_bytes(), b"frame")
                    page.keyboard.press.assert_awaited_once_with("Tab")
                    del publish_pages[21]
                    ws.send_json({"type":"frame"})
                    self.assertEqual(ws.receive()["type"], "websocket.close")
            # B 站登录允许认证页，跨到其他平台时不再转发图片或输入。
            task.update(platform="bilibili", status="waiting")
            page.url = "https://passport.bilibili.com/login"
            with client.websocket_connect(url, headers=headers) as ws:
                ws.send_json({"type": "frame"})
                self.assertEqual(ws.receive_bytes(), b"frame")
                page.url = "https://www.douyin.com/"
                ws.send_json({"type": "frame"})
                self.assertEqual(ws.receive()["code"], 1008)
            page.url = "https://www.bilibili.com/"
            lease = Mock(platform="bilibili", active=True, page=page)
            with patch.dict(runtime.open_browsers, {7: lease}):
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(account_url + "8", headers=headers):
                        pass
                with client.websocket_connect(account_url, headers=headers) as ws:
                    page.screenshot.side_effect = [TimeoutError(), b"frame"]
                    ws.send_json({"type": "frame"})
                    self.assertIn("等待", ws.receive_text())
                    ws.send_json({"type": "frame"})
                    self.assertEqual(ws.receive_bytes(), b"frame")
                    # 账号窗口被替换后，旧连接不能接管新页面。
                    runtime.open_browsers[7] = Mock()
                    ws.send_json({"type": "frame"})
                    self.assertEqual(ws.receive()["type"], "websocket.close")

    def test_batch_follows_active_account_and_discards_old_input(self):
        db = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        self.addCleanup(db.dispose)
        PublishTask.__table__.create(db)
        with Session(db) as session:
            session.add_all([
                PublishTask(id=1, batch_id=9, platform="douyin", status="publishing"),
                PublishTask(id=2, batch_id=8, platform="bilibili", status="pending", blocked_reason="暂缓"),
                PublishTask(id=3, batch_id=8, platform="douyin", status="publishing"),
            ])
            session.commit()

        def platform_page(host):
            page = Mock(url="https://" + host + "/")
            page.is_closed.return_value = False
            page.screenshot = AsyncMock(return_value=host.encode())
            page.keyboard = AsyncMock()
            return page

        app = FastAPI()
        app.add_api_websocket_route("/view", login_view)
        douyin, bili = platform_page("creator.douyin.com"), platform_page("member.bilibili.com")
        with patch("app.services.login_view.get_session", lambda: Session(db)), \
                patch.object(runtime, "engine", Mock(get_publish_stage=Mock(return_value="验证中"))), \
                patch.dict(publish_pages, {1: douyin, 3: douyin}), \
                TestClient(app).websocket_connect("/view?batch_id=8") as ws:
            ws.send_json({"type": "frame"})
            self.assertEqual(ws.receive_json()["publish_id"], 3)
            self.assertEqual(ws.receive_bytes(), b"creator.douyin.com")
            del publish_pages[3]
            with Session(db) as session:
                session.get(PublishTask, 3).status = "done"
                session.get(PublishTask, 2).status = "publishing"
                session.commit()
            publish_pages[2] = bili
            ws.send_json({"type": "frame"})
            self.assertEqual(ws.receive_json()["publish_id"], 2)
            self.assertEqual(ws.receive_bytes(), b"member.bilibili.com")
            for task_id in (3, 2):
                ws.send_json({"type": "key", "value": "Tab", "publish_id": task_id})
            ws.send_json({"type": "frame"})
            self.assertEqual(ws.receive_bytes(), b"member.bilibili.com")
            bili.keyboard.press.assert_awaited_once_with("Tab")
            del publish_pages[2]
            with Session(db) as session:
                session.get(PublishTask, 2).status = "done"
                session.commit()
            ws.send_json({"type": "frame"})
            self.assertEqual(ws.receive()["type"], "websocket.close")
