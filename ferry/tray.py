"""Tray icon: the icon colour is the overall state, the menu is the quick switch.

pystray is pure ctypes on Windows (no pywin32), and the images are drawn at
runtime, so the build needs no icon assets - if it ever has to ship without
pystray, everything still runs headless.
"""
from __future__ import annotations

import functools
import os
import sys
import unicodedata
import threading
import webbrowser

from PIL import Image, ImageDraw

from . import winfocus

# overall state -> background colour
COLORS = {
    "ok":   (47, 111, 237),     # blue: all running rules are healthy
    "off":  (154, 164, 178),    # grey: nothing enabled
    "warn": (224, 161, 6),      # amber: something is unreachable
    "err":  (217, 48, 37),      # red: a rule is misconfigured
}
# 只在非“运行中”时追加后缀：运行中由左侧勾选标记表达，省一半宽度
SHORT = {"disabled": "停用", "stopped": "停止", "error": "错误"}
BRAND = "渡口"


def _cols(text: str) -> int:
    """Display columns: a Chinese char is two columns wide."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in (text or ""))


def _pad(text: str, width: int) -> str:
    """Pad by display columns: a Chinese char is two columns wide."""
    text = text or ""
    used = _cols(text)
    if used > width:
        cut, w = "", 0
        for c in text:
            cw = 2 if unicodedata.east_asian_width(c) in "WF" else 1
            if w + cw > width - 1:
                break
            cut, w = cut + c, w + cw
        return cut + "…"
    return text + " " * (width - used)


def icon_image(state: str = "ok", size: int = 256) -> Image.Image:
    """A rounded square with a pair of opposed arrows (⇄)."""
    bg = COLORS.get(state, COLORS["ok"])
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m = int(size * 0.06)
    d.rounded_rectangle([m, m, size - m, size - m], radius=int(size * 0.22), fill=bg)

    s = size / 256.0
    def P(x, y):
        return (x * s, y * s)

    w = max(1, int(20 * s))
    white = (255, 255, 255, 255)
    d.line([P(64, 104), P(176, 104)], fill=white, width=w)
    d.polygon([P(198, 104), P(160, 78), P(160, 130)], fill=white)
    d.line([P(192, 152), P(80, 152)], fill=white, width=w)
    d.polygon([P(58, 152), P(96, 126), P(96, 178)], fill=white)
    return img


# --------------------------------------------------------------------------- #
# autostart (a .vbs in the Startup folder - no admin, no COM)                   #
# --------------------------------------------------------------------------- #
VBS = """' Start 渡口 (ferry) at logon, silently. Managed by the tray / console.
' A second copy exits on its own: the console port (18210) is the instance lock.
Option Explicit

