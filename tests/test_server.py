import http.client
import json
import os
import threading
import unittest

import fakes
from moto import mock_aws

import api
import server
import store

WEB = os.path.join(fakes.ROOT, "web")


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.aws = fakes.FakeAWS()
        fakes.install(self.aws)
        fakes.seed()
        api.invalidate()
        api._session.update(connected=True, mode="local", checks=[])
        self.server = server.make_server(("127.0.0.1", 0), server.Token(fixed="secret"), WEB)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        fakes.uninstall()
        self.mock.stop()

    def request(self, method, path, body=None, headers=None, port=None):
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=20)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    def api(self, method, path, body=None, token="secret"):
        headers = {"x-gpu-token": token, "x-gpu-actor": "%E5%B0%8F%E7%8E%8B"}
        return self.request(method, "/api/" + path, body=json.dumps(body) if body is not None else None, headers=headers)

    def test_static_files_and_security_headers(self):
        for path, kind in (("/", "text/html"), ("/app.js", "text/javascript"), ("/app.css", "text/css")):
            resp, data = self.request("GET", path)
            self.assertEqual(resp.status, 200, path)
            self.assertIn(kind, resp.getheader("Content-Type"))
            self.assertIn("script-src 'self'", resp.getheader("Content-Security-Policy"))
        for path in ("/index.html", "/../server.py", "/api.py", "/web/app.js"):
            self.assertEqual(self.request("GET", path)[0].status, 404, path)

    def test_token_and_actor(self):
        self.assertEqual(self.api("GET", "summary", token="nope")[0].status, 401)
        resp, data = self.api("POST", "requests", {"owner": "alice", "items": {fakes.E: 1}})
        self.assertEqual(resp.status, 201, data)
        self.assertEqual(store.audit_list()[0]["actor"], "小王")

    def test_bad_bodies(self):
        self.assertEqual(self.request("POST", "/api/requests", headers={"Content-Length": str(server.MAX_BODY + 1)})[0].status, 413)
        self.assertEqual(self.request("POST", "/api/requests", body="{x", headers={"x-gpu-token": "secret"})[0].status, 400)
        self.assertEqual(self.request("POST", "/api/requests", body="[1]", headers={"x-gpu-token": "secret"})[0].status, 400)

    def test_concurrent_requests_are_served(self):
        results = []

        def hit():
            results.append(self.api("GET", "overview")[0].status)

        threads = [threading.Thread(target=hit) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, [200] * 12)

    def test_host_check_blocks_rebinding(self):
        guarded = server.make_server(("127.0.0.1", 0), server.Token(fixed="k"), WEB, hosts={"127.0.0.1:1"})
        thread = threading.Thread(target=guarded.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertEqual(self.request("GET", "/", port=guarded.server_address[1])[0].status, 421)
        finally:
            guarded.shutdown()
            guarded.server_close()

    def test_session_connects_with_checks(self):
        api._session.update(connected=False)
        resp, data = self.api("GET", "summary")
        self.assertEqual(resp.status, 409)
        resp, data = self.api("POST", "session", {})
        view = json.loads(data)
        self.assertEqual(resp.status, 200)
        self.assertTrue(view["connected"], view)
        self.assertEqual([c["name"] for c in view["checks"]],
                         ["凭证", "操作员角色", "状态表", "EC2 操作角色", "自动调度", "区域部署"])
        self.assertTrue(all(c["ok"] for c in view["checks"]), view["checks"])


if __name__ == "__main__":
    unittest.main()
