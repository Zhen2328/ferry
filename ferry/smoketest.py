"""End to end smoke test: fake upstream + one rule + a real HTTP client.

    python -m ferry.smoketest

Checks the things that used to break in the single-rule proxy:
  * health endpoint answers without a key
  * no key -> 401, wrong key -> 401, right key -> forwarded
  * a big image on a whitelisted path really gets smaller
  * the same image on another path is left alone
  * a JSON body with no image is passed through untouched
"""
from __future__ import annotations

import base64
import io
import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image

from . import imageproc
from .httpproxy import ForwardHandler, RuleServer
from .rules import Rule

UPSTREAM_PORT = 18399
RULE_PORT = 18301
KEY = "smoke-test-key-123456"


# --------------------------------------------------------------------------- #
# fake upstream: reports what it actually received                              #
# --------------------------------------------------------------------------- #
class EchoUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list = []

    def log_message(self, *a):
        pass

    def _reply(self, doc):
        body = json.dumps(doc).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        self._reply({"method": "GET", "path": self.path})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        info = {"method": "POST", "path": self.path, "bytes": len(body), "tokens": None}
        try:
            doc = json.loads(body)
            for m in doc.get("messages", []):
                c = m.get("content")
                if isinstance(c, list):
                    for part in c:
                        iu = part.get("image_url") or {}
                        url = iu.get("url") if isinstance(iu, dict) else None
                        if isinstance(url, str) and url.startswith("data:"):
                            raw = base64.b64decode(url.split(",", 1)[1])
                            img = Image.open(io.BytesIO(raw))
                            info["tokens"] = imageproc.tokens(img.width, img.height)
        except Exception as exc:
            info["error"] = str(exc)
        EchoUpstream.seen.append(info)
        self._reply(info)


def make_image(w: int, h: int, color=(120, 90, 200)) -> str:
    img = Image.new("RGB", (w, h), color)
    # a little structure so JPEG has something to do
    for x in range(0, w, 16):
        for y in range(0, h, 16):
            img.putpixel((x, y), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def request(url: str, method="GET", body=None, key=None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method)
    if body:
        req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def main() -> int:
    up = ThreadingHTTPServer(("127.0.0.1", UPSTREAM_PORT), EchoUpstream)
    ThreadingHTTPServer.daemon_threads = True
    threading.Thread(target=up.serve_forever, daemon=True).start()

    rule = Rule.from_dict({
        "id": "smoke", "name": "自测规则", "type": "http", "enabled": True,
        "listen": "127.0.0.1", "port": RULE_PORT,
        "upstream": "http://127.0.0.1:%d" % UPSTREAM_PORT,
        "image": {"on": True, "mode": "auto", "cap": 256, "quality": 92,
                  "paths": ["/v1/chat/completions", "/v1/messages"]},
        "auth": {"on": True, "keys": [KEY]},
    })
    srv = RuleServer(rule, ForwardHandler)
    srv.serve_in_thread()

    base = "http://127.0.0.1:%d" % RULE_PORT
    rows = []

    def check(label, got, want, extra=""):
        ok = got == want
        rows.append((ok, label, "%s（期望 %s）%s" % (got, want, extra)))
        return ok

    # 1 health, no key
    st, body = request(base + "/__ferry/health")
    check("健康检查免密钥", st, 200, " " + body.decode()[:60])

    # 2 auth
    st, _ = request(base + "/v1/models")
    check("不带密钥被拒", st, 401)
    st, _ = request(base + "/v1/models", key="wrong-key")
    check("错误密钥被拒", st, 401)
    st, _ = request(base + "/v1/models", key=KEY)
    check("正确密钥放行", st, 200)

    # 3 big image on a whitelisted path
    big = make_image(1024, 1024)
    before = imageproc.tokens(1024, 1024)
    payload = json.dumps({"messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "这是什么"},
            {"type": "image_url", "image_url": {"url": big}},
        ]}]}).encode()
    st, body = request(base + "/v1/chat/completions", "POST", payload, KEY)
    info = json.loads(body)
    check("白名单路径上的图片被压小", (st, info.get("tokens")), (200, 256),
          " 原图 %d tokens → 上传后 %s" % (before, info.get("tokens")))

    # 4 same image, a path that is not whitelisted
    st, body = request(base + "/admin/upload", "POST", payload, KEY)
    info = json.loads(body)
    check("非白名单路径原样透传", info.get("tokens"), before,
          " 上游看到 %s tokens" % info.get("tokens"))

    # 5 text only
    text = json.dumps({"messages": [{"role": "user", "content": "你好"}]}).encode()
    st, body = request(base + "/v1/chat/completions", "POST", text, KEY)
    info = json.loads(body)
    check("纯文本请求不被改动", info.get("bytes"), len(text))

    # 6 stats
    st, body = request(base + "/__ferry/stats")
    stats = json.loads(body)
    check("计数可用", (st, stats["images"]), (200, 1), " " + json.dumps(stats, ensure_ascii=False))

    print("%-30s %s" % ("用例", "结果"))
    print("-" * 90)
    for ok, label, detail in rows:
        print("%-30s %s  %s" % (label, "通过" if ok else "失败", detail))
    bad = sum(1 for ok, *_ in rows if not ok)
    print("-" * 90)
    print("%d 项，失败 %d 项" % (len(rows), bad))

    srv.stop()
    up.shutdown()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
