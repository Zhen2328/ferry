"""Raw TCP forwarder: one listener per rule, a pair of pumps per connection.

Unlike the HTTP side this never parses bytes; it exists so a rule can carry
SSH, a database socket, VNC or anything else that is not HTTP.

Half-close matters here: a client that sends its request and then calls
shutdown(SHUT_WR) still expects the reply (SSH does this, HTTP/1.0 too). Each
pump therefore shuts down only the *write* side of its peer on EOF, and the
sockets are closed only once both directions have finished.
"""
from __future__ import annotations

import os
import socket
import threading
import time

CHUNK = 65536
CONNECT_TIMEOUT = 5.0


# --------------------------------------------------------------------------- #
# counters                                                                     #
# --------------------------------------------------------------------------- #
class TcpStats:
    """Same shape as RuleStats plus the connection counters TCP actually has."""

    def __init__(self):
        self._lock = threading.Lock()
        self.connections = 0
        self.active = 0
        self.failed = 0
        self.bytes_up = 0
        self.bytes_down = 0
        self.last_request = 0.0
        self.last_error = ""

    def open_conn(self):
        with self._lock:
            self.connections += 1
            self.active += 1
            self.last_request = time.time()

    def close_conn(self):
        with self._lock:
            self.active = max(0, self.active - 1)

    def add(self, up: int = 0, down: int = 0):
        with self._lock:
            self.bytes_up += up
            self.bytes_down += down

    def fail(self, why: str):
        with self._lock:
            self.failed += 1
            self.last_error = why

    def as_dict(self) -> dict:
        with self._lock:
            return {
                # kept for the generic fields the console reads
                "total": self.connections,
                "rejected": 0,
                "images": 0,
                "saved_tokens": 0,
                "last_request": round(self.last_request, 3),
                "last_error": self.last_error,
                # TCP specific
                "connections": self.connections,
                "active": self.active,
                "failed": self.failed,
                "bytes_up": self.bytes_up,
                "bytes_down": self.bytes_down,
            }


# --------------------------------------------------------------------------- #
# server                                                                       #
# --------------------------------------------------------------------------- #
class TcpServer:
    """Drop-in replacement for RuleServer when rule.type == "tcp"."""

    def __init__(self, rule, handler_cls=None, log_dir: str | None = None):
        self.rule = rule
        self.stats = TcpStats()
        self.log_dir = log_dir
        self._stopped = threading.Event()
        self._conns: set[socket.socket] = set()
        self._conns_lock = threading.Lock()

        host, port = rule.listen, rule.port
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            sock.listen(128)
        except OSError:
            sock.close()
            raise
        self.sock = sock

    # ---- lifecycle --------------------------------------------------------
    def serve_in_thread(self, name: str = "") -> threading.Thread:
        t = threading.Thread(target=self._accept_loop,
                             name=name or ("rule-" + self.rule.id), daemon=True)
        t.start()
        return t

    def stop(self):
        self._stopped.set()
        try:
            self.sock.close()
        except OSError:
            pass
        with self._conns_lock:
            live = list(self._conns)
            self._conns.clear()
        for s in live:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

    # ---- logging (same file as an http rule) ------------------------------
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

    # ---- accept / relay ---------------------------------------------------
    def _accept_loop(self):
        try:
            self.sock.settimeout(0.3)
        except OSError:
            return
        while not self._stopped.is_set():
            try:
                client, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client, addr),
                             daemon=True).start()

    def _handle(self, client: socket.socket, addr):
        # read the upstream on every connection so a hot-swapped rule takes
        # effect without restarting the listener
        _scheme, up_host, up_port = self.rule.upstream_parts()
        peer = "%s:%d" % (addr[0], addr[1])
        try:
            up = socket.create_connection((up_host, up_port), timeout=CONNECT_TIMEOUT)
        except OSError as exc:
            self.stats.fail(str(exc))
            self.log("connect failed %s -> %s:%d (%s)"
                     % (peer, up_host, up_port, exc))
            try:
                client.close()
            except OSError:
                pass
            return
        up.settimeout(None)          # create_connection set a connect timeout
        for s in (client, up):
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        self.stats.open_conn()
        with self._conns_lock:
            self._conns.add(client)

        def pump(src: socket.socket, dst: socket.socket, side: str):
            try:
                while True:
                    data = src.recv(CHUNK)
                    if not data:
                        break
                    dst.sendall(data)
                    if side == "up":
                        self.stats.add(up=len(data))
                    else:
                        self.stats.add(down=len(data))
            except OSError:
                pass
            try:
                dst.shutdown(socket.SHUT_WR)     # half-close: only the write side
            except OSError:
                pass

        t_up = threading.Thread(target=pump, args=(client, up, "up"), daemon=True)
        t_dn = threading.Thread(target=pump, args=(up, client, "down"), daemon=True)
        t_up.start()
        t_dn.start()
        t_up.join()
        t_dn.join()

        for s in (client, up):
            try:
                s.close()
            except OSError:
                pass
        with self._conns_lock:
            self._conns.discard(client)
        self.stats.close_conn()
        self.log("closed %s" % peer)
