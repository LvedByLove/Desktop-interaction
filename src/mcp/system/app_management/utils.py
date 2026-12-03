"""应用程序管理通用工具.

提供统一的应用程序匹配、查找和缓存功能
"""

import platform
import re
import time
from typing import Any, Dict, List, Optional

from src.utils.logging_config import get_logger

logger = get_logger(__name__)

# 全局应用缓存
_cached_applications: Optional[List[Dict[str, Any]]] = None
_cache_timestamp: float = 0
_cache_duration = 300  # 缓存5分钟


class AppMatcher:
    """
    统一的应用程序匹配器.
    """

    # 特殊应用名称映射 - 按长度排序，避免短名称优先匹配
    SPECIAL_MAPPINGS = {
        "qq音乐": ["qqmusic", "qq音乐", "qq music"],
        "qqmusic": ["qqmusic", "qq音乐", "qq music"],
        "qq music": ["qqmusic", "qq音乐", "qq music"],
        "tencent meeting": ["tencent meeting", "腾讯会议", "voovmeeting"],
        "腾讯会议": ["tencent meeting", "腾讯会议", "voovmeeting"],
        "google chrome": ["chrome", "googlechrome", "google chrome"],
        "microsoft edge": ["msedge", "edge", "microsoft edge"],
        "microsoft office": [
            "microsoft office",
            "office",
            "word",
            "excel",
            "powerpoint",
        ],
        "microsoft word": ["microsoft word", "word"],
        "microsoft excel": ["microsoft excel", "excel"],
        "microsoft powerpoint": ["microsoft powerpoint", "powerpoint"],
        "visual studio code": ["code", "vscode", "visual studio code"],
        "wps office": ["wps", "wps office"],
        "qq": ["qq", "qqnt", "tencentqq"],
        "wechat": ["wechat", "weixin", "微信"],
        "dingtalk": ["dingtalk", "钉钉", "ding"],
        "钉钉": ["dingtalk", "钉钉", "ding"],
        "chrome": ["chrome", "googlechrome", "google chrome"],
        "firefox": ["firefox", "mozilla"],
        "edge": ["msedge", "edge", "microsoft edge"],
        "safari": ["safari"],
        "notepad": ["notepad", "notepad++"],
        "calculator": ["calc", "calculator", "calculatorapp"],
        "calc": ["calc", "calculator", "calculatorapp"],
        "feishu": ["feishu", "飞书", "lark"],
        "vscode": ["code", "vscode", "visual studio code"],
        "pycharm": ["pycharm", "pycharm64"],
        "cursor": ["cursor"],
        "typora": ["typora"],
        "wps": ["wps", "wps office"],
        "office": ["microsoft office", "office", "word", "excel", "powerpoint"],
        "word": ["microsoft word", "word"],
        "excel": ["microsoft excel", "excel"],
        "powerpoint": ["microsoft powerpoint", "powerpoint"],
        "finder": ["finder"],
        "terminal": ["terminal", "iterm"],
        "iterm": ["iterm", "iterm2"],
    }

    # 进程分组映射（用于关闭时分组）
    PROCESS_GROUPS = {
        "chrome": "chrome",
        "googlechrome": "chrome",
        "firefox": "firefox",
        "edge": "edge",
        "msedge": "edge",
        "safari": "safari",
        "qq": "qq",
        "qqnt": "qq",
        "tencentqq": "qq",
        "qqmusic": "qqmusic",
        "QQMUSIC": "QQMUSIC",
        "QQ音乐": "QQ音乐",
        "wechat": "wechat",
        "weixin": "wechat",
        "dingtalk": "dingtalk",
        "钉钉": "dingtalk",
        "feishu": "feishu",
        "飞书": "feishu",
        "lark": "feishu",
        "vscode": "vscode",
        "code": "vscode",
        "cursor": "cursor",
        "pycharm": "pycharm",
        "pycharm64": "pycharm",
        "typora": "typora",
        "calculatorapp": "calculator",
        "calc": "calculator",
        "calculator": "calculator",
        "tencent meeting": "tencent_meeting",
        "腾讯会议": "tencent_meeting",
        "voovmeeting": "tencent_meeting",
        "wps": "wps",
        "word": "word",
        "excel": "excel",
        "powerpoint": "powerpoint",
        "finder": "finder",
        "terminal": "terminal",
        "iterm": "iterm",
        "iterm2": "iterm",
    }

    # 应用概念表：概念 -> 各种写法（中英文、别名、进程名）.
    #
    # 关闭失败最常见的原因是"用户说的名字"和"进程名"对不上：
    # 用户说"微信"，进程是 WeChat.exe / Weixin.exe；说"网易云音乐"，
    # 进程是 cloudmusic.exe；说"计算器"，进程是 CalculatorApp.exe。
    # 这里把同一应用的多种写法归到同一个概念下，匹配时按概念比较。
    #
    # 注意：不要把不同产品合并（例如 Word/Excel/幻灯片 各自独立，
    # 浏览器的 Chrome/Edge/Firefox 也各自独立），否则会关错程序。
    ALIAS_GROUPS = {
        "wechat": ["wechat", "weixin", "微信"],
        "wxwork": ["wxwork", "wework", "企业微信"],
        "qq": ["qq", "qqnt", "tencentqq", "腾讯qq"],
        "qqmusic": ["qqmusic", "qq music", "qq音乐"],
        "cloudmusic": ["cloudmusic", "netease cloud music", "网易云音乐", "网易云"],
        "dingtalk": ["dingtalk", "钉钉", "ding"],
        "feishu": ["feishu", "lark", "飞书"],
        "tencentmeeting": ["tencent meeting", "voovmeeting", "wemeetapp", "腾讯会议"],
        "chrome": ["chrome", "googlechrome", "google chrome", "谷歌浏览器"],
        "edge": ["msedge", "edge", "microsoft edge", "微软 edge", "微软edge"],
        "firefox": ["firefox", "mozilla", "火狐"],
        "vscode": ["code", "vscode", "visual studio code", "vs code"],
        "cursor": ["cursor"],
        "pycharm": ["pycharm", "pycharm64"],
        "typora": ["typora"],
        "notepad": ["notepad", "记事本"],
        "notepadpp": ["notepad++", "notepadplusplus"],
        "calculator": ["calc", "calculator", "calculatorapp", "计算器"],
        "paint": ["mspaint", "paint", "画图"],
        "explorer": ["explorer", "文件资源管理器"],
        "taskmgr": ["taskmgr", "任务管理器"],
        "controlpanel": ["control", "控制面板"],
        "settings": ["systemsettings", "ms-settings", "设置"],
        "terminal": ["windowsterminal", "wt", "terminal", "终端"],
        "word": ["winword", "word", "microsoft word"],
        "excel": ["excel", "microsoft excel"],
        "powerpoint": ["powerpoint", "powerpnt", "ppt", "幻灯"],
        "wps": ["wps", "wps office", "kingsoft"],
        "mail": ["hxoutlook", "outlook", "winmail", "邮件"],
        "photos": ["microsoft.photos", "photos", "照片"],
        "bilibili": ["bilibili", "哔哩哔哩", "b站"],
        "iqiyi": ["iqiyi", "爱奇艺"],
        "youku": ["youku", "优酷"],
        "thunder": ["thunder", "迅雷"],
        "baidunetdisk": ["baidunetdisk", "百度网盘"],
        "tencentvideo": ["qqlive", "tencentvideo", "腾讯视频"],
        "potplayer": ["potplayer", "potplayermini64", "potplayermini"],
        "steam": ["steam"],
        "spotify": ["spotify"],
        "discord": ["discord"],
        "telegram": ["telegram"],
        "slack": ["slack"],
        "zoom": ["zoom"],
    }

    # 由 refresh_alias_index() 构建的反查索引
    _alias_to_key: Dict[str, str] = {}
    _aliases_by_length: List[str] = []

    @classmethod
    def normalize_name(cls, name: str) -> str:
        """
        标准化应用程序名称.
        """
        if not name:
            return ""

        name = name.lower()

        # 只移除文件名结尾的 .exe，避免把 "wechat.exe" 之外的词误伤
        if name.endswith(".exe"):
            name = name[:-4]

        # 移除版本号（必须在移除分隔符之前，".venv" 这类名字不能被当成版本号）
        name = re.sub(r"\s+v?\d+[\.\d]*", "", name)
        name = re.sub(r"\s*\(\d+\)", "", name)
        name = re.sub(r"\s*\[.*?\]", "", name)
        name = " ".join(name.split())

        return name.strip()

    @classmethod
    def compact_name(cls, name: str) -> str:
        """归一化并去掉所有分隔符与符号，用于跨写法比较.

        例："Visual Studio Code" / "Code" / "code.exe" / "QQ音乐" / "qq music"
        都能在这个维度上正确比较。
        """
        normalized = cls.normalize_name(name)
        return re.sub(r"[^a-z0-9一-鿿]", "", normalized)

    @classmethod
    def _alias_key(cls, name: str) -> str:
        """把名称映射到别名索引中的键（紧凑形式）."""
        compact = cls.compact_name(name)
        if not compact:
            return ""

        # 精确命中
        if compact in cls._alias_to_key:
            return compact

        # 仅当查询本身是"包含别名的更长名字"时才算命中：
        #   "qq音乐播放器" -> "qq音乐"（长查询包含短别名）
        # 反过来（别名包含查询）不安全：查询 "qq" 会命中 "qqmusic" 别名，
        # 导致关闭 QQ 时把 QQ 音乐一起关掉。
        for alias in cls._aliases_by_length:
            if alias and alias in compact:
                return alias

        return ""

    @classmethod
    def _concept(cls, name: str) -> str:
        """取名称对应的"应用概念"，用于双向同义词比较."""
        key = cls._alias_key(name)
        if not key:
            return ""
        return cls._alias_to_key.get(key, key)

    @classmethod
    def _concept_exact(cls, name: str) -> str:
        """仅当名称整体等于某个已知写法时返回其概念.

        用于高置信度的"同一应用"判定："微信" 与 "WeChat.exe" 都整体命中别名，
        而 "WordPad"、"WeixinVideo" 只是以别名开头，属于不同产品，不能算命中。
        """
        return cls._alias_to_key.get(cls.compact_name(name), "")

    @classmethod
    def _token_match(cls, target_compact: str, candidate_name: str) -> bool:
        """按词边界判断 target 是否出现在候选名称里.

        用裸子串会误伤："word" 在 "wordpad" 里、"excel" 在 "excelhelper" 里。
        按分隔符切词后比较，"QQ Music" 里的 "qq" 能命中，"WordPad" 不能。
        """
        if not target_compact or not candidate_name:
            return False

        normalized = cls.normalize_name(candidate_name)
        if cls.compact_name(normalized) == target_compact:
            return True

        tokens = re.split(r"[^a-z0-9一-鿿]+", normalized)
        return any(token and token == target_compact for token in tokens)

    @classmethod
    def _same_concept(cls, target: str, candidate: str) -> bool:
        """判断两个名称是否指向同一个应用概念."""
        target_concept = cls._concept(target)
        if not target_concept:
            return False
        candidate_concept = cls._concept(candidate)
        return bool(candidate_concept) and candidate_concept == target_concept

    @classmethod
    def _related_concept(cls, target: str, candidate: str) -> bool:
        """判断两个名称是否指向同一个应用家族的变体（阻断 "QQ" 命中 "QQ音乐"）. """
        target_concept = cls._concept(target)
        if not target_concept:
            return False

        candidate_lower = (candidate or "").lower()
        if candidate_lower.endswith(".exe"):
            candidate_lower = candidate_lower[:-4]

        # 进程名以目标概念开头，但本身是另一个已登记概念，且该概念未指向同一个应用
        if not candidate_lower.startswith(target_concept):
            return False

        candidate_concept = cls._concept(candidate)
        return bool(candidate_concept) and candidate_concept != target_concept

    @classmethod
    def get_process_group(cls, process_name: str) -> str:
        """
        获取进程所属的分组.
        """
        normalized = cls.normalize_name(process_name)

        # 检查直接映射
        if normalized in cls.PROCESS_GROUPS:
            return cls.PROCESS_GROUPS[normalized]

        # 检查包含关系
        for key, group in cls.PROCESS_GROUPS.items():
            if key in normalized or normalized in key:
                return group

        return normalized

    @classmethod
    def _build_alias_index(cls, mappings: Dict[str, List[str]]) -> Dict[str, str]:
        """构建 "别名 -> 概念" 索引，概念取映射键本身.

        原实现只做"用户说法 -> 别名 -> 进程名"的单向匹配，导致中文说法
        （"微信"、"网易云音乐"、"计算器"）永远匹配不到进程（WeChat、
        cloudmusic、CalculatorApp）。这里补上反查方向。
        """
        index: Dict[str, str] = {}
        for concept_key, aliases in mappings.items():
            concept = cls.compact_name(concept_key)
            if not concept:
                continue
            for alias in [concept_key, *aliases]:
                compact_alias = cls.compact_name(alias)
                if compact_alias:
                    # setdefault 保证先注册的概念优先
                    index.setdefault(compact_alias, concept)
        return index

    @classmethod
    def refresh_alias_index(cls, extra_mappings: Optional[Dict[str, List[str]]] = None):
        """重建别名索引；传入 extra_mappings 可追加运行时补充的映射."""
        # 以 ALIAS_GROUPS 作为唯一数据源：若把 SPECIAL_MAPPINGS 也并进来，
        # "calculator" 和 "calculatorapp" 会被注册成两个概念，中文说法就合并失败。
        mappings: Dict[str, List[str]] = {
            concept: list(aliases) for concept, aliases in cls.ALIAS_GROUPS.items()
        }

        for concept_key, aliases in (extra_mappings or {}).items():
            mappings.setdefault(concept_key, []).extend(aliases)

        cls._alias_to_key = cls._build_alias_index(mappings)
        cls._aliases_by_length = sorted(cls._alias_to_key, key=len, reverse=True)
        return cls._alias_to_key

    @classmethod
    def match_application(cls, target_name: str, app_info: Dict[str, Any]) -> int:
        """匹配应用程序，返回匹配度分数.

        Args:
            target_name: 目标应用名称
            app_info: 应用程序信息

        Returns:
            int: 匹配度分数 (0-100)，0表示不匹配
        """
        if not target_name or not app_info:
            return 0

        target_lower = target_name.lower()
        app_name = app_info.get("name", "").lower()
        display_name = app_info.get("display_name", "").lower()
        window_title = app_info.get("window_title", "").lower()
        exe_path = app_info.get("command", "").lower()

        # 1. 精确匹配 (100分)
        if target_lower == app_name or target_lower == display_name:
            return 100

        # 2. 特殊映射匹配 (95-98分) - 用紧凑比较，避免裸子串误命中
        best_special_score = 0
        target_compact_pre = cls.compact_name(target_name)

        for key in cls.SPECIAL_MAPPINGS:
            key_compact = cls.compact_name(key)
            if not key_compact or key_compact != target_compact_pre:
                continue

            # 检查是否有匹配的别名（按词边界比较，"Word" 不能命中 "WordPad"）
            for alias in cls.SPECIAL_MAPPINGS[key]:
                alias_compact = cls.compact_name(alias)
                if not alias_compact:
                    continue
                if cls._token_match(alias_compact, app_name) or cls._token_match(
                    alias_compact, display_name
                ):
                    # 命中别名时仍要排除同家族的其他产品
                    if cls._related_concept(target_name, app_name):
                        continue
                    # 计算匹配度：更具体的匹配得分更高
                    if target_compact_pre == key_compact:
                        score = 98  # 精确匹配特殊映射键
                    elif len(key_compact) > len(target_compact_pre) * 0.8:
                        score = 97  # 长度相近的匹配
                    else:
                        score = 95  # 一般特殊映射匹配

                    if score > best_special_score:
                        best_special_score = score

        # 2b. 双向同义词：用户用中文/别名说法，进程用另一种写法
        #     例：target="微信" 进程名 "WeChat"；target="网易云音乐" 进程名 "cloudmusic"
        #     只看查询里"是否含中文"决定门槛：
        #       - 含中文：中文 2 个字就是明确的产品名（微信/飞书/钉钉/哔哩哔哩），门槛 2
        #       - 纯英文/数字：可能是 "QQ"、"VLC" 这类同前缀产品，要求 >=3 个字符，
        #         避免 "qq" 吞掉 "qq音乐"、"word" 吞掉 "wordpad"
        target_compact = cls.compact_name(target_name)
        has_cjk = bool(re.search(r"[一-鿿]", target_compact))
        concept_len_threshold = 2 if has_cjk else 3
        if not best_special_score and len(target_compact) >= concept_len_threshold:
            if cls._concept_exact(target_name) and cls._concept_exact(target_name) == (
                cls._concept_exact(app_name)
            ):
                best_special_score = 96
            elif cls._concept_exact(target_name) and cls._concept_exact(
                target_name
            ) == cls._concept_exact(display_name):
                best_special_score = 96

        if best_special_score > 0:
            return best_special_score

        # 3. 标准化名称匹配 (90分)
        normalized_target = cls.normalize_name(target_name)
        normalized_app = cls.normalize_name(app_info.get("name", ""))
        normalized_display = cls.normalize_name(app_info.get("display_name", ""))

        if (
            normalized_target == normalized_app
            or normalized_target == normalized_display
        ):
            return 90

        # 3b. 忽略分隔符后的相等匹配 (88分)
        #     例："Visual Studio Code" vs "Code" 仍需靠别名，这里覆盖
        #     "QQMusic" vs "qq music"、"Windows Terminal" vs "WindowsTerminal"
        target_compact_all = cls.compact_name(target_name)
        if target_compact_all and (
            target_compact_all == cls.compact_name(app_info.get("name", ""))
            or target_compact_all == cls.compact_name(app_info.get("display_name", ""))
        ):
            return 88

        # 4. 名称维度匹配 (70-80分)
        #    这里不再用裸子串判断："qq" 在 "qqmusic" 里、"word" 在 "wordpad" 里，
        #    都会导致关闭 QQ 时把 QQ 音乐一起关掉。改为按词边界比较。
        for candidate, score in ((app_name, 80), (display_name, 75)):
            if not candidate:
                continue
            if cls._token_match(target_compact_all, candidate) and not (
                cls._related_concept(target_name, candidate)
            ):
                return score

        if app_name and app_name in target_lower:
            if not cls._related_concept(app_name, target_name):
                # 避免短名称误匹配长名称
                if len(app_name) < len(target_lower) * 0.5:
                    return 50  # 降低分数
                return 70

        # 4b. 中文窗口标题子串匹配 (72分)
        #     中文标题通常没有空格分隔，用归一化子串判断
        #     例：target="哔哩哔哩" 标题 "哔哩哔哩 (゜-゜)つロ 干杯~"
        if window_title and len(target_compact_all) >= 2:
            if target_compact_all in cls.compact_name(window_title):
                return 72

        # 5. 窗口标题匹配 (60分)
        if window_title and target_lower in window_title:
            return 60

        # 6. 路径匹配 (50分)
        if exe_path and target_lower in exe_path:
            return 50

        # 7. 模糊匹配 (30分)
        if cls._fuzzy_match(target_lower, app_name) or cls._fuzzy_match(
            target_lower, display_name
        ):
            return 30

        return 0
    @classmethod
    def _fuzzy_match(cls, target: str, candidate: str) -> bool:
        """
        模糊匹配.
        """
        if not target or not candidate:
            return False

        # 移除所有非字母数字字符进行比较
        target_clean = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]", "", target)
        candidate_clean = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]", "", candidate)

        if not target_clean or not candidate_clean:
            return False

        # 单侧长度不足 3 时不做模糊匹配：
        #   "qq" vs "qqmusic"、"word" vs "wordpad" 这类前缀相同的不同产品
        #   必须交给精确/概念匹配判定，否则会关错程序。
        if min(len(target_clean), len(candidate_clean)) < 3:
            return target_clean == candidate_clean

        # 同一应用家族的其它产品（QQ vs QQ音乐）不算模糊命中
        if cls._related_concept(target, candidate):
            return False

        return target_clean in candidate_clean or candidate_clean in target_clean


