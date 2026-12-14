"""The local console on 127.0.0.1:18210 - and, by binding it, the single instance lock.

Local browser only: a non-loopback client gets 403. Every API call needs the
random token that is injected into the page, sent as X-Console; a custom header
forces a CORS preflight, so a random web page cannot drive it.
"""
from __future__ import annotations

import hmac
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__

LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def app_dir() -> str:
    """Where console.html is looked up: beside the exe, or the project root."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


FALLBACK_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>渡口 · 控制台</title></head><body style="font-family:Segoe UI,Microsoft YaHei,sans-serif;padding:40px">
<h2>找不到 console.html</h2>
<p>把它放到程序目录（和 ferry.exe 同一层）后刷新本页。</p>
<p style="color:#666">文件应该在：%s</p></body></html>"""


def _page_candidates() -> list[str]:
    """console.html 的查找顺序：exe 旁边优先，其次包里 _internal 的那份兜底。"""
    out = [os.path.join(app_dir(), "console.html")]
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            out.append(os.path.join(meipass, "console.html"))
    return out


def page_template() -> str:
    """console.html beside the exe wins, so the UI can be edited without a rebuild.

    源码里不再保留第二份拷贝，避免外置文件与内嵌版本悄悄跑偏。
    """
    for path in _page_candidates():
        try:
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
            if "__TOKEN__" in text:
                return text
        except OSError:
            continue
    return FALLBACK_HTML % os.path.join(app_dir(), "console.html")


