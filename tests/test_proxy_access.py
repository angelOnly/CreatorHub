"""验证本机和 NAS 反向代理访问工作台的边界。"""
import os
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from app.local_access import LocalAccessMiddleware


class ProxyAccessTest(IsolatedAsyncioTestCase):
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
