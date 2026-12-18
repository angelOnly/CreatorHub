"""从正式 ASGI 入口验证两个工作区，全部数据写入临时目录。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from app.main import create_app


class WorkspaceLoginTest(IsolatedAsyncioTestCase):
    async def test_owner_member_inbox_and_media(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = Path.cwd()
            os.chdir(root)
            self.addCleanup(os.chdir, old)
            try:
                with patch.dict(os.environ, {"CREATORHUB_CONFIG_PATH": str(root / "config.yaml"),
                                             "CREATORHUB_LOG_DIR": str(root / "logs")}):
                    await self.check_workspaces(root)
            finally:
                os.chdir(old)

    async def check_workspaces(self, root):
        from app.db import init_db, get_session
        from app.models import DouyinAccount, MonitorTarget, PublishTask
        (root / "data").mkdir()
        engine = init_db(str(root / "data/creatorhub.db"))
        with get_session() as db:
            db.add(DouyinAccount(nickname="主账号的测试发布号", status="invalid"))
            db.add(MonitorTarget(sec_uid="fixture-user", enabled=False))
            db.add(PublishTask(title="旧发布记录", status="done"))
            db.commit()
        engine.dispose()

        app = create_app()
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 32000))
            args = {"transport": transport, "base_url": "http://127.0.0.1:18766"}
            async with httpx.AsyncClient(**args) as owner, httpx.AsyncClient(**args) as member:
                self.assertEqual((await owner.get("/api/accounts")).status_code, 401)
                first = {"name": "主账号", "password": "123456"}
                second = {"name": "成员", "password": "member-test-only"}
                self.assertEqual((await owner.post("/api/auth/setup", json=first)).status_code, 200)
                self.assertEqual((await member.post("/api/auth/setup", json=second)).status_code, 409)
                self.assertEqual((await owner.post("/api/auth/users", json=second)).status_code, 201)
                self.assertEqual((await member.post("/api/auth/login", json=second)).status_code, 200)
                self.assertEqual((await member.post("/api/auth/users", json=first)).status_code, 403)
                for url in ("/api/accounts", "/api/monitors", "/api/publish"):
                    a, b = await owner.get(url), await member.get(url)
                    self.assertEqual((a.status_code,b.status_code), (200,200), url)
                    self.assertEqual(len(a.json()), 1, url)
                    self.assertEqual(b.json(), [], url)
                # 两人订阅同一公开博主，即使操作时间重合也各自维护。
                source = b"sources: [{platform: douyin, author: fixture, home: '123456789', enabled: false}]"
                for client in (owner, member):
                    uploaded = await client.post("/api/studio/sources-import",
                                                 files={"file": ("sample.yml", source)})
                    self.assertEqual(uploaded.status_code, 200, uploaded.text)
                mine = (await member.get("/api/monitors")).json()
                member_id = mine[0]["id"]
                self.assertEqual((await member.delete(f"/api/monitors/{member_id}")).status_code, 200)
                self.assertEqual(len((await owner.get("/api/monitors")).json()), 2)
                self.assertEqual((await member.get("/api/monitors")).json(), [])
                keys = "/api/auth/api-key"
                self.assertIsNone((await member.get(keys)).json()["suffix"])
                member_key = (await member.post(keys)).json()["key"]
                self.assertEqual((await member.post(keys)).status_code, 409)
                self.assertEqual((await member.get(keys)).json(), {"suffix": member_key[-4:]})
                read_headers = {"Authorization": "Bearer " + member_key}
                self.assertEqual((await member.get("/api/agent/tools")).status_code, 403)
                tools = await member.get("/api/agent/tools", headers=read_headers)
                self.assertEqual(tools.status_code, 200, tools.text)
                self.assertIn("list_accounts", {item["name"] for item in tools.json()})
                query = await member.post("/api/agent/tools/list_accounts", headers=read_headers, json={})
                self.assertEqual(query.status_code, 200, query.text)
                self.assertNotIn("主账号的测试发布号", query.text)
                self.assertEqual((await member.post("/api/agent/tools/publish", headers=read_headers)).status_code, 403)
                manifest = {"request_id":"same", "content":{"type":"video","title":"测试",
                                                           "media":[{"filename":"sample.mp4"}]}}
                first_id = None
                for client in (owner, member):
                    token = member_key if client is member else (await client.post(keys)).json()["key"]
                    headers = {"Authorization": "Bearer " + token}
                    if client is member:
                        manifest["targets"] = [{"platform":"douyin","account_id":1}]
                        invalid = await client.post("/api/inbox",headers=headers,
                            data={"manifest":json.dumps(manifest)},files={"files":("sample.mp4", b"fixture")})
                        self.assertEqual(invalid.status_code, 422)
                        del manifest["targets"]
                    for retry in range(2):
                        result = await client.post("/api/inbox", headers=headers,
                            data={"manifest":json.dumps(manifest)},files={"files":("sample.mp4", b"fixture")})
                        self.assertEqual(result.status_code, 200, result.text)
                        if retry:
                            self.assertEqual(result.json()["id"], item)
                        item = result.json()["id"]
                    detail = "/api/drafts/" + item
                    media = (await client.get(detail,headers=headers)).json()["video_url"]
                    self.assertEqual((await client.get(media)).content, b"fixture")
                    other = member if client is owner else owner
                    self.assertEqual((await other.get(detail)).status_code, 404)
                    self.assertEqual((await other.get(media)).status_code, 404)
                    self.assertEqual((await other.post(detail + "/publish", headers={"Idempotency-Key":"foreign-draft-submit"}, json={
                        "version":1,"plan_hash":"a" * 64})).status_code, 404)
                    self.assertEqual((await client.post(detail+"/publish",headers=headers)).status_code,403)
                    rotated = (await client.put(keys)).json()["key"]
                    new_headers = {"Authorization": "Bearer " + rotated}
                    self.assertEqual((await client.get(detail, headers=new_headers)).status_code, 200)
                    self.assertEqual((await client.get("/api/agent/tools", headers=headers)).status_code, 401)
                    self.assertEqual((await client.delete(keys)).json(), {"suffix": None})
                    self.assertEqual((await client.get(detail, headers=new_headers)).status_code, 401)
                    self.assertEqual((await client.get(detail,headers=headers)).status_code,401)
                    if first_id is None:
                        first_id = item
                    else:
                        self.assertNotEqual(first_id,item)
                # 成员能管理自己的列表，跨工作区的草稿编号不会命中。
                removed = await member.post("/api/drafts/batch-delete", json={"ids":[first_id, item]})
                self.assertEqual(removed.json()["deleted"], 1)
                self.assertEqual((await owner.get("/api/drafts/" + first_id)).status_code, 200)
                self.assertEqual((await member.get(detail)).status_code, 404)
                self.assertEqual((await member.post("/api/contents/batch-delete", json={"ids":[1]})).status_code, 200)
                session = member.cookies.get("creatorhub_session")
                await member.post("/api/auth/logout")
                self.assertEqual((await member.get("/api/accounts",headers={
                    "Cookie":"creatorhub_session=" + session})).status_code,401)