Dim shell, exe
exe = "%(exe)s"

Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = "%(cwd)s"
shell.Run Chr(34) & exe & Chr(34) & " --silent", 0, False
"""


def startup_dir() -> str:
    return os.path.join(os.environ.get("APPDATA", ""),
                        r"Microsoft\Windows\Start Menu\Programs\Startup")


def startup_vbs() -> str:
    return os.path.join(startup_dir(), "ferry.vbs")


def autostart_on() -> bool:
    return os.path.exists(startup_vbs())


def set_autostart(on: bool) -> tuple[bool, str]:
    """Returns (ok, message). On enables a silent launch at logon."""
    try:
        path = startup_vbs()
        if not on:
            if os.path.exists(path):
                os.remove(path)
            return True, "已关闭开机自启"
        exe = os.path.abspath(sys.executable if getattr(sys, "frozen", False)
                              else os.path.join(os.path.dirname(os.path.dirname(
                                  os.path.abspath(__file__))), "run.py"))
        os.makedirs(startup_dir(), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(VBS % {"exe": exe, "cwd": os.path.dirname(exe)})
        return True, "已开启开机自启（%s）" % path
    except OSError as exc:
        return False, "设置失败：%s" % exc


# --------------------------------------------------------------------------- #
# tray                                                                          #
# --------------------------------------------------------------------------- #
class Tray:
    def __init__(self, manager):
        self.mgr = manager
        self._stop = threading.Event()
        # (状态色, tooltip) 上一次真正写进托盘的值 —— 没变就不重绘，
        # 否则每 2 秒白画一次 256px 图标（空闲约 0.8% 单核）
        self._last = (None, None)

    # ---- helpers ----------------------------------------------------------
    def _state(self) -> dict:
        try:
            return self.mgr.state()
        except Exception:
            return {"rules": [], "console": {"port": 0}}

    def _overall(self, rules) -> str:
        if not rules:
            return "off"
        if any(r["state"] == "error" for r in rules):
            return "err"
        running = [r for r in rules if r["state"] == "running"]
        if not running:
            return "off"
        if any(r["state"] == "stopped" for r in rules):
            return "warn"
        return "ok"

    def _title(self, rules) -> str:
        if not rules:
            return BRAND + " · 没有规则"
        running = sum(1 for r in rules if r["state"] == "running")
        bad = sum(1 for r in rules if r["state"] == "error")
        text = "%s · %d/%d 运行中" % (BRAND, running, len(rules))
        return text + ("，%d 条有错" % bad if bad else "")

    # ---- actions ----------------------------------------------------------
    def _open_console(self, *_):
        port = self._state().get("console", {}).get("port") or 18210
        console = getattr(self.mgr, "console", None)
        if console is not None and console.wake() and winfocus.raise_console():
            return                      # 页面闪一下 + 窗口拎到最前，够了
        url = "http://127.0.0.1:%d/" % port
        if not winfocus.open_window(url):   # 没开着 / 找不到窗口：独立控制台窗口
            webbrowser.open(url)

    def _open_logs(self, *_):
        path = self.mgr.log_dir
        os.makedirs(path, exist_ok=True)
        os.startfile(path)          # noqa: S606 - local folder, user asked for it

    def _open_dir(self, *_):
        os.startfile(os.path.dirname(os.path.abspath(
            sys.executable if getattr(sys, "frozen", False) else __file__)))

    def _toggle(self, rule_id: str, currently_on: bool, *_):
        self.mgr.toggle(rule_id, not currently_on)
        self._refresh_icon()

    def _all(self, enabled: bool, *_):
        for rt in list(self.mgr.runtimes.values()):
            rt.rule.enabled = enabled
        # rules that are not running yet live only in the ruleset
        for rule in self.mgr.ruleset.rules:
            rule.enabled = enabled
        self.mgr.ruleset.save()
        self.mgr.apply(reason="tray all=%s" % enabled)
        self._refresh_icon()

    def _autostart(self, *_):
        set_autostart(not autostart_on())
        self._refresh_icon()

    def _silent(self, *_):
        mgr = self.mgr.ruleset.manager.setdefault("autostart", {})
        mgr["silent"] = not mgr.get("silent", True)
        self.mgr.ruleset.save()

    def _quit(self, icon=None, *_):
        self.mgr.stop()
        # pystray 菜单会传 icon 进来；程序里直接调用时用 self.icon 兜底
        icon = icon or getattr(self, "icon", None)
        if icon:
            icon.stop()
        self._stop.set()

    # ---- menu -------------------------------------------------------------
    def _rule_menu(self):
        import pystray
        rules = self._state().get("rules", [])
        if not rules:
            yield pystray.MenuItem("（没有规则）", None, enabled=False)
            return
        # 只按本菜单里最长的名字对齐，且限宽 —— 以前固定 18 列，一条长名字
        # 会把整列都撑开，看起来特别长
        names = [r["name"] or r["id"] for r in rules]
        width = max(4, min(max(_cols(n) for n in names) + 1, 13))
        for r in rules:
            state = r["state"]
            label = "%s %5d" % (_pad(r["name"] or r["id"], width), r["port"])
            if state != "running":       # 运行中已由勾选标记表达
                label += "  " + SHORT.get(state, state)
            yield pystray.MenuItem(
                label,
                functools.partial(self._toggle, r["id"], r["enabled"]),
                checked=(lambda item, st=state: st == "running"),
                enabled=state != "error")

    def menu(self):
        import pystray
        MI, MS = pystray.MenuItem, pystray.Menu.SEPARATOR
        return pystray.Menu(
            MI("打开控制台", self._open_console, default=True),
            MS,
            MI("转发规则", pystray.Menu(self._rule_menu)),
            MI("全部启用", functools.partial(self._all, True)),
            MI("全部停用", functools.partial(self._all, False)),
            MS,
            MI("开机自启", self._autostart, checked=lambda _: autostart_on()),
            MS,
            MI("打开日志", self._open_logs),
            MI("打开程序目录", self._open_dir),
            MS,
            MI("退出", self._quit),
        )

    # ---- run --------------------------------------------------------------
    def _refresh_icon(self):
        rules = self._state().get("rules", [])
        state = self._overall(rules)
        title = self._title(rules)
        if (state, title) == self._last:
            return                      # 状态没变：不重画、不调 Win32
        try:
            if state != self._last[0]:
                self.icon.icon = icon_image(state)
            if title != self._last[1]:
                self.icon.title = title
        except Exception:
            pass
        self._last = (state, title)

    def _pulse(self):
        while not self._stop.wait(2.0):
            self._refresh_icon()

    def run(self):
        import pystray
        rules = self._state().get("rules", [])
        state, title = self._overall(rules), self._title(rules)
        self.icon = pystray.Icon("ferry", icon_image(state), title, self.menu())
        self._last = (state, title)     # 首次绘制已做，别让第一次 pulse 重复
        threading.Thread(target=self._pulse, name="tray-pulse", daemon=True).start()
        self.icon.run()
        self._stop.set()


def available() -> bool:
    try:
        import pystray  # noqa: F401
        return True
    except Exception:
        return False


def run(manager) -> None:
    Tray(manager).run()
