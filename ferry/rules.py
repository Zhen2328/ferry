"""Rule model, JSON load/save, and the hard checks that block saving.

Hard checks live here (they reject a save). Anything that depends on the
outside world - is the port free, does the upstream answer - lives in probe.py
and only colours the status light.

    Rule      one forwarding rule
    Ruleset   the whole rules.json + mtime based reload
    Issue     one line of validation output
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import ssl
import time
import urllib.parse
from dataclasses import dataclass, field, asdict
from typing import Any, Iterable

TYPES = ("http", "tcp")
IMG_MODES = ("auto", "always", "off")
DEFAULT_PATHS = ["/v1/chat/completions", "/v1/messages", "/v1/responses"]
CAP_STEP = 32          # 32x32 px = 1 visual token, so the cap must be a multiple
CAP_MIN = 32
CAP_MAX = 16384


# --------------------------------------------------------------------------- #
# opts                                                                         #
# --------------------------------------------------------------------------- #
@dataclass
class ImageOpts:
    on: bool = True
    mode: str = "auto"
    paths: list[str] = field(default_factory=lambda: list(DEFAULT_PATHS))
    cap: int = 1024
    quality: int = 92

    @classmethod
    def from_dict(cls, d: Any) -> "ImageOpts":
        d = d or {}
        return cls(
            on=bool(d.get("on", True)),
            mode=str(d.get("mode") or "auto").lower(),
            paths=[str(p) for p in (d.get("paths") or DEFAULT_PATHS)],
            cap=_int(d.get("cap"), 1024),
            quality=_int(d.get("quality"), 92),
        )


@dataclass
class AuthOpts:
    on: bool = True
    keys: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: Any) -> "AuthOpts":
        d = d or {}
        return cls(
            on=bool(d.get("on", True)),
            keys=[str(k).strip() for k in (d.get("keys") or []) if str(k).strip()],
        )


@dataclass
class TlsOpts:
    """HTTPS on the listening port (http rules only).

    tls.on may be omitted in hand written rules.json: having a cert or key is
    enough to turn it on. The console always writes "on" explicitly.
    cert/key are kept even while on is False, so turning HTTPS off in the
    console does not lose the paths and turning it back on needs no retyping.
    """
    on: bool = False
    cert: str = ""          # PEM chain (leaf + intermediates), e.g. lego's .crt
    key: str = ""           # PEM private key, e.g. lego's .key

    @classmethod
    def from_dict(cls, d: Any) -> "TlsOpts":
        d = d or {}
        cert = str(d.get("cert") or "").strip()
        key = str(d.get("key") or "").strip()
        on = bool(d.get("on", bool(cert or key)))
        return cls(on=on, cert=cert, key=key)


def resolve_path(path: str, base_dir: str = "") -> str:
    """Expand %VARS% / ~ and resolve relative paths against base_dir."""
    p = os.path.expandvars(os.path.expanduser((path or "").strip()))
    if p and base_dir and not os.path.isabs(p):
        p = os.path.join(base_dir, p)
    return p


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# rule                                                                         #
# --------------------------------------------------------------------------- #
@dataclass
class Rule:
    id: str = ""
    name: str = ""
    type: str = "http"
    enabled: bool = True
    listen: str = "127.0.0.1"
    port: int = 0
    upstream: str = ""
    image: ImageOpts = field(default_factory=ImageOpts)
    auth: AuthOpts = field(default_factory=AuthOpts)
    tls: TlsOpts = field(default_factory=TlsOpts)
    notes: str = ""

    # ---- (de)serialisation -------------------------------------------------
    @classmethod
    def from_dict(cls, d: dict) -> "Rule":
        d = d or {}
        return cls(
            id=str(d.get("id") or "").strip(),
            name=str(d.get("name") or "").strip(),
            type=str(d.get("type") or "http").lower().strip(),
            enabled=bool(d.get("enabled", True)),
            listen=str(d.get("listen") or "127.0.0.1").strip(),
            port=_int(d.get("port"), 0),
            upstream=str(d.get("upstream") or "").strip(),
            image=ImageOpts.from_dict(d.get("image")),
            auth=AuthOpts.from_dict(d.get("auth")),
            tls=TlsOpts.from_dict(d.get("tls")),
            notes=str(d.get("notes") or "").strip(),
        )

    def to_dict(self) -> dict:
        d = asdict(self)
        if self.type == "tcp":
            # tcp rules carry no processors; keep the keys in the file so that
            # switching back to http restores them, just do not emit them twice
            d["image"] = asdict(self.image)
            d["auth"] = asdict(self.auth)
        if not self.tls.on and not (self.tls.cert or self.tls.key):
            d.pop("tls", None)          # keep plain-HTTP rules.json clean
        return d

    # ---- derived -----------------------------------------------------------
    @property
    def is_http(self) -> bool:
        return self.type == "http"

    @property
    def is_tls(self) -> bool:
        """This rule terminates TLS on its listening port."""
        return self.is_http and self.tls.on

    @property
    def bind(self) -> tuple[str, int]:
        return (self.listen, self.port)

    def upstream_parts(self) -> tuple[str, str, int]:
        """(scheme, host, port) for either type. scheme is '' for tcp."""
        return split_upstream(self.upstream, self.type)

    def display(self) -> str:
        return "%s:%d → %s" % (self.listen, self.port, self.upstream)


def split_upstream(upstream: str, type_: str = "http") -> tuple[str, str, int]:
    """Parse an upstream into (scheme, host, port). Empty scheme means tcp."""
    u = (upstream or "").strip()
    if not u:
        return ("", "", 0)
    if "://" in u:
        p = urllib.parse.urlsplit(u)
        port = p.port or (443 if p.scheme == "https" else 80)
        return (p.scheme.lower(), p.hostname or "", int(port))
    # host:port form (tcp, or http written without scheme)
    if u.count(":") == 1:
        host, _, port = u.partition(":")
        if port.isdigit():
            return ("", host.strip(), int(port))
    return ("", u, 0)


# --------------------------------------------------------------------------- #
# issues                                                                       #
# --------------------------------------------------------------------------- #
@dataclass
class Issue:
    level: str          # "error" blocks the save, "warn" is advice
    field: str          # which input to highlight
    message: str

    def as_dict(self) -> dict:
        return {"level": self.level, "field": self.field, "message": self.message}


def _addr_clash(a: Rule, b: Rule) -> bool:
    """Two rules clash when the port is the same and the listens overlap."""
    if a.port != b.port:
        return False
    if a.listen == b.listen:
        return True
    return "0.0.0.0" in (a.listen, b.listen)


# --------------------------------------------------------------------------- #
# validation                                                                   #
# --------------------------------------------------------------------------- #
def _tls_issues(tls: TlsOpts, base_dir: str = "") -> list[Issue]:
    """Hard checks for cert/key, plus a soft expiry warning."""
    out: list[Issue] = []
    cert = resolve_path(tls.cert, base_dir)
    key = resolve_path(tls.key, base_dir)
    if not cert:
        out.append(Issue("error", "tls.cert", "启用了 HTTPS，但没填证书文件"))
    elif not os.path.isfile(cert):
        out.append(Issue("error", "tls.cert", "找不到证书文件：%s" % cert))
    if not key:
        out.append(Issue("error", "tls.key", "启用了 HTTPS，但没填私钥文件"))
    elif not os.path.isfile(key):
        out.append(Issue("error", "tls.key", "找不到私钥文件：%s" % key))
    if out:
        return out
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=cert, keyfile=key)
    except (ssl.SSLError, OSError) as exc:
        out.append(Issue("error", "tls", "证书/私钥加载失败：%s" % exc))
        return out
    # soft check: expiry (private CPython helper, skip silently when absent)
    decode = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decode is not None:
        try:
            info = decode(cert)
            not_after = info.get("notAfter")
            if not_after:
                left_days = (ssl.cert_time_to_seconds(not_after) - time.time()) / 86400.0
                if left_days < 0:
                    out.append(Issue("warn", "tls.cert",
                                     "证书已经过期 %.0f 天，检查续期任务" % -left_days))
                elif left_days < 14:
                    out.append(Issue("warn", "tls.cert",
                                     "证书 %d 天后过期，确认续期任务在跑" % int(left_days)))
        except Exception:
            pass
    return out


# --------------------------------------------------------------------------- #
# validation                                                                   #
# --------------------------------------------------------------------------- #
def validate(rule: Rule,
             siblings: Iterable[Rule] = (),
             console_port: int = 0,
             console_listen: str = "127.0.0.1",
             base_dir: str = "") -> list[Issue]:
    """Hard checks. Errors block saving, warnings only decorate the form."""
    out: list[Issue] = []
    err = lambda f, m: out.append(Issue("error", f, m))
    warn = lambda f, m: out.append(Issue("warn", f, m))

    # ---- name --------------------------------------------------------------
    if not rule.name:
        warn("name", "名称为空，将自动命名为「规则 N」")

    # ---- type --------------------------------------------------------------
    if rule.type not in TYPES:
        err("type", "类型只能是 http 或 tcp")

    # ---- listen ------------------------------------------------------------
    listen_ok = False
    try:
        ip = ipaddress.ip_address(rule.listen or "")
        listen_ok = True
        if ip.is_multicast or ip.is_reserved:
            err("listen", "不能监听 %s" % rule.listen)
            listen_ok = False
    except ValueError:
        err("listen", "不是合法 IP：%s（要写 127.0.0.1 或 0.0.0.0）" % rule.listen)

    # ---- port --------------------------------------------------------------
    if not 1 <= rule.port <= 65535:
        err("port", "端口要在 1–65535 之间，现在是 %s" % rule.port)
    elif rule.port < 1024:
        warn("port", "端口 %d 小于 1024，监听它需要管理员权限" % rule.port)

    if console_port and rule.port == console_port:
        if rule.listen == console_listen or "0.0.0.0" in (rule.listen, console_listen):
            err("port", "端口 %d 是控制台自己用的，换个端口" % rule.port)

    if rule.listen == "0.0.0.0":
        warn("listen", "0.0.0.0 表示局域网可见，同网段的人都能连")

    # ---- clashes with siblings --------------------------------------------
    for other in siblings:
        if other is rule or other.id == rule.id:
            continue
        if _addr_clash(rule, other):
            state = "启用中" if other.enabled else "已停用"
            err("port", "端口 %d 与规则「%s」冲突（%s）" % (rule.port, other.name or other.id, state))

    # ---- upstream ----------------------------------------------------------
    scheme, host, uport = rule.upstream_parts()
    if not rule.upstream:
        err("upstream", "上游地址不能为空")
    elif rule.type == "http":
        if scheme not in ("http", "https"):
            err("upstream", "上游要写完整地址，例如 http://127.0.0.1:18200")
        elif not host:
            err("upstream", "上游缺少主机名")
        elif not 1 <= uport <= 65535:
            err("upstream", "上游端口不合法：%s" % uport)
    elif rule.type == "tcp":
        if scheme:
            err("upstream", "TCP 规则的上游要写成 主机:端口，不要带 http://")
        elif not host or not (1 <= uport <= 65535):
            err("upstream", "TCP 上游要写成 主机:端口，例如 192.168.1.20:22")

    # self loop: pointing at the very port we listen on
    if host in ("127.0.0.1", "localhost", "0.0.0.0", "::1") and uport == rule.port:
        err("upstream", "上游指向自己（%s），会无限转发" % rule.display())

    # ---- image (http only) -------------------------------------------------
    if rule.is_http and rule.image.on:
        img = rule.image
        if img.mode not in IMG_MODES:
            err("image.mode", "处理模式只能是 auto / always / off")
        if img.cap < CAP_MIN:
            err("image.cap", "上限至少 %d 个视觉 token" % CAP_MIN)
        elif img.cap % CAP_STEP:
            err("image.cap", "%d 不是 32 的倍数（32×32 像素 = 1 token）" % img.cap)
        elif img.cap > CAP_MAX:
            err("image.cap", "上限太大，最多 %d" % CAP_MAX)
        if not 1 <= img.quality <= 100:
            err("image.quality", "质量要在 1–100 之间")
        if img.mode == "auto" and not img.paths:
            warn("image.paths", "路径白名单为空，auto 模式下不会处理任何请求")

    # ---- auth (http only) --------------------------------------------------
    if rule.is_http and rule.auth.on:
        if not rule.auth.keys:
            err("auth", "启用了密钥，但一个密钥都没有")
        seen = set()
        for k in rule.auth.keys:
            if k in seen:
                err("auth", "同一规则里密钥重复：%s…" % k[:8])
                break
            seen.add(k)
        mine = set(rule.auth.keys)
        for other in siblings:
            if other is rule or other.id == rule.id or not other.auth.on:
                continue
            shared = mine & set(other.auth.keys)
            if shared:
                err("auth", "密钥与规则「%s」重复：%s…" % (other.name or other.id, sorted(shared)[0][:8]))

    # ---- tls (http only) ---------------------------------------------------
    if rule.tls.on:
        if not rule.is_http:
            err("tls", "只有 HTTP 规则才能启用 HTTPS")
        else:
            out.extend(_tls_issues(rule.tls, base_dir))

    return out


def errors(issues: Iterable[Issue]) -> list[Issue]:
    return [i for i in issues if i.level == "error"]


# --------------------------------------------------------------------------- #
# ruleset                                                                      #
# --------------------------------------------------------------------------- #
class Ruleset:
    """rules.json with mtime based reload, so an edit lands on the next tick."""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self.version = 1
        self.manager: dict = {}
        self.rules: list[Rule] = []
        self._mtime: float | None = None
        self.last_error: str | None = None

    # ---- io ---------------------------------------------------------------
    def load(self, force: bool = False) -> bool:
        """Read the file if it changed. Returns True when the content reloaded."""
        try:
            st = os.stat(self.path)
        except OSError:
            if self._mtime is not None or self.rules:
                self.rules = []
                self._mtime = None
                return True
            return False
        if not force and self._mtime == st.st_mtime_ns:
            return False
        try:
            with open(self.path, "r", encoding="utf-8-sig") as fh:
                doc = json.load(fh)
        except Exception as exc:
            # keep serving the last good config; surface the problem instead
            self.last_error = "rules.json 解析失败：%s" % exc
            self._mtime = st.st_mtime_ns
            return False
        self.last_error = None
        self.version = _int(doc.get("version"), 1)
        self.manager = doc.get("manager") or {}
        self.rules = [Rule.from_dict(r) for r in (doc.get("rules") or [])]
        self._mtime = st.st_mtime_ns
        return True

    def save(self) -> None:
        doc = {
            "version": self.version,
            "manager": self.manager,
            "rules": [r.to_dict() for r in self.rules],
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, self.path)
        try:
            self._mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            self._mtime = None

    # ---- access -----------------------------------------------------------
    def get(self, rule_id: str) -> Rule | None:
        for r in self.rules:
            if r.id == rule_id:
                return r
        return None

    def console_port(self) -> int:
        return _int((self.manager.get("console") or {}).get("port"), 18210)

    def console_listen(self) -> str:
        return str((self.manager.get("console") or {}).get("listen") or "127.0.0.1")

    def base_dir(self) -> str:
        return os.path.dirname(self.path)

    def validate_all(self) -> dict[str, list[dict]]:
        cp, cl = self.console_port(), self.console_listen()
        bd = self.base_dir()
        return {r.id: [i.as_dict() for i in validate(r, self.rules, cp, cl, bd)] for r in self.rules}

    def check(self, rule: Rule) -> list[Issue]:
        return validate(rule, self.rules, self.console_port(), self.console_listen(), self.base_dir())

    # ---- ids --------------------------------------------------------------
    def new_id(self, name: str = "") -> str:
        base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-") or "rule"
        known = {r.id for r in self.rules}
        if base not in known:
            return base
        for n in range(2, 1000):
            cand = "%s-%d" % (base, n)
            if cand not in known:
                return cand
        return "%s-%d" % (base, int(time.time()))


def blank_rule(ruleset: Ruleset, type_: str = "http", port: int = 0) -> Rule:
    """A sensible starting point for the 'new rule' dialog."""
    used = {r.port for r in ruleset.rules}
    if not port:
        for cand in range(18201, 18300):
            if cand not in used and cand != ruleset.console_port():
                port = cand
                break
    r = Rule(port=port, type=type_,
             name="新规则" if not ruleset.rules else "规则 %d" % (len(ruleset.rules) + 1))
    r.id = ruleset.new_id(r.name)
    return r