async def get_cached_applications(force_refresh: bool = False) -> List[Dict[str, Any]]:
    """获取缓存的应用程序列表.

    Args:
        force_refresh: 是否强制刷新缓存

    Returns:
        应用程序列表
    """
    global _cached_applications, _cache_timestamp

    current_time = time.time()

    # 检查缓存是否有效
    if (
        not force_refresh
        and _cached_applications is not None
        and (current_time - _cache_timestamp) < _cache_duration
    ):
        logger.debug(
            f"[AppUtils] 使用缓存的应用程序列表，缓存时间: {int(current_time - _cache_timestamp)}秒前"
        )
        return _cached_applications

    # 重新扫描应用程序
    try:
        import json

        from .scanner import scan_installed_applications

        logger.info("[AppUtils] 刷新应用程序缓存")
        result_json = await scan_installed_applications(
            {"force_refresh": force_refresh}
        )
        result = json.loads(result_json)

        if result.get("success", False):
            _cached_applications = result.get("applications", [])
            _cache_timestamp = current_time
            logger.info(
                f"[AppUtils] 应用程序缓存已刷新，找到 {len(_cached_applications)} 个应用"
            )
            return _cached_applications
        else:
            logger.warning(
                f"[AppUtils] 应用程序扫描失败: {result.get('message', '未知错误')}"
            )
            return _cached_applications or []

    except Exception as e:
        logger.error(f"[AppUtils] 刷新应用程序缓存失败: {e}")
        return _cached_applications or []


