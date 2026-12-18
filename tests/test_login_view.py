"""从网页入口经过工作区套接字验证扫码画面和输入隔离。"""
import asyncio
import os
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import runtime
from app.main import create_app
from app.services.login_view import pages, publish_pages
from app.studio_workers import Workspaces, serve_request
from app.workspace_app import create_workspace_app


class LoginViewTest(TestCase):
    def test_workspace_view(self):
        app = create_app()
        workspace = create_workspace_app(member=True)
        workers = app.state.workspaces = Workspaces(".")
        app.state.users = Mock()
        app.state.users.identify.return_value = {"id": 2}
        control = Mock()
        control.send.side_effect = lambda msg: asyncio.create_task(serve_request(workspace, msg[0].dup()))
        workers.worker = AsyncMock(return_value=control)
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
                workers.worker.assert_awaited_with(2)
                task["status"] = "confirmed"
                ws.send_json({"type": "frame"})
                self.assertEqual(ws.receive()["type"], "websocket.close")
            account_url = url.split("?")[0] + "?account_id=7"
            publish_url = url.split("?")[0] + "?publish_id=21"
            publish = Mock(platform="douyin", status="pending", archived=False, blocked_reason="")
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
                    self.assertEqual(ws.receive_bytes(), b"frame")
                # 关窗不触碰发布页，重新连接仍能操作同一任务。
                with client.websocket_connect(publish_url, headers=headers) as ws:
                    ws.send_json({"type":"frame"})
                    self.assertEqual(ws.receive_bytes(), b"frame")
                    page.keyboard = AsyncMock()
                    ws.send_json({"type":"key","value":"Tab"})
                    ws.send_json({"type":"frame"})
                    self.assertEqual(ws.receive_bytes(), b"frame")
                    page.keyboard.press.assert_awaited_once_with("Tab")
                    del publish_pages[21]
                    ws.send_json({"type":"frame"})
                    self.assertEqual(ws.receive()["type"], "websocket.close")
            lease = Mock(platform="douyin", active=True, page=page)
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
