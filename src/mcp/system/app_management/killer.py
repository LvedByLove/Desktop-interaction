"""统一的应用程序关闭器.

根据系统自动选择对应的关闭器实现
"""

import asyncio
import json
import platform
from typing import Any, Dict, List

from src.utils.logging_config import get_logger

from .utils import AppMatcher

logger = get_logger(__name__)

# 匹配阈值（0-100）：低于该分数不认为是要找的应用
_MATCH_THRESHOLD = 50
# 存在强匹配时，只关闭强匹配的进程，避免误关同家族的其他产品
_STRONG_MATCH_THRESHOLD = 70


async def kill_application(args: Dict[str, Any]) -> str:
    """关闭应用程序.

    Args:
        args: 包含应用程序名称的参数字典
            - app_name: 应用程序名称
            - force: 是否强制关闭（可选，默认False）

    Returns:
        str: JSON 格式的结果。失败时会带上原因和当前在运行的应用，
             便于模型向用户解释或换个名称重试。
    """
    try:
        app_name = args["app_name"]
        force = args.get("force", False)
        logger.info(f"[AppKiller] 尝试关闭应用程序: {app_name}, 强制关闭: {force}")

        # 首先尝试通过扫描找到正在运行的应用程序
        running_apps = await _find_running_applications(app_name)

        if not running_apps:
            logger.warning(f"[AppKiller] 未找到正在运行的应用程序: {app_name}")
            return _failure_result(
                app_name,
                f"没有找到正在运行的「{app_name}」。可能是名称不一致、程序已经退出，"
                "或者它是常驻托盘的后台程序。",
            )

        # 按系统选择关闭策略
        system = platform.system()
        if system == "Windows":
            result = await asyncio.to_thread(
                _kill_windows_app_group, running_apps, app_name, force
            )
        else:
            result = await asyncio.to_thread(
                _kill_other_platform, running_apps, force, system
            )

        return _build_result(app_name, running_apps, result, force, system)

    except KeyError:
        logger.error("[AppKiller] 缺少app_name参数")
        return json.dumps(
            {"success": False, "message": "缺少 app_name 参数"},
            ensure_ascii=False,
        )
    except Exception as e:
        logger.error(f"[AppKiller] 关闭应用程序时出错: {e}", exc_info=True)
        return json.dumps(
            {"success": False, "message": f"关闭应用程序时出错: {e}"},
            ensure_ascii=False,
        )


def _build_result(
    app_name: str,
    running_apps: List[Dict[str, Any]],
    result: Dict[str, Any],
    force: bool,
    system: str,
) -> str:
    """把各平台的关闭结果统一成给模型看的 JSON."""
    success = bool(result.get("success"))
    closed_pids = result.get("closed_pids") or []
    remaining_pids = result.get("remaining_pids") or []
    method = result.get("method") or "none"

    payload: Dict[str, Any] = {
        "success": success,
        "app_name": app_name,
        "matched_processes": len(running_apps),
        "closed_processes": len(closed_pids),
        "method": method,
    }

    if success:
        payload["message"] = f"已关闭「{app_name}」"
        logger.info(f"[AppKiller] 成功关闭 {app_name}: {payload['message']}")
        return json.dumps(payload, ensure_ascii=False)

    # 失败时补充可操作的原因
    remaining_apps = [
        app for app in running_apps if app.get("pid") in set(remaining_pids)
    ]
    elevated = [app for app in remaining_apps if app.get("elevated")]
    has_window = [app for app in remaining_apps if app.get("has_window")]

    if elevated:
        payload["reason"] = "权限不足"
        payload["message"] = (
            f"「{app_name}」以管理员身份运行，当前助手权限不够，无法关闭。"
            "请以管理员身份重启助手，或让用户手动关闭。"
        )
    elif has_window and not force:
        payload["reason"] = "可能需要用户确认"
        payload["message"] = (
            f"已向「{app_name}」发送关闭请求，但它仍未退出，"
            "通常是在等待用户确认（例如提示保存文件）。"
            "可以稍后再检查一次，或确认用户希望强制关闭。"
        )
    elif remaining_pids:
        payload["reason"] = "进程未退出"
        payload["message"] = f"「{app_name}」的进程仍在运行，未能关闭。"
    else:
        payload["reason"] = "未知"
        payload["message"] = f"关闭「{app_name}」失败。"

    payload["remaining_pids"] = remaining_pids
    logger.warning(f"[AppKiller] 关闭失败 {app_name}: {payload['message']}")
    return json.dumps(payload, ensure_ascii=False)


