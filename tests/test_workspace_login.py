"""从正式 ASGI 入口验证两个工作区，全部数据写入临时目录。"""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from app.main import create_app


class WorkspaceLoginTest(IsolatedAsyncioTestCase):
    async def completed(self, client, path):
        for _ in range(250):
            state = (await client.get(path)).json()
            if state["status"] not in ("queued", "running"):
                self.assertEqual(state["status"], "completed", state)
                return state
            await asyncio.sleep(.1)
        self.fail("后台任务未完成")

    async def test_owner_member_inbox_and_media(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = Path.cwd()
            os.chdir(root)
            self.addCleanup(os.chdir, old)
            try:
                with patch.dict(os.environ, {"CREATORHUB_CONFIG_PATH": str(root / "config.yaml"),
                                             "CREATORHUB_ADMIN_TOKEN": "",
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
                # 设置在浏览器进程保存，Web 进程紧接着读取也必须得到同一份值。
                for path, section, field in [
                    ("/api/settings/engine", "values", "download_timeout_seconds"),
                    ("/api/risk-control/config", "schedule", "quiet_hours_enabled"),
                ]:
                    old = (await owner.get(path)).json()[section][field]
                    value = (540 if old != 540 else 400) if section == "values" else not old
                    patch_body = {field:value}
                    if section == "schedule":
                        patch_body = {"schedule":patch_body, "risk_control":{}}
                    saved = await owner.put(path, json=patch_body)
                    self.assertEqual(saved.status_code, 200, saved.text)
                    self.assertEqual((await owner.get(path)).json()[section][field], value)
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
                    self.assertEqual(uploaded.json()["added"], 1)
                # 暂停该临时工作区内的两个真实后台进程，普通读取和提交仍应可用。
                import psutil
                web = app.state.workspaces.workers[1][0]
                children = psutil.Process(web.pid).children()
                self.assertEqual(len(children), 2)
                paused = []
                try:
                    for child in children:
                        child.suspend()
                        paused.append(child)
                    urls = ("/api/drafts", "/api/publish", "/api/contents?paginate=true&page_size=6",
                            "/api/research/materials", "/api/topic-runs", "/api/studio/collect",
                            "/api/me/positioning", "/api/accounts", "/api/monitors", "/api/jobs")
                    replies = await asyncio.wait_for(asyncio.gather(*(owner.get(u) for u in urls)), 3)
                    self.assertEqual([r.status_code for r in replies], [200] * len(urls))
                    # 浏览器进程被挂起时，导入仍须落库并立即可查。
                    imported = await asyncio.wait_for(owner.post("/api/studio/sources-import",
                        files={"file": ("sample.yml", source)}), 2)
                    self.assertEqual(imported.json(), {"added":0,"updated":1})
                    tid = next(r["id"] for r in (await owner.get("/api/monitors")).json() if r["alias"] == "fixture")
                    async def enqueue():
                        reply = await asyncio.wait_for(owner.put(f"/api/monitors/{tid}", json={"alias":"已恢复"}), 2)
                        self.assertEqual(reply.status_code, 202)
                        return "/api/jobs/" + reply.json()["job_id"]
                    pending = await enqueue()
                    self.assertEqual((await member.get(pending)).status_code, 404)
                    revoke = await enqueue()
                    self.assertEqual((await owner.post(revoke+"/cancel")).json()["status"], "canceled")
                    self.assertEqual((await owner.get(pending)).json()["status"], "queued")
                    # 两个 Worker 都被中断，Web 进程应独立恢复它们，且不会执行撤回的任务。
                    for child in children:
                        child.kill()
                    paused.clear()
                finally:
                    for child in paused:
                        if child.is_running():
                            child.resume()
                await self.completed(owner, pending)
                self.assertEqual((await owner.get(revoke)).json()["status"], "canceled")
                mine = (await member.get("/api/monitors")).json()
                member_id = mine[0]["id"]
                updated = await member.put(f"/api/monitors/{member_id}", json={"alias":"新昵称"})
                self.assertEqual(updated.status_code, 202, updated.text)
                await self.completed(member, "/api/jobs/" + updated.json()["job_id"])
                self.assertEqual((await member.get("/api/monitors")).json()[0]["alias"], "新昵称")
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
                self.assertEqual((await member.delete("/api/accounts/1", headers=read_headers)).status_code, 403)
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
                    if client is owner:
                        # 验证内容进程能独立复制本地附件，不触发真实平台。
                        upload = await owner.post(detail + "/assets", files={"files": ("test.mp4", b"video data")})
                        self.assertEqual(upload.status_code, 202, upload.text)
                        asset = await self.completed(owner, "/api/jobs/" + upload.json()["job_id"])
                        self.assertEqual((await owner.get(asset["result"]["items"][0]["url"])).content, b"video data")
                        copied = await owner.post(detail + "/copy")
                        self.assertEqual(copied.status_code, 202, copied.text)
                        copy = await self.completed(owner, "/api/jobs/" + copied.json()["job_id"])
                        self.assertNotEqual(copy["result"]["id"], item)
                        self.assertEqual((await owner.get(copy["result"]["video_url"])).content, b"fixture")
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
                await self.check_account_deletion(root, owner, member)
                session = member.cookies.get("creatorhub_session")
                await member.post("/api/auth/logout")
                self.assertEqual((await member.get("/api/accounts",headers={
                    "Cookie":"creatorhub_session=" + session})).status_code,401)

    async def check_account_deletion(self, root, owner, member):
        from datetime import datetime, timedelta
        from app.db import connect_db, get_session
        from app.models import DouyinAccount, MonitorTarget, PublishTask

        # 两个工作区都有编号 1 的平台账号，只删除成员自己的账号。
        engine = connect_db(str(root / "data/workspaces/2/data/creatorhub.db"))
        with get_session() as db:
            db.add(DouyinAccount(id=1, nickname="成员的测试号", status="invalid"))
            db.add(MonitorTarget(account_id=1, sec_uid="fixture", last_scan_at=datetime.utcnow()))
            db.add(MonitorTarget(account_id=1, sec_uid="paused", enabled=False))
            db.add(PublishTask(account_id=1, scheduled_at=datetime.utcnow() + timedelta(days=1)))
            db.add(PublishTask(account_id=1, status="done"))
            db.commit()
        engine.dispose()

        result = await member.delete("/api/accounts/1")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["canceled_tasks"], 1)
        self.assertEqual(result.json()["disabled_monitors"], 1)
        self.assertEqual((await member.get("/api/accounts")).json(), [])
        self.assertEqual((await owner.get("/api/accounts")).json()[0]["nickname"], "主账号的测试发布号")
        sources = (await member.get("/api/monitors")).json()
        self.assertEqual([(s["enabled"], s["account_id"]) for s in sources], [(False, None)] * 2)
        self.assertEqual([s["rebind_required"] for s in sources], [True, False])
        tasks = (await member.get("/api/publish")).json()
        self.assertCountEqual([row["status"] for row in tasks], ["canceled", "done"])
