"""The HTTP forwarder: one server per rule, handler reads its rule from the server.

Everything that used to be a class attribute on the handler (upstream, cap,
quality, key list) now lives on the Rule, so N rules can run in one process
without overwriting each other.
"""
from __future__ import annotations

import hmac
import json
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import imageproc
from .rules import resolve_path

KEY_HEADERS = ("authorization", "x-api-key", "api-key")
KEY_QUERY = ("api_key", "apikey", "key", "token")
TLS_HANDSHAKE_TIMEOUT = 10.0     # seconds a client may take to finish the TLS handshake


# --------------------------------------------------------------------------- #
# counters                                                                     #
# --------------------------------------------------------------------------- #
class RuleStats:
    def __init__(self):
        self.total = 0
        self.rejected = 0
        self.images = 0
        self.saved_tokens = 0
        self.bytes_out = 0
        self.last_request = 0.0
        self.last_error = ""
        self._lock = threading.Lock()

    def bump(self, **kw):
        with self._lock:
            for k, v in kw.items():
                setattr(self, k, getattr(self, k, 0) + v)

    def note_request(self):
        with self._lock:
            self.total += 1
            self.last_request = time.time()

    def as_dict(self) -> dict:
        with self._lock:
            return {
                "total": self.total,
                "rejected": self.rejected,
                "images": self.images,
                "saved_tokens": self.saved_tokens,
                "last_request": round(self.last_request, 3),
                "last_error": self.last_error,
            }


# --------------------------------------------------------------------------- #
# helpers                                                                      #
# --------------------------------------------------------------------------- #
def presented_keys(headers, path: str) -> list[str]:
    out: list[str] = []
    for name in KEY_HEADERS:
        value = headers.get(name)
        if not value:
            continue
        value = value.strip()
        if value[:7].lower() == "bearer ":
            value = value[7:].strip()
        if value:
            out.append(value)
    query = urllib.parse.urlsplit(path).query
    if query:
        for name, value in urllib.parse.parse_qsl(query, keep_blank_values=False):
            if name.lower() in KEY_QUERY and value:
                out.append(value)
    return out