def _failure_result(app_name: str, message: str) -> str:
    """没有匹配到任何进程时的返回内容，附带当前有窗口的应用供模型参考."""
    payload: Dict[str, Any] = {
        "success": False,
        "app_name": app_name,
        "matched_processes": 0,
        "reason": "未找到运行中的程序",
        "message": message,
    }

    if platform.system() == "Windows":
        try:
            from .windows import process_enumerator

            if process_enumerator.is_supported():
                payload["running_applications"] = (
                    process_enumerator.visible_application_summary()
                )
                payload["message"] += " 当前有窗口的程序见 running_applications。"
        except Exception as e:
            logger.debug(f"[AppKiller] 获取运行中应用摘要失败: {e}")

    return json.dumps(payload, ensure_ascii=False)


def _kill_other_platform(
    running_apps: List[Dict[str, Any]], force: bool, system: str
) -> Dict[str, Any]:
    """macOS / Linux 的逐个关闭策略，结果结构与 Windows 保持一致."""
    closed_pids: List[int] = []
    remaining_pids: List[int] = []

    for app in running_apps:
        pid = app.get("pid")
        if not pid:
            continue
        if _kill_app_sync(app, force, system):
            closed_pids.append(pid)
            logger.info(
                f"[AppKiller] 成功关闭应用程序: {app.get('name')} (PID: {pid})"
            )
        else:
            remaining_pids.append(pid)
            logger.warning(
                f"[AppKiller] 关闭应用程序失败: {app.get('name')} (PID: {pid})"
            )

    return {
        "success": bool(closed_pids) and not remaining_pids,
        "method": "forced" if force else "graceful",
        "closed_pids": closed_pids,
        "remaining_pids": remaining_pids,
    }


async def list_running_applications(args: Dict[str, Any]) -> str:
    """列出所有正在运行的应用程序.

    Args:
        args: 包含列出参数的字典
            - filter_name: 过滤应用程序名称（可选）

    Returns:
        str: JSON格式的运行中应用程序列表
    """
    try:
        filter_name = args.get("filter_name", "")
        logger.info(f"[AppKiller] 开始列出正在运行的应用程序，过滤条件: {filter_name}")

        # 使用线程池执行扫描，避免阻塞事件循环
        apps = await asyncio.to_thread(_list_running_apps_sync, filter_name)

        result = {
            "success": True,
            "total_count": len(apps),
            "applications": apps,
            "message": f"找到 {len(apps)} 个正在运行的应用程序",
        }

        logger.info(f"[AppKiller] 列出完成，找到 {len(apps)} 个正在运行的应用程序")
        return json.dumps(result, ensure_ascii=False, indent=2)

    except Exception as e:
        error_msg = f"列出运行中应用程序失败: {str(e)}"
        logger.error(f"[AppKiller] {error_msg}", exc_info=True)
        return json.dumps(
            {
                "success": False,
                "total_count": 0,
                "applications": [],
                "message": error_msg,
            },
            ensure_ascii=False,
        )