async def find_best_matching_app(
    app_name: str, app_type: str = "any"
) -> Optional[Dict[str, Any]]:
    """查找最佳匹配的应用程序.

    Args:
        app_name: 应用程序名称
        app_type: 应用程序类型过滤 ("installed", "running", "any")

    Returns:
        最佳匹配的应用程序信息
    """
    try:
        if app_type == "running":
            # 获取正在运行的应用程序
            import json

            from .scanner import list_running_applications

            result_json = await list_running_applications({})
            result = json.loads(result_json)

            if not result.get("success", False):
                return None

            applications = result.get("applications", [])
        else:
            # 获取已安装的应用程序
            applications = await get_cached_applications()

        if not applications:
            return None

        # 计算所有应用的匹配度
        matches = []
        for app in applications:
            score = AppMatcher.match_application(app_name, app)
            if score > 0:
                matches.append((score, app))

        if not matches:
            return None

        # 按分数排序，返回最佳匹配
        matches.sort(key=lambda x: x[0], reverse=True)
        best_score, best_app = matches[0]

        logger.info(
            f"[AppUtils] 找到最佳匹配: {best_app.get('display_name', best_app.get('name', ''))} (分数: {best_score})"
        )
        return best_app

    except Exception as e:
        logger.error(f"[AppUtils] 查找匹配应用失败: {e}")
        return None