def _startup_target(path: str) -> str:
    """读出 Startup\\ferry.vbs 里的 exe = "…" 路径，用来核对该启动项指向哪里。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s.startswith("exe =") and '"' in s:
                    return s.split('"', 2)[1]
    except (OSError, IndexError):
        pass
    return ""


def _current_exe() -> str:
    """程序自己（或源码模式下的 run.py）的路径，和 tray.set_autostart 写入的一致。"""
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable)
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run.py")


def settings_snapshot(mgr) -> dict:
    """设置弹窗要看的东西——以操作系统里的真实状态为准，而不是配置里的意向。"""
    from . import tray
    auto = mgr.ruleset.manager.get("autostart") or {}
    vbs = tray.startup_vbs()
    target = _startup_target(vbs)
    mine = _current_exe()
    return {
        "autostart": tray.autostart_on(),
        "autostart_file": vbs,
        "autostart_target": target,
        "autostart_match": (os.path.normcase(target) == os.path.normcase(mine)) if target else False,
        "current_exe": mine,
        "autostart_configured": bool(auto.get("enabled", True)),
        "app_dir": app_dir(),
        "log_dir": mgr.log_dir,
        "config_path": mgr.config_path,
        "version": __version__,
    }


# --------------------------------------------------------------------------- #
# server                                                                       #
# --------------------------------------------------------------------------- #
class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    #: 页面多久没动静就算「已经关掉」。后台标签的定时器会被浏览器节流到
    #: 每分钟一次，所以这个值要留够余量；正常关闭会立刻发 /api/console/left。
    TAB_IDLE = 180.0

    def __init__(self, manager, listen: str, port: int):
        self.manager = manager
        self.token = os.urandom(8).hex()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._tabs: dict[str, float] = {}
        self._focus = 0
        super().__init__((listen, port), ConsoleHandler)

    # ---- 页面在场判定 / 唤醒 ------------------------------------------------
    def tab_seen(self, tid: str) -> None:
        if not tid:
            return
        with self._lock:
            self._tabs[tid] = time.monotonic()

    def tab_left(self, tid: str) -> None:
        with self._lock:
            self._tabs.pop(tid, None)

    def live(self) -> int:
        """当前还开着的控制台页面数量（顺手淘汰过期的）。"""
        cutoff = time.monotonic() - self.TAB_IDLE
        with self._lock:
            for tid, ts in list(self._tabs.items()):
                if ts < cutoff:
                    self._tabs.pop(tid, None)
            return len(self._tabs)

    def wake(self) -> bool:
        """有页面开着就让它们闪一下并返 True；没页面返 False，由调用方开新标签。"""
        if not self.live():
            return False
        with self._lock:
            self._focus += 1
        return True

    @property
    def focus(self) -> int:
        with self._lock:
            return self._focus

    def server_bind(self):
        if os.name == "nt":
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        ThreadingHTTPServer.server_bind(self)

    def serve_in_thread(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.2},
                             name="console", daemon=True)
        t.start()
        return t

    def stop(self):
        try:
            self.shutdown()
        except Exception:
            pass
        try:
            self.server_close()
        except Exception:
            pass


class ConsoleHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ---- replies ----------------------------------------------------------
    def _send(self, status: int, ctype: str, body: bytes):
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

    def _json(self, obj, status: int = 200):
        self._send(status, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _text(self, text: str, status: int = 200, ctype="text/plain; charset=utf-8"):
        self._send(status, ctype, text.encode("utf-8"))

    # ---- guards -----------------------------------------------------------
    def _local(self) -> bool:
        return self.client_address[0] in LOOPBACK

    def _token_ok(self) -> bool:
        got = self.headers.get("X-Console") or ""
        return hmac.compare_digest(got, self.server.token)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw or b"{}")
        except Exception:
            return {}

    def _tab(self) -> str:
        """页面自己生成的标签 id：用来判断「是不是已经有控制台开着」。"""
        return (self.headers.get("X-Console-Tab") or "")[:64]

    def _state(self) -> dict:
        mgr = self.server.manager
        st = mgr.state()
        st["settings"] = settings_snapshot(mgr)
        return st

    def _with_settings(self, doc):
        """manager.* 返回的 state 没有 settings 字段，统一补上让前端只认一种形状。"""
        if isinstance(doc, dict) and "rules" in doc:
            doc["settings"] = settings_snapshot(self.server.manager)
        return doc

    # ---- routes -----------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/__whoami":
            self._json({"app": "ferry", "version": __version__, "role": "console",
                        "exe": _current_exe(), "app_dir": app_dir()})
            return
        if not self._local():
            self._json({"error": "控制台只对本机开放"}, 403)
            return
        if path in ("/", "/index.html"):
            html = (page_template().replace("__TOKEN__", self.server.token)
                        .replace("__VERSION__", __version__))
            self._text(html, 200, "text/html; charset=utf-8")
            return
        if path == "/api/state":
            if not self._token_ok():
                self._json({"error": "forbidden"}, 403)
                return
            self.server.tab_seen(self._tab())
            st = self._state()
            st["focus"] = self.server.focus
            self._json(st)
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not self._local():
            self._json({"error": "控制台只对本机开放"}, 403)
            return
        # 重复双击 exe / 托盘点击时来敲门：有页面开着就只让它闪烁，不再开新标签。
        # 不需要 token（新进程拿不到），但必须是本机 + 带自定义头（跨站表单发不出来）。
        if path == "/api/console/wake":
            if not hmac.compare_digest(self.headers.get("X-Ferry-Wake") or "", "1"):
                self._json({"error": "forbidden"}, 403)
                return
            live = self.server.wake()
            self._json({"live": live, "tabs": self.server.live(),
                        "focus": self.server.focus})
            return
        if not self._token_ok():
            self._json({"error": "forbidden"}, 403)
            return
        doc = self._body()
        mgr = self.server.manager
        try:
            if path == "/api/console/left":
                # 页面关闭/跳走时发一次（keepalive），立刻把标签从名单里删掉
                self.server.tab_left(doc.get("tab") or self._tab())
                self._json({"ok": True})
                return
            if path == "/api/rule/save":
                if doc.get("keep_keys") and doc.get("id"):
                    old = mgr.ruleset.get(doc["id"])
                    if old and old.auth.keys:
                        doc.setdefault("auth", {})["keys"] = list(old.auth.keys)
                doc.pop("keep_keys", None)
                res = mgr.save_rule(doc)
                if isinstance(res.get("state"), dict):
                    res["state"]["settings"] = settings_snapshot(mgr)
                self._json(res)
            elif path == "/api/rule/delete":
                self._json(self._with_settings(mgr.delete_rule(doc.get("id") or "")))
            elif path == "/api/rule/toggle":
                self._json(self._with_settings(
                    mgr.toggle(doc.get("id") or "", bool(doc.get("enabled")))))
            elif path == "/api/probe":
                self._json(mgr.probe_rule(doc.get("id") or ""))
            elif path == "/api/settings/autostart":
                from . import tray
                ok, msg = tray.set_autostart(bool(doc.get("on")))
                st = self._state()
                self._json({"ok": ok, "message": msg, "state": st})
            elif path == "/api/open":
                what = doc.get("what")
                if what == "logs":
                    target = mgr.log_dir
                    os.makedirs(target, exist_ok=True)
                elif what == "dir":
                    target = app_dir()
                else:
                    target = None
                if not target:
                    self._json({"error": "未知目标"}, 400)
                    return
                os.startfile(target)          # local-only + token guarded
                self._json({"ok": True, "path": target})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:      # never let a bad request kill the console
            self._json({"error": str(exc)}, 500)

    def do_OPTIONS(self):
        self.close_connection = True
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "")
        self.send_header("Access-Control-Allow-Headers", "content-type, x-console")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