async def _find_running_applications(app_name: str) -> List[Dict[str, Any]]:
    """查找正在运行的匹配应用程序.

    Args:
        app_name: 要查找的应用程序名称

    Returns:
        匹配的正在运行应用程序列表
    """
    try:
        # 获取所有正在运行的应用程序
        all_apps = await asyncio.to_thread(_list_running_apps_sync, "")

        # 用统一匹配器找到所有相关进程（同一应用的多个进程一起处理）
        scored = []
        for app in all_apps:
            score = AppMatcher.match_application(app_name, app)
            if score >= _MATCH_THRESHOLD:
                scored.append((score, app))

        scored.sort(key=lambda item: item[0], reverse=True)
        matched_apps = [app for _, app in scored]

        # 只保留最佳匹配的应用：避免"关闭 QQ"把 QQ 音乐等旁系进程一起关掉
        best_score = scored[0][0] if scored else 0
        if best_score >= _STRONG_MATCH_THRESHOLD:
            filtered = [
                app
                for _, app in scored
                if AppMatcher.match_application(app_name, app) >= _STRONG_MATCH_THRESHOLD
            ]
            matched_apps = filtered

        logger.info(f"[AppKiller] 找到 {len(matched_apps)} 个匹配的运行应用")
        return matched_apps

    except Exception as e:
        logger.warning(f"[AppKiller] 查找运行中应用程序时出错: {e}")
        return []


def _list_running_apps_sync(filter_name: str = "") -> List[Dict[str, Any]]:
    """同步列出正在运行的应用程序.

    Args:
        filter_name: 过滤应用程序名称

    Returns:
        正在运行的应用程序列表
    """
    system = platform.system()

    if system == "Darwin":  # macOS
        from .mac.killer import list_running_applications

        return list_running_applications(filter_name)
    elif system == "Windows":  # Windows
        from .windows.killer import list_running_applications

        return list_running_applications(filter_name)
    elif system == "Linux":  # Linux
        from .linux.killer import list_running_applications

        return list_running_applications(filter_name)
    else:
        logger.warning(f"[AppKiller] 不支持的操作系统: {system}")
        return []


def _kill_app_sync(app: Dict[str, Any], force: bool, system: str) -> bool:
    """同步关闭应用程序.

    Args:
        app: 应用程序信息
        force: 是否强制关闭
        system: 操作系统类型

    Returns:
        bool: 关闭是否成功
    """
    try:
        pid = app.get("pid")
        if not pid:
            return False

        if system == "Windows":
            from .windows.killer import kill_application

            return kill_application(pid, force)
        elif system == "Darwin":  # macOS
            from .mac.killer import kill_application

            return kill_application(pid, force)
        elif system == "Linux":  # Linux
            from .linux.killer import kill_application

            return kill_application(pid, force)
        else:
            logger.error(f"[AppKiller] 不支持的操作系统: {system}")
            return False

    except Exception as e:
        logger.error(f"[AppKiller] 同步关闭应用程序失败: {e}")
        return False


def _kill_windows_app_group(
    apps: List[Dict[str, Any]], app_name: str, force: bool
) -> Dict[str, Any]:
    """Windows系统的分组关闭策略.

    Args:
        apps: 匹配的应用程序进程列表
        app_name: 应用程序名称
        force: 是否强制关闭

    Returns:
        关闭结果字典（见 windows.killer.kill_application_group）
    """
    try:
        from .windows.killer import kill_application_group

        return kill_application_group(apps, app_name, force)
    except Exception as e:
        logger.error(f"[AppKiller] Windows分组关闭失败: {e}")
        return {
            "success": False,
            "method": "none",
            "closed_pids": [],
            "remaining_pids": [app.get("pid") for app in apps if app.get("pid")],
        }


def get_system_killer():
    """根据当前系统获取对应的关闭器模块.

    Returns:
        对应系统的关闭器模块
    """
    system = platform.system()

    if system == "Darwin":  # macOS
        from .mac import killer

        return killer
    elif system == "Windows":  # Windows
        from .windows import killer

        return killer
    elif system == "Linux":  # Linux
        from .linux import killer

        return killer
    else:
        logger.warning(f"[AppKiller] 不支持的系统: {system}")
        return None