def clear_app_cache():
    """
    清空应用程序缓存.
    """
    global _cached_applications, _cache_timestamp

    _cached_applications = None
    _cache_timestamp = 0
    logger.info("[AppUtils] 应用程序缓存已清空")


def get_cache_info() -> Dict[str, Any]:
    """
    获取缓存信息.
    """

    current_time = time.time()
    cache_age = current_time - _cache_timestamp if _cache_timestamp > 0 else -1

    return {
        "cached": _cached_applications is not None,
        "count": len(_cached_applications) if _cached_applications else 0,
        "age_seconds": int(cache_age) if cache_age >= 0 else None,
        "valid": cache_age >= 0 and cache_age < _cache_duration,
        "cache_duration": _cache_duration,
    }


def get_system_scanner():
    """根据当前系统获取对应的扫描器模块.

    Returns:
        对应系统的扫描器模块
    """
    system = platform.system()

    if system == "Darwin":  # macOS
        from .mac import scanner

        return scanner
    elif system == "Windows":  # Windows
        from .windows import scanner

        return scanner
    elif system == "Linux":  # Linux
        from .linux import scanner

        return scanner
    else:
        logger.warning(f"[AppUtils] 不支持的系统: {system}")
        return None


# 模块加载时构建一次别名反查索引
AppMatcher.refresh_alias_index()
