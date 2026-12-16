"""Owns the whole thing: the rule servers, the console, and the reload loop.

One process, one thread per rule. Nothing is spawned, so killing this process
always releases every listening port - there are no orphan children to clean up.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.request

from . import probe
from .httpproxy import ForwardHandler, RuleServer
from .rules import Rule, Ruleset, errors
from .tcpproxy import TcpServer


# --------------------------------------------------------------------------- #
# per rule runtime state                                                       #
# --------------------------------------------------------------------------- #
class RuleRuntime:
    def __init__(self, rule: Rule):
        self.rule = rule
        self.server: RuleServer | None = None
        self.thread: threading.Thread | None = None
        self.state = "stopped"      # stopped | running | disabled | error
        self.error = ""
        self.started_at = 0.0

    def as_dict(self, with_probe: bool = False) -> dict:
        doc = {
            "id": self.rule.id,
            "name": self.rule.name,
            "type": self.rule.type,
            "enabled": self.rule.enabled,
            "listen": self.rule.listen,
            "port": self.rule.port,
            "upstream": self.rule.upstream,
            "state": self.state,
            "error": self.error,
            "uptime": round(time.time() - self.started_at, 1) if self.started_at else 0,
            "image": {"on": self.rule.image.on, "cap": self.rule.image.cap,
                      "quality": self.rule.image.quality, "mode": self.rule.image.mode,
                      "paths": list(self.rule.image.paths)},
            "auth": {"on": self.rule.auth.on, "key_count": len(self.rule.auth.keys)},
            "tls": {"on": self.rule.is_tls, "cert": self.rule.tls.cert, "key": self.rule.tls.key},
            "notes": self.rule.notes,
            "stats": self.server.stats.as_dict() if self.server else
                     {"total": 0, "rejected": 0, "images": 0, "saved_tokens": 0,
                      "last_request": 0, "last_error": ""},
        }
        if with_probe:
            doc["probe"] = probe.probe_rule(self.rule, running=self.state == "running")
        return doc


# --------------------------------------------------------------------------- #
# manager                                                                      #
# --------------------------------------------------------------------------- #
class Manager:
    def __init__(self, config_path: str, log_dir: str | None = None, verbose: bool = False):
        self.config_path = os.path.abspath(config_path)
        self.log_dir = log_dir or os.path.join(os.path.dirname(self.config_path), "logs")
        self.verbose = verbose
        self.ruleset = Ruleset(self.config_path)
        self.runtimes: dict[str, RuleRuntime] = {}
        self.console = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._last_issues: dict[str, list] = {}
        self.already_running = False
        self.holder: dict = {}          # __whoami of the instance holding the console port

    # ---- helpers ----------------------------------------------------------
    def say(self, msg: str):
        """Log to stdout and to logs\\manager.log.

        A windowed build has sys.stdout = None, so print() must never be the
        only sink - the file is what you read after a silent failure.
        """
        line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
        try:
            if sys.stdout is not None:
                print(line, flush=True)
        except Exception:
            pass
        try:
            path = os.path.join(self.log_dir, "manager.log")
            os.makedirs(self.log_dir, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%Y-%m-%d"), line))
        except OSError:
            pass

    def rule_log_dir(self) -> str | None:
        logs = (self.ruleset.manager.get("logs") or {})
        if logs.get("per_rule", True) is False:
            return None
        d = logs.get("dir") or "logs"
        return d if os.path.isabs(d) else os.path.join(os.path.dirname(self.config_path), d)

    # ---- lifecycle --------------------------------------------------------
    def start(self) -> int:
        self.ruleset.load(force=True)
        if self.ruleset.last_error:
            self.say(self.ruleset.last_error)
            return 2
        self.apply(reason="startup")

        # the console doubles as the single instance lock
        try:
            from .console import ConsoleServer
            self.console = ConsoleServer(self, self.ruleset.console_listen(),
                                         self.ruleset.console_port())
            self.console.serve_in_thread()
            self.say("控制台 http://%s:%d/" % (self.ruleset.console_listen(),
                                              self.ruleset.console_port()))
        except OSError as exc:
            who = self._who_holds(self.ruleset.console_listen(), self.ruleset.console_port())
            if who:
                self.already_running = True
                self.holder = who
                self.say("已经有一个实例在跑（控制台 %s:%d 在响应，程序 %s），本次退出"
                         % (self.ruleset.console_listen(), self.ruleset.console_port(),
                            who.get("exe") or "?"))
            else:
                self.say("控制台端口 %d 被别的程序占用：%s"
                         % (self.ruleset.console_port(), exc))
            self.stop()
            return 3
        return 0

    def _who_holds(self, host: str, port: int) -> dict | None:
        """Our own console answering on the port? Return its /__whoami, else None."""
        try:
            with urllib.request.urlopen("http://%s:%d/__whoami" % (host, port), timeout=1.0) as r:
                doc = json.loads(r.read().decode("utf-8", "replace"))
            return doc if isinstance(doc, dict) and doc.get("app") == "ferry" else None
        except Exception:
            return None

    def stop(self):
        self._stop.set()
        with self._lock:
            for rt in list(self.runtimes.values()):
                self._stop_rule(rt)
            self.runtimes.clear()
        if self.console:
            self.console.stop()
            self.console = None

    def run_forever(self):
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(1.0)

    def tick(self):
        """Reload rules.json when it changes, then keep the servers in sync."""
        if self.ruleset.load():
            self.apply(reason="reload")

    # ---- the diff ---------------------------------------------------------
    def apply(self, reason: str = ""):
        with self._lock:
            wanted: dict[str, Rule] = {r.id: r for r in self.ruleset.rules}
            # stop rules that disappeared
            for rid in list(self.runtimes):
                if rid not in wanted:
                    self.say("删除规则 %s" % rid)
                    self._stop_rule(self.runtimes.pop(rid))

            console_port = self.ruleset.console_port()
            for rid, rule in wanted.items():
                issues = self.ruleset.check(rule)
                errs = errors(issues)
                self._last_issues[rid] = [i.as_dict() for i in issues]

                rt = self.runtimes.get(rid)
                if errs:
                    msg = "；".join(i.message for i in errs[:2])
                    if rt is None:
                        rt = RuleRuntime(rule)
                        self.runtimes[rid] = rt
                    if rt.state == "running":
                        self._stop_rule(rt)
                    rt.rule = rule
                    rt.state, rt.error = "error", msg
                    continue

                if not rule.enabled:
                    if rt and rt.state == "running":
                        self._stop_rule(rt)
                    if rt is None:
                        rt = RuleRuntime(rule)
                        self.runtimes[rid] = rt
                    rt.rule = rule
                    rt.state, rt.error = "disabled", ""
                    continue

                if rt is None:
                    rt = RuleRuntime(rule)
                    self.runtimes[rid] = rt
                    self._start_rule(rt)
                elif rt.state != "running":
                    rt.rule = rule
                    self._start_rule(rt)
                else:
                    # running: only a bind/type/TLS change needs a restart
                    old = rt.rule
                    if ((old.listen, old.port, old.type) != (rule.listen, rule.port, rule.type)
                            or (old.tls.on, old.tls.cert, old.tls.key)
                            != (rule.tls.on, rule.tls.cert, rule.tls.key)):
                        self.say("规则 %s 端口/类型/HTTPS 变化，重启" % rid)
                        self._stop_rule(rt)
                        rt.rule = rule
                        self._start_rule(rt)
                    else:
                        rt.rule = rule                          # hot swap
                        if rt.server:
                            rt.server.rule = rule
        if reason:
            self.say("应用配置（%s）：%d 条规则" % (reason, len(wanted)))

    # ---- one rule ---------------------------------------------------------
    def _start_rule(self, rt: RuleRuntime):
        rule = rt.rule
        try:
            if rule.type == "tcp":
                rt.server = TcpServer(rule, log_dir=self.rule_log_dir())
            else:
                rt.server = RuleServer(rule, ForwardHandler, self.rule_log_dir(),
                                       base_dir=os.path.dirname(self.config_path))
        except OSError as exc:
            code = getattr(exc, "winerror", None) or exc.errno
            rt.state = "error"
            rt.error = ("端口 %d 已被占用" % rule.port) if code in (10048, 98) else str(exc)
            rt.server = None
            self.say("规则 %s 启动失败：%s" % (rule.id, rt.error))
            return
        rt.thread = rt.server.serve_in_thread()
        rt.state, rt.error, rt.started_at = "running", "", time.time()
        self.say("规则 %s 已启动 %s %s:%d → %s"
                 % (rule.id, "HTTPS" if rule.is_tls else rule.type, rule.listen, rule.port,
                    rule.upstream))

    def _stop_rule(self, rt: RuleRuntime):
        if rt.server:
            try:
                rt.server.stop()
            except Exception:
                pass
        rt.server, rt.thread = None, None
        rt.state, rt.started_at = ("disabled" if not rt.rule.enabled else "stopped"), 0.0

    # ---- console side actions --------------------------------------------
    def toggle(self, rule_id: str, enabled: bool) -> dict:
        rule = self.ruleset.get(rule_id)
        if not rule:
            return {"error": "没有这条规则"}
        rule.enabled = enabled
        self.ruleset.save()
        self.apply(reason="toggle %s" % rule_id)
        return self.state()

    def save_rule(self, doc: dict) -> dict:
        """Create or update one rule. Returns {'errors': [...], 'state': {...}}."""
        rule = Rule.from_dict(doc)
        if not rule.id:
            rule.id = self.ruleset.new_id(rule.name)
        issues = self.ruleset.check(rule)
        errs = errors(issues)
        if errs:
            return {"errors": [i.as_dict() for i in errs],
                    "warnings": [i.as_dict() for i in issues if i.level == "warn"]}
        existing = self.ruleset.get(rule.id)
        if existing:
            idx = self.ruleset.rules.index(existing)
            self.ruleset.rules[idx] = rule
        else:
            self.ruleset.rules.append(rule)
        self.ruleset.save()
        self.apply(reason="save %s" % rule.id)
        return {"errors": [], "warnings": [i.as_dict() for i in issues if i.level == "warn"],
                "state": self.state()}

    def delete_rule(self, rule_id: str) -> dict:
        self.ruleset.rules = [r for r in self.ruleset.rules if r.id != rule_id]
        self.ruleset.save()
        self.apply(reason="delete %s" % rule_id)
        return self.state()

    def probe_rule(self, rule_id: str) -> dict:
        rt = self.runtimes.get(rule_id)
        rule = rt.rule if rt else self.ruleset.get(rule_id)
        if not rule:
            return {"error": "没有这条规则"}
        return probe.probe_rule(rule, running=bool(rt and rt.state == "running"))

    def state(self) -> dict:
        with self._lock:
            return {
                "app": "ferry",
                "console": {"listen": self.ruleset.console_listen(),
                            "port": self.ruleset.console_port()},
                "rules": [rt.as_dict() for rt in self.runtimes.values()],
                "issues": self._last_issues,
                "config_error": self.ruleset.last_error,
                "config_path": self.config_path,
                "manager": {k: v for k, v in self.ruleset.manager.items() if k != "console"},
            }
