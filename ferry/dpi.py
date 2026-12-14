"""Windows DPI 感知（必须在任何窗口/DC 创建之前调用）。

PyInstaller 的 bootloader 不带 manifest，进程默认是 DPI-unaware。在 125%/150%
缩放下 Windows 会对这类进程做坐标虚拟化：屏幕尺寸被报成缩小后的值，
GetCursorPos 返回的也是虚拟坐标，pystray 据此算出的菜单弹出点会被二次缩放，
菜单于是飘到屏幕中部或边缘，离托盘图标很远。

声明 per-monitor-v2 之后，进程直接拿物理像素，菜单位置才准。
"""
from __future__ import annotations

import ctypes
import sys


def enable() -> str:
    """声明 DPI 感知，返回实际生效的级别（写进日志便于核对）。"""
    if sys.platform != "win32":
        return "n/a"

    u32 = ctypes.windll.user32

    # Win10 1703+：DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
    try:
        fn = u32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = ctypes.c_bool
        if fn(ctypes.c_void_p(-4)):
            return "per-monitor-v2"
    except (AttributeError, OSError):
        pass

    # Win8.1+：PROCESS_PER_MONITOR_DPI_AWARE = 2
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
            return "per-monitor"
    except (AttributeError, OSError):
        pass

    # Vista+ 兜底：系统级 DPI 感知
    try:
        if u32.SetProcessDPIAware():
            return "system"
    except (AttributeError, OSError):
        pass

    return "unaware"
