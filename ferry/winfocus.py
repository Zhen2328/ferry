"""把已经开着的控制台窗口拎回最前面（纯 Win32 / ctypes，不引第三方依赖）。

网页里的 window.focus() 只能"请求"自己标签页的焦点，浏览器不会因此把窗口
提到前台。只有本机进程调用 SetForegroundWindow 才靠得住，所以这件事放在
进程里做：

    raise_console()   找到标题里带「渡口 · 控制台」的窗口，还原并激活
    open_window(url)  用 Edge / Chrome 的 --app 模式开一个独立控制台窗口
                      （没有标签栏，标题永远是页面标题，下次才找得回来）
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

SW_SHOW = 5
SW_RESTORE = 9
VK_MENU = 0x12
KEYEVENTF_KEYUP = 2
WM_CLOSE = 0x0010


def _window_titles() -> list[tuple[int, str]]:
    """所有可见、有标题的顶层窗口 (hwnd, title)。"""
    out: list[tuple[int, str]] = []
    proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value
            if "渡口" in title and "控制台" in title:
                out.append((hwnd, title))
        except Exception:
            pass
        return True

    user32.EnumWindows(proc_type(cb), 0)
    return out


def find_console_windows() -> list[tuple[int, str]]:
    """标题里同时有「渡口」「控制台」的窗口：浏览器标签页窗口或者 --app 窗口。

    闪烁时标题是「🔔 渡口 · 控制台」，同样命中。
    """
    return _window_titles()


def _activate(hwnd: int, fg_hwnd: int, cur_tid: int) -> None:
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)
    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    if attached:
        user32.AttachThreadInput(fg_tid, cur_tid, False)


def raise_console() -> bool:
    """把控制台窗口提到最前（最小化会先还原）。成功返回 True。"""
    for hwnd, _title in find_console_windows():
        cur_tid = kernel32.GetCurrentThreadId()
        fg = user32.GetForegroundWindow()
        if fg == hwnd:
            return True
        _activate(hwnd, fg, cur_tid)
        if user32.GetForegroundWindow() == hwnd:
            return True
        # 前台锁没放行时的老办法：模拟一次 Alt 按键，系统就当"刚有输入"了
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        _activate(hwnd, user32.GetForegroundWindow(), cur_tid)
        if user32.GetForegroundWindow() == hwnd:
            return True
        try:
            user32.SwitchToThisWindow(hwnd, True)
        except Exception:
            pass
        if user32.GetForegroundWindow() == hwnd:
            return True
    return False


def close_window(hwnd: int) -> None:
    try:
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    except Exception:
        pass


def _browser_exe() -> str | None:
    """找 Edge / Chrome 的主程序（--app 模式要用）。"""
    import winreg  # 仅 Windows

    cands: list[str] = []
    for base in (os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("ProgramFiles"),
                 os.environ.get("LOCALAPPDATA")):
        if not base:
            continue
        cands.append(os.path.join(base, r"Microsoft\Edge\Application\msedge.exe"))
        cands.append(os.path.join(base, r"Google\Chrome\Application\chrome.exe"))
    for path in cands:
        if os.path.isfile(path):
            return path
    # 注册表 App Paths 兜底（装在别处的浏览器）
    for name in ("msedge.exe", "chrome.exe"):
        try:
            with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\\" + name) as key:
                exe, _ = winreg.QueryValueEx(key, "")
                if exe and os.path.isfile(exe):
                    return exe
        except OSError:
            continue
    return None


def open_window(url: str, size: str = "1020,780") -> bool:
    """用浏览器 --app 模式开一个独立控制台窗口；找不到浏览器返回 False。"""
    exe = _browser_exe()
    if not exe:
        return False
    try:
        subprocess.Popen([exe, "--app=" + url, "--window-size=" + size],
                         close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return True
    except Exception:
        return False
