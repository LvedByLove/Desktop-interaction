"""Windows系统应用程序关闭器.

提供Windows平台下的应用程序关闭功能。

关闭过程分三步，每一步都用真实进程状态确认结果，而不是只看 taskkill 的退出码：

1. 优雅关闭：向目标进程的顶层窗口发送 WM_CLOSE（相当于用户点关闭按钮），
   应用有机会保存数据、执行退出流程；
2. 等待退出：轮询确认进程是否真的消失（最多等待 2.5 秒）；
3. 强制关闭：只有调用方明确要求强制关闭时，才用 taskkill /F /T 结束进程树。

旧实现直接用 `taskkill /IM 名字.exe` 并按退出码判断成败，会出现两类误报：
应用弹了"是否保存"对话框没退出也报成功，以及窗口属于子进程时整条落空。
"""

import json
import subprocess
from typing import Any, Dict, List

from src.utils.logging_config import get_logger
from src.utils.subprocess_utils import run_hidden

from ..utils import AppMatcher
from . import process_enumerator

logger = get_logger(__name__)

# 优雅关闭的等待时间（秒）
_GRACEFUL_CLOSE_TIMEOUT = 2.5
_FORCE_CLOSE_TIMEOUT = 3.0

# 匹配阈值：低于该分数不认为是用户要找的应用
_MATCH_THRESHOLD = 50


def list_running_applications(filter_name: str = "") -> List[Dict[str, Any]]:
    """列出Windows上正在运行的应用程序.

    Args:
        filter_name: 可选的应用名称过滤条件

    Returns:
        匹配的进程信息列表
    """
    if process_enumerator.is_supported():
        apps = _list_with_native_api()
    else:
        logger.warning("[WindowsKiller] 原生枚举不可用，回退到 PowerShell 扫描")
        apps = _list_with_powershell()

    if filter_name:
        apps = [
            app
            for app in apps
            if AppMatcher.match_application(filter_name, app) >= _MATCH_THRESHOLD
        ]
        apps.sort(
            key=lambda app: AppMatcher.match_application(filter_name, app),
            reverse=True,
        )

    return _deduplicate_and_sort_apps(apps)


def _list_with_native_api() -> List[Dict[str, Any]]:
    """用 psutil/win32 原生枚举（约 25ms）."""
    try:
        apps = process_enumerator.collect_running_processes(include_background=True)
        logger.debug(f"[WindowsKiller] 原生枚举到 {len(apps)} 个进程")
        return apps
    except Exception as e:
        logger.error(f"[WindowsKiller] 原生枚举失败: {e}")
        return []


