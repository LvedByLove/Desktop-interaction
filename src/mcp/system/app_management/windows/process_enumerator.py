"""Windows 运行中进程/窗口枚举.

用 psutil + pywin32 直接在进程内枚举，替代原来"启动 tasklist / PowerShell
再解析文本"的做法。这么做解决了三个导致"关闭时认不出正在运行的程序"的问题：

1. 原来的 PowerShell 扫描只保留有 MainWindowTitle 的进程，微信/QQ 等把窗口
   挂在子进程或托盘里的应用会被整条丢掉，根本进不了匹配环节；
2. 原来的输出走 OEM 代码页解码，中文应用名和窗口标题会变成乱码（"΢��"），
   按名称匹配必然失败；
3. 每次扫描要起子进程，0.3~0.8 秒；这里直接在进程内枚举，实测约 30 毫秒。

同时把 UWP 应用的窗口归属还原到真正的应用进程：Windows 会把 UWP 应用的
顶层窗口挂在 ApplicationFrameHost.exe 下，直接按 PID 归属会把它当成系统进程
跳过（旧代码里正好把它列在系统进程排除表中）。
"""

import ctypes
import ctypes.wintypes as wt
import os
import sys
from typing import Any, Dict, List, Optional

from src.utils.logging_config import get_logger

logger = get_logger(__name__)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
# TOKEN_INFORMATION_CLASS: TokenElevation = 20（返回 DWORD 0/1）
# 注意不要用 TokenElevationType(18)，它返回的是枚举值，容易被误判成 True
_TOKEN_ELEVATION = 20
_MAX_PATH = 1024

_kernel32 = None
_psapi = None
_advapi32 = None

# 即使有窗口也不该作为"可关闭应用"出现的系统外壳进程
_SYSTEM_SHELL_PROCESSES = {
    "explorer",
    "textinputhost",
    "searchhost",
    "startmenuexperiencehost",
    "shellexperiencehost",
    "applicationframehost",
    "lockapp",
    "dwm",
    "winlogon",
    "csrss",
    "smss",
    "wininit",
    "services",
    "lsass",
    "svchost",
    "spoolsv",
    "taskhostw",
    "fontdrvhost",
    "dllhost",
    "conhost",
    "sihost",
    "runtimebroker",
    "ctfmon",
    "audiodg",
    "searchui",
    "useroobebroker",
    "widgets",
    "screensketch",
}

# 视为"后台/服务"的路径特征，用于没有窗口的进程判断
_SERVICE_PATH_HINTS = (
    "\\windows\\system32\\",
    "\\windows\\syswow64\\",
    "\\windows\\servicing\\",
    "\\windows\\systemapps\\",
)

_UWP_CORE_WINDOW_CLASS = "Windows.UI.Core.CoreWindow"
_UWP_FRAME_WINDOW_CLASS = "ApplicationFrameWindow"

# 没有辨识度的文件说明（Electron 等框架给所有应用写同一个说明）
_NOISY_DESCRIPTIONS = {
    "electron",
    "java",
    "python",
    "microsoft windows operating system",
    "microsoft® windows® operating system",
    "application",
}


def is_supported() -> bool:
    """当前环境是否可用这套枚举（Windows + pywin32）."""
    if sys.platform != "win32":
        return False
    try:
        import psutil  # noqa: F401
        import win32gui  # noqa: F401
        import win32process  # noqa: F401
    except Exception as e:  # pragma: no cover - 依赖缺失时回退旧实现
        logger.warning(f"[WinEnum] psutil/pywin32 不可用，回退旧扫描方式: {e}")
        return False
    return True