class RuleServer(ThreadingHTTPServer):
    """One listener per rule. Exclusive bind: two rules must never share a port."""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, rule, handler_cls, log_dir: str | None = None, base_dir: str = ""):
        self.rule = rule
        self.stats = RuleStats()
        self.log_dir = log_dir
        self.base_dir = base_dir            # relative cert/key paths resolve here
        self._stopped = threading.Event()
        self._tls_lock = threading.Lock()
        self._ssl_context: ssl.SSLContext | None = None
        self._ssl_stamp: tuple | None = None
        self._tls_error = ""
        if rule.is_tls and self._ssl_context_for_connection() is None:
            raise OSError("HTTPS 证书加载失败：%s" % (self._tls_error or "未知错误"))
        super().__init__((rule.listen, rule.port), handler_cls)

    # ---- TLS -----------------------------------------------------------------
    def _tls_files(self) -> tuple[str, str]:
        return (resolve_path(self.rule.tls.cert, self.base_dir),
                resolve_path(self.rule.tls.key, self.base_dir))

    def _ssl_context_for_connection(self) -> ssl.SSLContext | None:
        """Current SSLContext for a TLS rule, reloading it when files changed.

        lego rewrites the .crt/.key in place when renewing; comparing mtime+size
        on every new connection means a renewed cert goes live without a restart.
        If the files are unreadable mid-renewal the previous context stays in use.
        """
        if not self.rule.is_tls:
            return None
        cert, key = self._tls_files()
        try:
            st_cert, st_key = os.stat(cert), os.stat(key)
        except OSError as exc:
            self._tls_error = "找不到证书/私钥文件：%s" % exc
            self.log("tls: %s" % self._tls_error)
            with self._tls_lock:
                return self._ssl_context
        stamp = (cert, key, st_cert.st_mtime_ns, st_cert.st_size,
                 st_key.st_mtime_ns, st_key.st_size)
        with self._tls_lock:
            if self._ssl_context is not None and stamp == self._ssl_stamp:
                return self._ssl_context
            try:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ctx.load_cert_chain(certfile=cert, keyfile=key)
            except (ssl.SSLError, OSError) as exc:
                self._tls_error = str(exc)
                self.log("tls: 证书加载失败（沿用旧证书）：%s" % exc)
                return self._ssl_context
            first = self._ssl_context is None
            self._ssl_context, self._ssl_stamp, self._tls_error = ctx, stamp, ""
            self.log("tls: %s证书 %s" % ("已加载" if first else "检测到更新，已重载", cert))
            return ctx

    def process_request_thread(self, request, client_address):
        """Same flow as ThreadingMixIn, with the TLS handshake done here (worker
        thread, timeout-bounded) so a non-TLS or stalled client can never block
        the accept loop."""
        if self.rule.is_tls:
            ctx = self._ssl_context_for_connection()
            if ctx is None:
                self.log("tls: 没有可用证书，拒绝连接 %s" % client_address[0])
                try:
                    request.close()
                except OSError:
                    pass
                return
            try:
                request.settimeout(TLS_HANDSHAKE_TIMEOUT)
                request = ctx.wrap_socket(request, server_side=True)
                request.settimeout(None)
            except (ssl.SSLError, OSError) as exc:
                self.log("tls: 握手失败 %s: %s" % (client_address[0], exc))
                try:
                    request.close()
                except OSError:
                    pass
                return
        try:
            self.finish_request(request, client_address)
        except Exception as exc:            # broken pipe, reset, ... keep the rule alive
            self.log("conn: %s %s: %s" % (client_address[0], type(exc).__name__, exc))
        finally:
            try:
                self.shutdown_request(request)
            except Exception:
                pass

    def server_bind(self):
        if os.name == "nt":
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        ThreadingHTTPServer.server_bind(self)

    # ---- lifecycle --------------------------------------------------------
    def serve_in_thread(self, name: str = "") -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.2},
                             name=name or ("rule-" + self.rule.id), daemon=True)
        t.start()
        return t

    def stop(self):
        self._stopped.set()
        try:
            self.shutdown()
        except Exception:
            pass
        try:
            self.server_close()
        except Exception:
            pass

    def log_path(self) -> str | None:
        if not self.log_dir:
            return None
        return os.path.join(self.log_dir, "%s.log" % (self.rule.id or "rule"))

    def log(self, line: str):
        path = self.log_path()
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# handler                                                                      #
# --------------------------------------------------------------------------- #
class ForwardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---- plumbing ---------------------------------------------------------
    @property
    def rule(self):
        return self.server.rule

    def log_message(self, fmt, *args):      # silence the default stderr spam
        pass

    def setup(self):
        BaseHTTPRequestHandler.setup(self)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    # ---- small replies ----------------------------------------------------
    def _plain(self, status: int, ctype: str, body: bytes):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    # ---- auth -------------------------------------------------------------
    def _reject(self, why: str):
        self.server.stats.bump(rejected=1)
        self.server.log("auth: rejected %s %s (%s)"
                        % (self.client_address[0], self.path.split("?")[0], why))
        body = json.dumps({"error": {"message": "invalid api key",
                                     "type": "invalid_request_error",
                                     "code": "invalid_api_key"}}).encode()
        try:
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("WWW-Authenticate", 'Bearer realm="ferry"')
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass
        self.close_connection = True

    def _authorised(self, method: str) -> bool:
        rule = self.rule
        if not rule.is_http or not rule.auth.on or method == "OPTIONS":
            return True
        keys = [k for k in rule.auth.keys if k]
        if not keys:
            self._reject("规则启用了密钥但没有配置密钥")
            return False
        offered = presented_keys(self.headers, self.path)
        for got in offered:
            for want in keys:
                if hmac.compare_digest(got, want):
                    return True
        self._reject("密钥不匹配" if offered else "没带密钥")
        return False

    # ---- body -------------------------------------------------------------
    def _read_chunked(self) -> bytes:
        out = bytearray()
        while True:
            line = self.rfile.readline(1024)
            if not line:
                break
            try:
                size = int(line.strip().split(b";")[0], 16)
            except ValueError:
                break
            if size == 0:
                while True:
                    trailer = self.rfile.readline(1024)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            out += self.rfile.read(size)
            self.rfile.read(2)
        return bytes(out)

    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return self._read_chunked()
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    # ---- forwarding -------------------------------------------------------
    def _forward(self, method: str):
        rule = self.rule
        stats = self.server.stats
        path = self.path.split("?", 1)[0]

        # built-in, no auth: lets the manager and the console ask "are you alive"
        if path == "/__ferry/health":
            body = json.dumps({"ok": True, "rule": rule.id, "name": rule.name,
                               "port": rule.port, "upstream": rule.upstream,
                               "type": rule.type}).encode("utf-8")
            self._plain(200, "application/json; charset=utf-8", body)
            return
        if path == "/__ferry/stats":
            self._plain(200, "application/json; charset=utf-8",
                        json.dumps(stats.as_dict()).encode("utf-8"))
            return

        stats.note_request()
        if not self._authorised(method):
            return

        body = self._read_body() if method != "GET" else b""

        if body:
            ctype = self.headers.get("Content-Type") or ""
            if imageproc.wants_images(rule, self.path, ctype):
                img = rule.image
                new_body, res = imageproc.transform(body, img.cap, img.quality)
                if res:
                    stats.bump(images=len(res),
                               saved_tokens=sum(b - a for b, a in res))
                    body = new_body
                    detail = ", ".join("%d->%d" % (b, a) for b, a in res[:6])
                    self.server.log("image %s  saved %d tokens"
                                    % (detail, sum(b - a for b, a in res)))

        target = rule.upstream.rstrip("/") + self.path
        req = urllib.request.Request(target, data=body if method != "GET" else None,
                                     method=method)
        for k, v in self.headers.items():
            if k.lower() in ("host", "content-length", "connection",
                             "transfer-encoding", "accept-encoding"):
                continue
            req.add_header(k, v)
        if body:
            req.add_header("Content-Length", str(len(body)))

        try:
            resp = urllib.request.urlopen(req, timeout=3600)
            status, headers = resp.status, resp.headers
        except urllib.error.HTTPError as exc:
            resp, status, headers = exc, exc.code, exc.headers
        except Exception as exc:
            stats.last_error = str(exc)
            self.server.log("upstream error: %s" % exc)
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(("代理：上游不可达（%s）\n" % exc).encode("utf-8"))
            except Exception:
                pass
            self.close_connection = True
            return

        self.send_response(status)
        for k, v in headers.items():
            if k.lower() in ("content-length", "transfer-encoding", "connection"):
                continue
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()

        # copy as soon as bytes exist: read1 never waits for a full buffer, so
        # SSE frames keep their timing
        read1 = getattr(resp, "read1", None)
        try:
            if read1 is not None:
                while True:
                    chunk = read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
        except Exception:
            pass
        self.close_connection = True

    # ---- verbs ------------------------------------------------------------
    def do_GET(self):
        self._forward("GET")

    def do_POST(self):
        self._forward("POST")

    def do_PUT(self):
        self._forward("PUT")

    def do_DELETE(self):
        self._forward("DELETE")

    def do_HEAD(self):
        self._forward("HEAD")

    def do_OPTIONS(self):
        self.close_connection = True
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         self.headers.get("Access-Control-Request-Headers")
                         or "content-type, authorization, x-api-key, api-key")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
