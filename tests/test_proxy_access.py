"""验证本机和 NAS 反向代理访问工作台的边界。"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from app.local_access import LocalAccessMiddleware


class ProxyAccessTest(IsolatedAsyncioTestCase):
    async def test_domain_login_with_isolated_database(self):
        from app.main import create_app

        with TemporaryDirectory() as tmp:
            previous = Path.cwd()
            os.chdir(tmp)
            try:
                with patch.dict(os.environ, {
                    "CREATORHUB_CONFIG_PATH": str(Path(tmp) / "config.yaml"),
                    "CREATORHUB_LOG_DIR": str(Path(tmp) / "logs"),
                    "CREATORHUB_PUBLIC_URL": "https://creator-hub.xiaolicloud.cn:18443",
                    "CREATORHUB_TRUSTED_PROXY": "172.22.0.2",
                }):
                    app = create_app()
                    transport = httpx.ASGITransport(app=app, client=("172.22.0.2", 1234))
                    async with app.router.lifespan_context(app):
                        async with httpx.AsyncClient(
                            transport=transport,
                            base_url="http://creator-hub.xiaolicloud.cn",
                            headers={"origin": "https://creator-hub.xiaolicloud.cn:18443"},
                        ) as client:
                            login = {"name": "测试用户", "password": "test-password"}
                            self.assertEqual((await client.post("/api/auth/setup", json=login)).status_code, 200)
                            self.assertIsNotNone((await client.get("/api/auth/me")).json()["user"])
                            self.assertEqual((await client.post("/api/auth/logout")).status_code, 204)
                            self.assertEqual((await client.post("/api/auth/login", json=login)).status_code, 200)
            finally:
                os.chdir(previous)

    async def test_domain_proxy_and_local_requests(self):
        with patch.dict(os.environ, {
            "CREATORHUB_PUBLIC_URL": "https://creator-hub.xiaolicloud.cn:18443",
            "CREATORHUB_TRUSTED_PROXY": "172.22.0.2",
        }):
            app = FastAPI()
            app.add_middleware(LocalAccessMiddleware)

            @app.post("/api/check")
            async def check():
                return {"ok": True}

            async def request(peer, host, origin):
                transport = httpx.ASGITransport(app=app, client=(peer, 1234))
                async with httpx.AsyncClient(transport=transport, base_url="http://" + host) as client:
                    return await client.post("/api/check", headers={"origin": origin})

            domain = "creator-hub.xiaolicloud.cn"
            origin = "https://" + domain + ":18443"
            self.assertEqual((await request("172.22.0.2", domain, origin)).status_code, 200)
            self.assertEqual((await request("172.22.0.2", domain, "https://other.example")).status_code, 403)
            self.assertEqual((await request("172.22.0.3", domain, origin)).status_code, 403)
            self.assertEqual((await request("172.22.0.2", "other.example", origin)).status_code, 403)
            self.assertEqual((await request("127.0.0.1", "127.0.0.1:18766", "http://127.0.0.1:18766")).status_code, 200)