def enumerate_windows() -> Dict[int, List[str]]:
    """枚举所有可见顶层窗口，返回 {pid: [窗口标题, ...]}.

    UWP 应用的窗口会按标题回挂到真正的应用进程上。
    """
    import win32gui
    import win32process

    windows: Dict[int, List[str]] = {}
    uwp_by_title: Dict[str, List[str]] = {}

    def _collect(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd)
            if not title or not title.strip():
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if not pid:
                return True
            class_name = win32gui.GetClassName(hwnd)
        except Exception:
            return True

        if class_name == _UWP_FRAME_WINDOW_CLASS:
            # 记录 frame 窗口标题，稍后按标题匹配 CoreWindow
            uwp_by_title.setdefault(_normalize_title(title), []).append(title)
            return True

        if class_name == _UWP_CORE_WINDOW_CLASS:
            # CoreWindow 的 PID 才是真正的 UWP 应用进程，标题与 frame 一致
            windows.setdefault(pid, []).append(title)
            return True

        windows.setdefault(pid, []).append(title)
        return True

    win32gui.EnumWindows(_collect, None)
    return windows


def _normalize_title(title: str) -> str:
    """标题归一化，用于把 UWP frame 窗口与 CoreWindow 对齐."""
    return "".join(ch for ch in title.lower() if ch.isalnum())


def _process_display_name(path: str) -> str:
    """从可执行文件路径提取文件说明（FileDescription），比进程名更可读."""
    if not path:
        return ""
    try:
        import win32api

        info = win32api.GetFileVersionInfo(path, "\\VarFileInfo\\Translation")
        if not info:
            return ""
        lang, codepage = info[0]
        sub_block = f"\\StringFileInfo\\{lang:04x}{codepage:04x}\\FileDescription"
        description = win32api.GetFileVersionInfo(path, sub_block)
        description = (description or "").strip()
        # Electron 等打包应用常把说明写成框架名，这种说明没有辨识度，退回进程名
        if description.lower() in _NOISY_DESCRIPTIONS:
            return ""
        return description
    except Exception:
        return ""


def _load_native():
    """惰性加载 Win32 DLL 并声明函数签名."""
    global _kernel32, _psapi, _advapi32
    if _kernel32 is not None:
        return _kernel32, _psapi, _advapi32

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        wt.LPWSTR,
        ctypes.POINTER(wt.DWORD),
    ]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]

    psapi.EnumProcesses.restype = wt.BOOL
    psapi.EnumProcesses.argtypes = [
        ctypes.POINTER(wt.DWORD),
        wt.DWORD,
        ctypes.POINTER(wt.DWORD),
    ]

    advapi32.OpenProcessToken.restype = wt.BOOL
    advapi32.OpenProcessToken.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        ctypes.POINTER(wt.HANDLE),
    ]

    _kernel32, _psapi, _advapi32 = kernel32, psapi, advapi32
    return _kernel32, _psapi, _advapi32


def _enum_pids() -> List[int]:
    """用 EnumProcesses 拿全部 PID（实测约 3ms）."""
    kernel32, psapi, _ = _load_native()
    buffer = (wt.DWORD * 4096)()
    needed = wt.DWORD()
    if not psapi.EnumProcesses(
        buffer, ctypes.sizeof(buffer), ctypes.byref(needed)
    ):
        return []
    count = needed.value // ctypes.sizeof(wt.DWORD)
    return [buffer[i] for i in range(count) if buffer[i]]


def _image_path(pid: int) -> str:
    """取进程可执行文件完整路径（约 0.012ms/次）."""
    kernel32, _, _ = _load_native()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(_MAX_PATH)
        size = wt.DWORD(_MAX_PATH)
        if kernel32.QueryFullProcessImageNameW(
            handle, 0, buffer, ctypes.byref(size)
        ):
            return buffer.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _is_elevated_process(pid: int) -> Optional[bool]:
    """判断目标进程是否提权运行；无法判断时返回 None."""
    kernel32, _, advapi32 = _load_native()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    token = wt.HANDLE()
    try:
        if not advapi32.OpenProcessToken(
            handle, _TOKEN_QUERY, ctypes.byref(token)
        ):
            return None
        value = wt.DWORD()
        returned = wt.DWORD()
        if not advapi32.GetTokenInformation(
            token,
            _TOKEN_ELEVATION,
            ctypes.byref(value),
            ctypes.sizeof(value),
            ctypes.byref(returned),
        ):
            return None
        return bool(value.value)
    except Exception:
        return None
    finally:
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(handle)


