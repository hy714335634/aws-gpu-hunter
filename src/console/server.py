#!/usr/bin/env python3
"""控制台服务：页面和接口由同一个进程提供。测试时跑在本机，正式用时跑在一台 EC2 上。
关掉它不影响申请和通知，那部分在 AWS 里运行。

本机模式（默认）：启动时打印带一次性密钥的地址；页面里可以选 AWS profile。
云上模式（GPU_HUNTER_MODE=cloud）：用实例角色，访问令牌取自 SSM /gpu-hunter-<部署 ID>/api-token。
"""
import argparse
import gzip
import hmac
import json
import logging
import os
import secrets
import sys
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
for extra in (HERE, os.path.join(HERE, "..", "common")):  # 仓库里运行时公共模块在 src/common
    if extra not in sys.path:
        sys.path.append(extra)

import api  # noqa: E402
import awsx  # noqa: E402
import deployment  # noqa: E402

MAX_BODY = 256 * 1024
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8")}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
STATE_FILE = os.path.expanduser("~/.gpu-hunter-console.json")
log = logging.getLogger("server")


def web_dir():
    for path in (os.path.join(HERE, "web"), os.path.join(HERE, "..", "..", "web")):
        if os.path.isfile(os.path.join(path, "index.html")):
            return path
    raise SystemExit("找不到 web/index.html")


class Token:
    """本机模式是启动时生成的密钥；云上模式读 SSM，缓存 5 分钟。"""

    def __init__(self, fixed=None, parameter=None):
        self.fixed, self.parameter, self.value, self.at = fixed, parameter, fixed, 0

    def get(self):
        if not self.fixed and time.time() - self.at > 300:
            ssm = awsx.client("ssm", awsx.TABLE_REGION)
            self.value = ssm.get_parameter(Name=self.parameter, WithDecryption=True)["Parameter"]["Value"]
            self.at = time.time()
        return self.value

    def matches(self, given):
        return hmac.compare_digest((given or "").encode(), self.get().encode())


class PooledServer(HTTPServer):
    """固定大小的线程池：AWS 会话按线程缓存，线程要能复用。"""

    daemon_threads = True

    def __init__(self, address, handler, workers=16):
        # 端口被占用时 super().__init__ 会调 server_close，线程池要先建好
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="http")
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        self.pool.submit(self._work, request, client_address)

    def _work(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:  # noqa: BLE001
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def server_close(self):
        super().server_close()
        self.pool.shutdown(wait=False, cancel_futures=True)


def make_server(address, token, static_dir, hosts=None, workers=16):
    """hosts 非空时校验 Host 头，挡住 DNS 重绑定。"""

    class Handler(BaseHTTPRequestHandler):
        server_version = "gpu-hunter"
        sys_version = ""
        timeout = 30

        def _send(self, status, body, content_type, extra=None):
            packed = len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or "")
            if packed:   # 控制台装在 EC2 上时经 SSM 或堡垒机访问，带宽有限
                body = gzip.compress(body, 5)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if packed:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP)
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status, value):
            self._send(status, api.dumps(value).encode(), "application/json; charset=utf-8")

        def _handle(self):
            if hosts and self.headers.get("Host", "") not in hosts:
                return self._json(421, {"error": "Host 不被接受，用启动时打印的地址访问"})
            url = urlsplit(self.path)
            if url.path in STATIC and self.command in ("GET", "HEAD"):
                name, content_type = STATIC[url.path]
                with open(os.path.join(static_dir, name), "rb") as f:
                    return self._send(200, f.read(), content_type)
            if not url.path.startswith("/api/"):
                return self._json(404, {"error": "没有这个页面"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY:
                self.close_connection = True
                return self._json(413, {"error": "请求体太大或长度不对"})
            raw = self.rfile.read(length) if length else b""
            try:
                if not token.matches(self.headers.get("x-gpu-token")):
                    return self._json(401, {"error": "访问令牌不正确"})
            except Exception:  # noqa: BLE001  读不到令牌参数
                log.exception("cannot load token")
                return self._json(503, {"error": "读不到访问令牌，检查实例角色和 SSM 参数"})
            body = {}
            if raw:
                try:
                    body = json.loads(raw)
                except ValueError:
                    return self._json(400, {"error": "请求体不是合法的 JSON"})
                if not isinstance(body, dict):
                    return self._json(400, {"error": "请求体必须是对象"})
            parts = [unquote(p) for p in url.path[5:].split("/") if p]
            actor = unquote(self.headers.get("x-gpu-actor") or "")[:64] or "未署名"
            status, result = api.handle(self.command, parts, parse_qs(url.query), body, actor)
            self._json(status, result)

        do_GET = do_HEAD = do_POST = do_PATCH = do_DELETE = _handle

        def log_request(self, code="-", size="-"):
            status = int(getattr(code, "value", code) or 0)
            if self.command not in ("GET", "HEAD") or status >= 400:
                log.info("%s %s %s %s", self.address_string(), self.command, self.path.split("?")[0], status)

        def log_message(self, fmt, *args):
            log.warning("%s " + fmt, self.address_string(), *args)

    return PooledServer(address, Handler, workers=workers)


def saved_profile():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f).get("profile")
    except (OSError, ValueError):
        return None


def remember_profile(name):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"profile": name}, f)
    except OSError:
        log.warning("cannot save %s", STATE_FILE)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("botocore").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="GPU 容量管理控制台")
    parser.add_argument("--bind", default=os.environ.get("GPU_HUNTER_BIND", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GPU_HUNTER_PORT", "8080")))
    parser.add_argument("--profile", default=os.environ.get("GPU_HUNTER_PROFILE") or None)
    parser.add_argument("--open", action="store_true", help="启动后打开浏览器")
    args = parser.parse_args()
    cloud = os.environ.get("GPU_HUNTER_MODE") == "cloud"
    api.set_mode("cloud" if cloud else "local")
    hosts = None
    if cloud:
        token = Token(parameter=os.environ.get("TOKEN_PARAM") or f"/{deployment.prefix()}/api-token")
        view = api.connect(None, os.environ.get("CONTROL_ROLE_ARN") or None)
        token.get()  # 读不到就启动失败，不等到第一次访问
        link = f"http://{args.bind}:{args.port}/"
    else:
        key = os.environ.get("GPU_HUNTER_KEY") or secrets.token_urlsafe(18)
        token = Token(fixed=key)
        # 启动时就用指定的、上次用过的或默认凭证检查一遍；不行的话页面上可以换 profile
        name = args.profile or saved_profile()
        if name and name not in api.session_view()["profiles"]:
            log.warning("本机没有 profile %s，改用默认凭证", name)
            name = None
        view = api.connect(name)
        if view["connected"]:
            remember_profile(name)
        link = f"http://127.0.0.1:{args.port}/#key={key}"
        if args.bind in ("127.0.0.1", "localhost"):
            hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
        original = api.connect

        def connect_and_remember(profile=None, role=None):
            result = original(profile, role)
            if result["connected"]:
                remember_profile(profile)
            return result

        api.connect = connect_and_remember
    for check in view.get("checks", []):
        log.info("%s %s %s", "通过" if check["ok"] else "失败", check["name"], check["detail"])
    server = make_server((args.bind, args.port), token, web_dir(), hosts)
    log.info("控制台已启动: %s", link)
    if args.open and not cloud:
        webbrowser.open(link)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