def _list_with_powershell() -> List[Dict[str, Any]]:
    """PowerShell 备用扫描（原生枚举不可用时）."""
    apps: List[Dict[str, Any]] = []
    powershell_script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-Process | Where-Object { $_.MainWindowTitle } | "
        "Select-Object Id, ProcessName, MainWindowTitle, Path | ConvertTo-Json"
    )

    try:
        result = run_hidden(
            ["powershell", "-NoProfile", "-Command", powershell_script],
            capture_output=True,
            text=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0 or not result.stdout.strip():
            return apps

        process_data = json.loads(result.stdout)
        if isinstance(process_data, dict):
            process_data = [process_data]

        for proc in process_data:
            proc_name = proc.get("ProcessName", "")
            pid = proc.get("Id", 0)
            if not proc_name or not pid:
                continue
            window_title = proc.get("MainWindowTitle", "")
            exe_path = proc.get("Path") or ""
            apps.append(
                {
                    "pid": int(pid),
                    "name": proc_name,
                    "display_name": proc_name,
                    "command": exe_path or f"{proc_name}.exe",
                    "window_title": window_title or "",
                    "window_titles": [window_title] if window_title else [],
                    "has_window": bool(window_title),
                    "type": "application",
                }
            )
    except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
        logger.warning(f"[WindowsKiller] PowerShell进程扫描失败: {e}")
    except json.JSONDecodeError as e:
        logger.warning(f"[WindowsKiller] PowerShell JSON解析失败: {e}")

    return apps


def kill_application_group(
    apps: List[Dict[str, Any]],
    app_name: str,
    force: bool,
) -> Dict[str, Any]:
    """按分组关闭Windows应用程序.

    Args:
        apps: 匹配到的应用程序进程列表
        app_name: 用户请求的应用名称
        force: 是否强制关闭

    Returns:
        关闭结果字典:
            - success: 是否确实已关闭
            - method: "graceful" / "forced" / "none"
            - closed_pids: 已确认退出的 PID
            - remaining_pids: 仍在运行的 PID
    """
    pids = [int(app["pid"]) for app in apps if app.get("pid")]
    if not pids:
        return {"success": False, "method": "none", "closed_pids": [], "remaining_pids": []}

    logger.info(
        f"[WindowsKiller] 开始关闭 {app_name}，共 {len(pids)} 个进程，强制关闭={force}"
    )

    elevated = [app for app in apps if app.get("elevated")]
    if elevated and not process_enumerator.is_self_elevated():
        logger.warning(
            f"[WindowsKiller] {len(elevated)} 个目标进程以管理员权限运行，"
            "当前助手未提权，可能无法关闭"
        )

    # 1. 优雅关闭
    _post_close_to_windows(pids)
    remaining = _wait_until_exited(pids, _GRACEFUL_CLOSE_TIMEOUT)
    if not remaining:
        logger.info(f"[WindowsKiller] 优雅关闭成功: {app_name}")
        return {
            "success": True,
            "method": "graceful",
            "closed_pids": pids,
            "remaining_pids": [],
        }

    # 2. 强制关闭（仅在明确要求时）
    if force:
        _force_kill(remaining)
        still_running = _wait_until_exited(remaining, _FORCE_CLOSE_TIMEOUT)
        return {
            "success": not still_running,
            "method": "forced",
            "closed_pids": [pid for pid in pids if pid not in still_running],
            "remaining_pids": still_running,
        }

    logger.info(
        f"[WindowsKiller] 优雅关闭未完成: {app_name}，仍在运行的 PID: {remaining}"
    )
    return {
        "success": False,
        "method": "graceful",
        "closed_pids": [pid for pid in pids if pid not in remaining],
        "remaining_pids": remaining,
    }


def kill_application(pid: int, force: bool) -> bool:
    """
    在Windows上关闭单个应用程序.
    """
    result = kill_application_group(
        [{"pid": pid, "name": str(pid)}], f"PID {pid}", force
    )
    return bool(result.get("success"))


def _post_close_to_windows(pids: List[int]) -> int:
    """向目标进程的可见顶层窗口发送 WM_CLOSE，返回发送数量."""
    if not pids:
        return 0
    try:
        import win32con
        import win32gui
        import win32process
    except Exception as e:
        logger.debug(f"[WindowsKiller] win32gui 不可用，跳过窗口关闭: {e}")
        return 0

    target = set(pids)
    sent = {"count": 0}

    def _callback(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid not in target:
                return True
            if not win32gui.GetWindowText(hwnd):
                return True
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            sent["count"] += 1
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_callback, None)
    except Exception as e:
        logger.debug(f"[WindowsKiller] 发送 WM_CLOSE 失败: {e}")
        return 0

    logger.debug(f"[WindowsKiller] 已向 {sent['count']} 个窗口发送 WM_CLOSE")
    return sent["count"]


def _force_kill(pids: List[int]) -> None:
    """用 taskkill /F /T 强制结束进程树."""
    for pid in pids:
        try:
            result = run_hidden(
                ["taskkill", "/PID", str(pid), "/F", "/T"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                hint = process_enumerator.killer_error_hint(result.stderr or "")
                logger.warning(
                    f"[WindowsKiller] 强制关闭失败 PID {pid}: "
                    f"{(result.stderr or '').strip()} {hint}"
                )
        except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
            logger.warning(f"[WindowsKiller] 强制关闭异常 PID {pid}: {e}")


def _wait_until_exited(pids: List[int], timeout: float) -> List[int]:
    """轮询等待进程退出，返回仍然存活的 PID 列表."""
    import time

    alive = list(pids)
    deadline = time.time() + timeout
    while alive and time.time() < deadline:
        alive = [pid for pid in alive if _pid_exists(pid)]
        if not alive:
            break
        time.sleep(0.15)
    return alive


def _pid_exists(pid: int) -> bool:
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:
        return process_enumerator.pid_alive(pid)


def _deduplicate_and_sort_apps(apps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    去重并排序应用程序列表.
    """
    seen_pids = set()
    unique_apps = []
    for app in apps:
        pid = app.get("pid")
        if pid in seen_pids:
            continue
        seen_pids.add(pid)
        unique_apps.append(app)

    unique_apps.sort(
        key=lambda x: (not x.get("has_window", False), (x.get("name") or "").lower())
    )

    logger.debug(f"[WindowsKiller] 进程扫描完成，去重后 {len(unique_apps)} 个应用")
    return unique_apps
