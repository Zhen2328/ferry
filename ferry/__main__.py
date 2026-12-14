"""Entry point.

    python -m ferry                  run with rules.json beside the package
    python -m ferry --check          only validate the config, exit 1 if broken
    python -m ferry --config X.json  use another file
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading

from . import __version__, dpi, tray, winfocus
from .manager import Manager


def default_config() -> str:
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "rules.json")


def wake_console(port: int) -> bool:
    """问一下已经跑着的实例：有控制台页面开着吗？

    有就让那个页面闪烁提示并返回 True（这次就不开新标签了）；没有返回 False。
    显式绕过系统代理——127.0.0.1 不该经过任何代理。
    """
    try:
        import json as _json
        import urllib.request
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/console/wake" % port, data=b"{}", method="POST",
            headers={"X-Ferry-Wake": "1", "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=2) as resp:
            doc = _json.loads(resp.read().decode("utf-8") or "{}")
        return bool(doc.get("live"))
    except Exception:
        return False


def open_console(port: int) -> None:
    """打开控制台。

    已经开着：让页面闪一下（标题来回跳）**并且把窗口提到最前**，不再开新标签；
    没开：用 Edge / Chrome 的 --app 模式开独立控制台窗口（没标签栏，标题固定
    是「渡口 · 控制台」，下次才找得回来）；浏览器找不到时退回默认浏览器的标签页。
    """
    url = "http://127.0.0.1:%d/" % port
    if wake_console(port) and winfocus.raise_console():
        return                      # 页面已唤醒，窗口也拎到最前了
    # 没有页面，或者页面藏在浏览器后台标签里找不到窗口（窗口标题不是控制台）：
    # 开独立窗口，保证这次一定看得见 —— 找窗口 / 唤醒的活都干完了
    if not winfocus.open_window(url):
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path or ""))


def duplicate_notice(holder_exe: str, mine: str, port: int) -> None:
    """弹一个系统消息框：另一个位置的实例正占着端口，别再默默打开旧控制台了。"""
    text = (
        "渡口已经在另一个位置运行，所以这次从当前路径启动没有生效。\n\n"
        "正在运行：%s\n"
        "当前路径：%s\n\n"
        "本次没有打开控制台。要改用当前这份程序，请先在托盘图标上点「退出」，再重新启动。"
        % (holder_exe or "（未知）", mine or "（未知）")
    )
    try:
        import ctypes
        # MB_OK | MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST
        ctypes.windll.user32.MessageBoxW(None, text, "渡口 · 已有实例在运行", 0x30 | 0x10000 | 0x40000)
    except Exception:
        pass


def main(argv=None) -> int:
    # 必须在任何窗口之前：否则 150% 缩放下托盘菜单会算错位置
    dpi_mode = dpi.enable()

    ap = argparse.ArgumentParser(prog="ferry", description="规则驱动的本地端口转发")
    ap.add_argument("--config", default=None, help="规则文件（默认 rules.json）")
    ap.add_argument("--log-dir", default=None, help="按规则分的日志目录")
    ap.add_argument("--check", action="store_true", help="只校验配置，不起服务")
    ap.add_argument("--no-tray", action="store_true", help="不要托盘图标，纯后台")
    ap.add_argument("--silent", action="store_true",
                    help="启动后不自动打开控制台（开机自启用）")
    ap.add_argument("--verbose", "-v", action="store_true")
    ap.add_argument("--version", action="version", version="ferry " + __version__)
    a = ap.parse_args(argv)

    cfg = a.config or default_config()
    if not os.path.exists(cfg):
        print("找不到配置文件：%s" % cfg, file=sys.stderr)
        return 2

    if a.check:
        from .rules import Ruleset, errors
        rs = Ruleset(cfg)
        rs.load(force=True)
        if rs.last_error:
            print(rs.last_error, file=sys.stderr)
            return 1
        bad = 0
        for rule in rs.rules:
            issues = rs.check(rule)
            errs = errors(issues)
            mark = "OK " if not errs else "ERR"
            print("[%s] %-12s %-5s %s" % (mark, rule.id, rule.type, rule.display()))
            for i in issues:
                print("       %-5s %-14s %s" % (i.level, i.field, i.message))
            bad += len(errs)
        print("\n%d 条规则，%d 个错误" % (len(rs.rules), bad))
        return 1 if bad else 0

    mgr = Manager(cfg, log_dir=a.log_dir, verbose=a.verbose)
    rc = mgr.start()
    if rc:
        # 已经有一个实例在跑：不重复启动。同一个 exe 就把它的控制台开给你看；
        # 如果是另一个位置的副本在跑，弹框说明，绝不悄悄打开旧实例的控制台。
        if rc == 3 and mgr.already_running and not a.silent:
            from .console import _current_exe
            holder = (mgr.holder or {}).get("exe") or ""
            mine = _current_exe()
            if holder and _norm(holder) != _norm(mine):
                mgr.say("端口被另一个位置的实例占用：%s（当前 %s）" % (holder, mine))
                duplicate_notice(holder, mine, mgr.ruleset.console_port())
            else:
                open_console(mgr.ruleset.console_port())
        return rc

    # 双击 exe（无参数）启动成功时把控制台打开；开机自启带 --silent 不弹
    if not a.silent and not a.no_tray:
        open_console(mgr.ruleset.console_port())

    def bye(*_):
        mgr.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, bye)
    try:
        signal.signal(signal.SIGTERM, bye)
    except (AttributeError, ValueError):
        pass

    wants_tray = (not a.no_tray) and \
        bool((mgr.ruleset.manager.get("tray") or {}).get("enabled", True)) and \
        tray.available()

    try:
        if wants_tray:
            mgr.say("托盘已启用（DPI: %s）" % dpi_mode)
            # the tray owns the main thread (it needs a message loop); the
            # manager keeps ticking on its own
            threading.Thread(target=mgr.run_forever, name="manager", daemon=True).start()
            tray.run(mgr)
        else:
            mgr.say("后台运行（无托盘：%s）"
                    % ("已用 --no-tray 关闭" if a.no_tray else "pystray 不可用或配置关闭"))
            mgr.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        mgr.stop()
        print("已停止，端口全部释放")
    return 0


if __name__ == "__main__":
    sys.exit(main())
