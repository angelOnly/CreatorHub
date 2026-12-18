"""真实来稿路由与独立数据库，进程内完成，不访问工作台。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import runtime
from app.api import studio_drafts
from app.db import init_db
from scripts.send_draft import send_video


class DraftTest(TestCase):
    @patch.dict("os.environ", {"CREATORHUB_API_KEY": "test-only", "CREATORHUB_URL": "https://nas.test"})
    def test_video_and_cover(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            video, cover = root / "试片.mp4", root / "封面.png"
            video.write_bytes(b"video")
            cover.write_bytes(b"cover")
            db = str(root / "test.db")
            engine = init_db(db)
            app = FastAPI()
            app.include_router(studio_drafts.router)
            try:
                with patch.object(runtime.cfg, "db_path", db), patch(
                    "scripts.send_draft.httpx.Client", side_effect=lambda **kw: TestClient(app, base_url=kw["base_url"])
                ):
                    simple = send_video(video)
                    self.assertIsNone(simple["cover_url"])
                    self.assertTrue(simple["preview_url"].startswith("https://nas.test/"))
                    self.assertEqual(simple["id"], send_video(video)["id"])
                    args = dict(cover=cover, caption="这是一条简介", topics=["测试", "试片"])
                    result = send_video(video, **args)
                    self.assertEqual(result["id"], send_video(video, **args)["id"])
                    self.assertNotEqual(result["id"], simple["id"])
                    with TestClient(app) as client:
                        self.assertEqual(client.get(result["cover_url"]).content, b"cover")
                        self.assertEqual(client.get(result["video_url"]).content, b"video")
                        info = client.get("/api/drafts/" + result["id"]).json()["content"]
                        self.assertEqual(info["topics"], args["topics"])
                        self.assertEqual(info["body"], args["caption"])
                    cover.write_bytes(b"changed")
                    self.assertNotEqual(result["id"], send_video(video, **args)["id"])
            finally:
                engine.dispose()