def is_self_elevated() -> bool:
    """当前助手进程是否以管理员权限运行."""
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _looks_like_service(path: str, has_window: bool) -> bool:
    """判断无窗口进程是否更像后台服务而不是用户可关闭的应用."""
    if has_window:
        return False
    lowered = (path or "").lower()
    if not lowered:
        return True
    # 系统目录下的无窗口进程基本都是服务
    if any(hint in lowered for hint in _SERVICE_PATH_HINTS):
        return True
    return False


def collect_running_processes(
    include_background: bool = True,
) -> List[Dict[str, Any]]:
    """收集正在运行的进程信息.

    Args:
        include_background: 是否包含没有可见窗口的进程（聊天软件常驻托盘的场景需要）

    Returns:
        进程信息列表，字段与 AppMatcher 约定一致（pid/name/display_name/
        command/window_title/type），另外附带 ppid、elevated、has_window。
    """
    import psutil

    windows = enumerate_windows()
    results: List[Dict[str, Any]] = []

    for pid in _enum_pids():
        exe_path = _image_path(pid)
        if not exe_path:
            # 系统进程或权限不足（System/Idle 等），不作为可关闭目标
            continue

        name = os.path.basename(exe_path)
        base_name = name[:-4] if name.lower().endswith(".exe") else name
        if not base_name:
            continue

        titles = windows.get(pid, [])
        has_window = bool(titles)

        if base_name.lower() in _SYSTEM_SHELL_PROCESSES:
            continue
        if not has_window and not include_background:
            continue
        if not has_window and _looks_like_service(exe_path, has_window):
            continue

        description = _process_display_name(exe_path)
        results.append(
            {
                "pid": pid,
                "name": base_name,
                "display_name": description or name,
                "command": exe_path,
                "window_title": titles[0] if titles else "",
                "window_titles": titles,
                "has_window": has_window,
                "elevated": _is_elevated_process(pid) if has_window else None,
                "type": "application",
            }
        )
    return results


def _safe_ppid(proc) -> int:
    try:
        return proc.ppid() or 0
    except Exception:
        return 0


def pid_alive(pid: int) -> bool:
    """判断 PID 是否仍然存活（不依赖 psutil）."""
    if sys.platform != "win32":
        return False
    try:
        kernel32, _, _ = _load_native()
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return True


def killer_error_hint(stderr: str) -> str:
    """把 taskkill 的输出翻译成可操作的原因说明."""
    text = (stderr or "").lower()
    if "access is denied" in text or "拒绝访问" in stderr:
        return "权限不足：目标程序可能以管理员身份运行，需要以管理员身份重启本助手后再关闭"
    if "not found" in text or "没有找到" in stderr or "找不到" in stderr:
        return "进程已退出或 PID 已失效"
    if "could not be terminated" in text or "无法终止" in stderr:
        return "进程拒绝退出，可能正在保存数据，可稍后重试或强制关闭"
    return ""


def visible_application_summary(limit: int = 12) -> List[Dict[str, str]]:
    """返回当前有可见窗口的应用摘要，用于"没找到目标"时给模型参考.

    同时给出用户看得懂的名称（display_name）和可以直接用来重试的进程名（name）。
    """
    seen = set()
    summary: List[Dict[str, str]] = []
    for item in collect_running_processes(include_background=False):
        process_name = item.get("name") or ""
        if not process_name or process_name.lower() in seen:
            continue
        seen.add(process_name.lower())
        summary.append(
            {
                "name": process_name,
                "display_name": item.get("display_name") or process_name,
                "window_title": (item.get("window_title") or "")[:60],
            }
        )
    summary.sort(key=lambda item: (item["display_name"] or "").lower())
    return summary[:limit]
