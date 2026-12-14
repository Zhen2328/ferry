"""Soft probes: things that depend on the outside world.

Nothing here blocks a save. Each probe answers with three states so the console
can show a light plus a reason instead of a yes/no:

    ok            definitely fine
    <bad state>   definitely not fine, with a human readable detail
    unknown       could not tell (firewall, timeout, no network)

That way a rule whose engine is not up yet can still be configured and saved.
"""
from __future__ import annotations

import socket
import ssl
import time

PROBE_TIMEOUT = 0.35       # seconds, keep the console snappy
HTTP_TIMEOUT = 0.6


def _result(state: str, detail: str) -> dict:
    return {"state": state, "detail": detail}


def _exclusive_socket() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # on Windows a plain bind would succeed even when another process holds
        # the port, because SO_REUSEADDR is the default there
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    except (AttributeError, OSError):
        pass
    return s


def port_state(listen: str, port: int, running: bool = False) -> dict:
    """Is this port free to bind? running=True means the rule holds it itself."""
    if not 1 <= port <= 65535:
        return _result("invalid", "端口不合法")
    if running:
        return _result("self", "这条规则正在使用")
    s = _exclusive_socket()
    try:
        s.settimeout(PROBE_TIMEOUT)
        s.bind((listen or "127.0.0.1", port))
        return _result("free", "空闲")
    except PermissionError:
        return _result("denied", "需要管理员权限才能监听这个端口")
    except OSError as exc:
        code = getattr(exc, "winerror", None) or exc.errno
        if code in (10048, 98):
            return _result("used", "已被别的程序占用")
        return _result("unknown", str(exc))
    finally:
        try:
            s.close()
        except OSError:
            pass


def dns_state(host: str) -> dict:
    if not host:
        return _result("invalid", "没有主机名")
    if host in ("127.0.0.1", "localhost", "::1"):
        return _result("ok", "本机")
    try:
        ipaddresses = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        return _result("fail", "解析失败：%s" % (exc.strerror or exc))
    except OSError as exc:
        return _result("unknown", str(exc))
    ips = sorted({a[4][0] for a in ipaddresses})
    return _result("ok", ", ".join(ips[:3]))


def tcp_state(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> dict:
    if not host or not 1 <= port <= 65535:
        return _result("invalid", "地址不完整")
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return _result("ok", "能连上 %s:%d" % (host, port))
    except socket.timeout:
        return _result("fail", "连接超时（%d ms）" % int(timeout * 1000))
    except ConnectionRefusedError:
        return _result("fail", "连接被拒（端口没程序监听）")
    except OSError as exc:
        return _result("unknown", str(exc))


def http_state(scheme: str, host: str, port: int, timeout: float = HTTP_TIMEOUT) -> dict:
    """Does something HTTP-ish answer there? Never raises."""
    if scheme not in ("http", "https"):
        return _result("skip", "TCP 规则不探测 HTTP")
    if not host:
        return _result("invalid", "主机名为空")
    t0 = time.time()
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        return _result("fail", "连不上：%s" % exc)
    try:
        if scheme == "https":
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock, server_hostname=host)
        sock.settimeout(timeout)
        sock.sendall(("HEAD / HTTP/1.1\r\nHost: %s:%d\r\nUser-Agent: ferry-probe\r\n"
                      "Connection: close\r\n\r\n" % (host, port)).encode())
        data = sock.recv(64)
    except Exception as exc:
        return _result("suspicious", "连上了但不像 HTTP：%s" % exc)
    finally:
        try:
            sock.close()
        except OSError:
            pass
    ms = int((time.time() - t0) * 1000)
    if not data:
        return _result("suspicious", "连上了但没有回应（%d ms）" % ms)
    line = data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    if line.upper().startswith("HTTP/"):
        return _result("ok", "%s（%d ms）" % (line, ms))
    return _result("suspicious", "不像 HTTP：%s" % line[:40])


def probe_rule(rule, running: bool = False) -> dict:
    """Everything the console wants to paint next to one rule."""
    scheme, host, port = rule.upstream_parts()
    out = {"port": port_state(rule.listen, rule.port, running)}
    if not rule.upstream:
        out["dns"] = _result("invalid", "没有上游")
        out["tcp"] = _result("invalid", "没有上游")
        out["http"] = _result("invalid", "没有上游")
        return out
    out["dns"] = dns_state(host)
    if out["dns"]["state"] in ("ok",):
        out["tcp"] = tcp_state(host, port)
        if out["tcp"]["state"] == "ok":
            out["http"] = http_state(scheme or "http", host, port)
        else:
            out["http"] = _result("unknown", "上游连不上，未验证")
    else:
        out["tcp"] = _result("unknown", "主机名没解析出来，未验证")
        out["http"] = _result("unknown", "未验证")
    return out
