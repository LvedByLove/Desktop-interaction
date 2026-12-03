# -*- coding: utf-8 -*-
"""Windows Shell 内容缩略图 / 文件图标供给器.

1. 后台线程调用 ``IShellItemImageFactory::GetImage`` 取 96px **内容缩略图**
   （图片显示照片本身、视频显示首帧、PDF/Office 显示首页预览）；
   文件夹强制 ``SIIGBF_ICONONLY``，只要文件夹图标不要内容预览。
2. 失败回退 Qt ``QFileIconProvider`` 的系统图标。
3. 再失败（含文件已被移动/删除）绘制内置矢量占位图标。

与旧实现的区别：
- Shell 查询与 GDI 转换全部在 ``QThreadPool`` 后台线程执行，不阻塞 GUI；
- 线程内按 COM STA 初始化（``CoInitializeEx(COINIT_APARTMENTTHREADED)``）；
- 结果在 GUI 线程转成 QPixmap、落盘 PNG，再以 ``file:///`` URL 交给 QML；
- 额外提供 ``metadata``（文件夹 / 大小 / 已移动），供面板在文件名下方显示；
- 缓存带 LRU 上限，异步完成时通过 ``updated`` 信号驱动模型刷新。

非 Windows 平台自动退化为方案 2/3。
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import tempfile
from collections import OrderedDict
from typing import Optional

from PySide6.QtCore import (
    QFileInfo,
    QObject,
    QRunnable,
    QRectF,
    QThreadPool,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QFileIconProvider

# ---------------------------------------------------------------------------
# Windows Shell / GDI interop
# ---------------------------------------------------------------------------

_SHELL_SUPPORTED = sys.platform == "win32"

if _SHELL_SUPPORTED:
    import ctypes
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _SIZE(ctypes.Structure):
        _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

    class _BITMAP(ctypes.Structure):
        _fields_ = [
            ("bmType", wintypes.LONG),
            ("bmWidth", wintypes.LONG),
            ("bmHeight", wintypes.LONG),
            ("bmWidthBytes", wintypes.LONG),
            ("bmPlanes", wintypes.WORD),
            ("bmBitsPixel", wintypes.WORD),
            ("bmBits", ctypes.c_void_p),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER)]

    _IID_ISHELLITEMIMAGEFACTORY = _GUID(
        0xBCC18B79,
        0xBA16,
        0x442F,
        (ctypes.c_ubyte * 8)(0x80, 0xC4, 0x8A, 0x59, 0xC3, 0x0C, 0x46, 0x3B),
    )

    _SIIGBF_RESIZETOFIT = 0x00
    _SIIGBF_BIGGERSIZEOK = 0x01
    _SIIGBF_ICONONLY = 0x04
    _BI_RGB = 0
    _DIB_RGB_COLORS = 0
    _COINIT_APARTMENTTHREADED = 0x2

    _ole32 = ctypes.WinDLL("ole32")
    _shell32 = ctypes.WinDLL("shell32")
    _gdi32 = ctypes.WinDLL("gdi32")
    _user32 = ctypes.WinDLL("user32")

    _shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _shell32.SHCreateItemFromParsingName.restype = ctypes.c_long

    _GetImageProto = ctypes.WINFUNCTYPE(
        ctypes.c_long,
        ctypes.c_void_p,
        _SIZE,
        ctypes.c_int,
        ctypes.POINTER(wintypes.HBITMAP),
    )
    _ReleaseProto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

    class _IShellItemImageFactoryVtbl(ctypes.Structure):
        _fields_ = [
            ("QueryInterface", ctypes.c_void_p),
            ("AddRef", ctypes.c_void_p),
            ("Release", _ReleaseProto),
            ("GetImage", _GetImageProto),
        ]

    class _IShellItemImageFactory(ctypes.Structure):
        _fields_ = [("lpVtbl", ctypes.POINTER(_IShellItemImageFactoryVtbl))]

    _gdi32.GetObjectW.argtypes = [wintypes.HGDIOBJ, ctypes.c_int, ctypes.c_void_p]
    _gdi32.GetObjectW.restype = ctypes.c_int
    _gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
    ]
    _gdi32.GetDIBits.restype = ctypes.c_int
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.GetDC.restype = wintypes.HDC
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]


def _load_shell_image(path: str, size: int, is_dir: bool):
    """后台线程：取 Shell 内容缩略图/图标，返回 (rgba_bytes, width, height)。

    失败返回 None。RGBA 为直通字节序（R,G,B,A），供 QImage 的
    ``Format_RGBA8888_Premultiplied`` 使用。
    """
    if not _SHELL_SUPPORTED:
        return None

    com_initialized = False
    try:
        hr = _ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
        if hr in (0, 1):  # S_OK / S_FALSE
            com_initialized = hr == 0
        # 其它 HRESULT（如 RPC_E_CHANGED_MODE）继续尝试，Shell 通常仍可用。
    except Exception:
        pass

    hbmp = wintypes.HBITMAP()
    factory_ptr = ctypes.c_void_p()
    try:
        hr = _shell32.SHCreateItemFromParsingName(
            path,
            None,
            ctypes.byref(_IID_ISHELLITEMIMAGEFACTORY),
            ctypes.byref(factory_ptr),
        )
        if hr < 0 or not factory_ptr:
            return None

        factory = ctypes.cast(
            factory_ptr, ctypes.POINTER(_IShellItemImageFactory)
        )
        flags = (
            _SIIGBF_ICONONLY
            if is_dir
            else (_SIIGBF_RESIZETOFIT | _SIIGBF_BIGGERSIZEOK)
        )
        hr = factory.contents.lpVtbl.contents.GetImage(
            factory_ptr, _SIZE(size, size), flags, ctypes.byref(hbmp)
        )
        factory.contents.lpVtbl.contents.Release(factory_ptr)
        factory_ptr = ctypes.c_void_p()
        if hr < 0 or not hbmp:
            return None
    except Exception:
        return None
    finally:
        if factory_ptr:
            try:
                factory = ctypes.cast(
                    factory_ptr, ctypes.POINTER(_IShellItemImageFactory)
                )
                factory.contents.lpVtbl.contents.Release(factory_ptr)
            except Exception:
                pass
        if com_initialized:
            try:
                _ole32.CoUninitialize()
            except Exception:
                pass

    try:
        bitmap = _BITMAP()
        got = _gdi32.GetObjectW(
            ctypes.c_void_p(hbmp.value),
            ctypes.sizeof(_BITMAP),
            ctypes.byref(bitmap),
        )
        width, height = bitmap.bmWidth, abs(bitmap.bmHeight)
        if not got or width <= 0 or height <= 0 or width > 1024 or height > 1024:
            return None

        info = _BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height  # 自上而下
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = _BI_RGB

        buffer = (ctypes.c_ubyte * (width * height * 4))()
        dc = _user32.GetDC(None)
        try:
            lines = _gdi32.GetDIBits(
                dc,
                hbmp,
                0,
                height,
                buffer,
                ctypes.byref(info),
                _DIB_RGB_COLORS,
            )
        finally:
            _user32.ReleaseDC(None, dc)
        if not lines:
            return None

        # GDI 是 BGRA；QImage 的 RGBA8888 需要 RGBA。
        pixels = bytearray(buffer)
        pixels[0::4], pixels[2::4] = pixels[2::4], pixels[0::4]
        # JPEG 之类缩略图 alpha 全为 0，视为完全不透明。
        if all(alpha == 0 for alpha in pixels[3::4]):
            pixels[3::4] = b"\xff" * (width * height)
        return bytes(pixels), width, height
    except Exception:
        return None
    finally:
        try:
            _gdi32.DeleteObject(ctypes.c_void_p(hbmp.value))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 元信息 / 回退图标
# ---------------------------------------------------------------------------

_IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "ico", "tif", "tiff", "heic", "avif"}
_VIDEO_EXT = {"mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v", "ts"}
_AUDIO_EXT = {"mp3", "wav", "flac", "aac", "ogg", "m4a", "wma", "ape"}
_DOC_EXT = {"pdf", "txt", "md", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "rtf"}
_ARCHIVE_EXT = {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso"}
_CODE_EXT = {"py", "js", "ts", "rs", "c", "h", "cpp", "hpp", "java", "go", "json", "yaml", "yml", "toml", "html", "css", "sh", "bat", "ps1"}

_EXT_COLORS = {
    "image": QColor("#2563eb"),
    "video": QColor("#7c3aed"),
    "audio": QColor("#059669"),
    "doc": QColor("#d97706"),
    "archive": QColor("#b45309"),
    "code": QColor("#0891b2"),
    "exe": QColor("#475569"),
    "file": QColor("#64748b"),
    "missing": QColor("#9ca3af"),
}

# 内置矢量占位图标的缓存：(尺寸, 类型, 扩展名标签) -> QPixmap / QImage
_GLYPH_CACHE: dict[tuple, QPixmap] = {}
_GLYPH_IMAGE_CACHE: dict[tuple, QImage] = {}


def _human_size(num_bytes: int) -> str:
    kb = 1024.0
    value = float(num_bytes)
    if value >= kb * kb * kb:
        return f"{value / (kb * kb * kb):.1f} GB"
    if value >= kb * kb:
        return f"{value / (kb * kb):.1f} MB"
    if value >= kb:
        return f"{value / kb:.1f} KB"
    return f"{num_bytes} B"


def _probe_path(path: str) -> tuple[str, bool, bool]:
    """一次 stat 取回 (元信息文本, 是否文件夹, 是否存在)。"""
    try:
        st = os.stat(path)
    except OSError:
        return "已移动", False, False
    if stat.S_ISDIR(st.st_mode):
        return "文件夹", True, True
    return _human_size(st.st_size), False, True


def _file_kind(ext: str) -> str:
    if ext in _IMAGE_EXT:
        return "image"
    if ext in _VIDEO_EXT:
        return "video"
    if ext in _AUDIO_EXT:
        return "audio"
    if ext in _DOC_EXT:
        return "doc"
    if ext in _ARCHIVE_EXT:
        return "archive"
    if ext in _CODE_EXT:
        return "code"
    if ext in ("exe", "msi", "dll"):
        return "exe"
    return "file"


def _glyph_image(size: int, ext: str, missing: bool) -> QImage:
    """内置矢量占位图标（QImage 版）：文件页 + 扩展名 + 可选失效斜线。

    QImage 上的 QPainter 在任意线程都安全，因此后台线程可以直接绘制并编码
    PNG；QPixmap 只能在 GUI 线程创建，所以这里不碰 QPixmap。
    """
    kind = "missing" if missing else _file_kind(ext)
    label = "" if missing else (ext or "FILE").upper()[:3]
    key = (size, kind, label)
    cached = _GLYPH_IMAGE_CACHE.get(key)
    if cached is not None:
        return cached

    image = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.Antialiasing)
        color = _EXT_COLORS[kind]

        left, top = size * 0.24, size * 0.13
        right, bottom = size * 0.76, size * 0.87
        fold = size * 0.20
        page = QPainterPath()
        page.moveTo(left, top)
        page.lineTo(right - fold, top)
        page.lineTo(right, top + fold)
        page.lineTo(right, bottom)
        page.lineTo(left, bottom)
        page.closeSubpath()

        painter.setBrush(QColor(255, 255, 255, 235))
        painter.setPen(QPen(color, max(1.2, size * 0.024)))
        painter.drawPath(page)

        corner = QPainterPath()
        corner.moveTo(right - fold, top)
        corner.lineTo(right - fold, top + fold)
        corner.lineTo(right, top + fold)
        painter.setBrush(QColor(color.red(), color.green(), color.blue(), 40))
        painter.setPen(Qt.NoPen)
        painter.drawPath(corner)

        if missing:
            painter.setPen(QPen(color, max(1.6, size * 0.035)))
            painter.drawLine(
                int(size * 0.30), int(size * 0.72), int(size * 0.70), int(size * 0.28)
            )
        else:
            font = QFont("Segoe UI", max(6, int(size * 0.14)))
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(color)
            painter.drawText(
                QRectF(left, bottom - size * 0.30, right - left, size * 0.22),
                Qt.AlignCenter,
                label,
            )
    finally:
        painter.end()

    if len(_GLYPH_IMAGE_CACHE) > 256:
        _GLYPH_IMAGE_CACHE.clear()
    _GLYPH_IMAGE_CACHE[key] = image
    return image


def _glyph_pixmap(size: int, ext: str, missing: bool) -> QPixmap:
    """内置矢量占位图标（QPixmap 版，仅 GUI 线程使用，带缓存）。

    同一批拖入的文件通常只有几种后缀，首轮之后全部命中缓存，
    避免每次回退都重绘一遍矢量图。
    """
    key = (
        size,
        "missing" if missing else _file_kind(ext),
        "" if missing else (ext or "FILE").upper()[:3],
    )
    cached = _GLYPH_CACHE.get(key)
    if cached is not None:
        return cached
    pixmap = QPixmap.fromImage(_glyph_image(size, ext, missing))
    _GLYPH_CACHE[key] = pixmap
    return pixmap


# ---------------------------------------------------------------------------
# 异步任务
# ---------------------------------------------------------------------------


class _ThumbnailSignals(QObject):
    """跨线程回传（信号自动排队到 GUI 线程）。"""

    loaded = Signal(str, object)


class _ThumbnailTask(QRunnable):
    def __init__(
        self,
        path: str,
        size: int,
        generation: int,
        signals: _ThumbnailSignals,
        icon_dir: str,
    ):
        super().__init__()
        self._path = path
        self._size = size
        self._generation = generation
        self._signals = signals
        self._icon_dir = icon_dir
        self.setAutoDelete(True)

    def run(self):
        payload = {"generation": self._generation, "meta": ""}
        try:
            # 一次 stat 同时拿到「是否存在 / 是否文件夹 / 大小」，
            # 避免原来 exists + isdir + stat 三次文件系统往返。
            meta, is_dir, exists = _probe_path(self._path)
            payload["meta"] = meta

            qimage = None
            if exists:
                image = _load_shell_image(self._path, self._size, is_dir)
                if image is not None:
                    rgba, width, height = image
                    if width > 0 and height > 0:
                        candidate = QImage(
                            rgba,
                            width,
                            height,
                            width * 4,
                            QImage.Format_RGBA8888_Premultiplied,
                        )
                        if not candidate.isNull():
                            qimage = candidate
                            payload.update(rgba=rgba, width=width, height=height)

            if qimage is None:
                # Shell 缩略图不可用：回退到内置矢量图标。
                # 关键优化——在工作线程里直接绘制并编码 PNG，GUI 线程既不画
                # 矢量图也不做 PNG 压缩，只做一次 QImage→QPixmap 转换。
                # 旧实现在这里的 GUI 线程同步重绘矢量图并压缩 PNG（逐个约
                # 5~30ms），正是首次拖入「图标先白/空一下」的主要来源。
                kind_ext = os.path.splitext(self._path)[1].lstrip(".").lower()
                qimage = _glyph_image(self._size, kind_ext, missing=not exists)
                payload["fallback"] = True

            # 把图像统一转成 RGBA 字节回传：GUI 线程只做 QImage→QPixmap，
            # 不必再回退去同步查询系统图标。
            if qimage is not None:
                rgba_image = qimage.convertToFormat(
                    QImage.Format_RGBA8888_Premultiplied
                )
                if not rgba_image.isNull() and rgba_image.width() > 0:
                    width, height = rgba_image.width(), rgba_image.height()
                    payload.update(
                        rgba=rgba_image.constBits().tobytes(),
                        width=width,
                        height=height,
                    )

            # PNG 编码/写盘留在工作线程。
            try:
                os.makedirs(self._icon_dir, exist_ok=True)
                name = (
                    hashlib.md5(self._path.encode("utf-8")).hexdigest() + ".png"
                )
                png_path = os.path.join(self._icon_dir, name)
                if qimage.save(png_path, "PNG"):
                    payload["png_path"] = png_path
            except Exception:
                pass
        except Exception:
            pass
        try:
            self._signals.loaded.emit(self._path, payload)
        except RuntimeError:
            # 供给器已随窗口销毁。
            pass


# ---------------------------------------------------------------------------
# 供给器
# ---------------------------------------------------------------------------


class FileIconProvider(QObject):
    """生成文件缩略图/图标，缓存为写盘 PNG 的 ``file:///`` URL。

    对外保持旧接口（``icon_url_for_path`` / ``pixmap_for_path`` /
    ``drag_pixmap_for_path``），新增 ``metadata_for_path`` 与 ``updated`` 信号。
    首次请求异步加载，完成时发出 ``updated(path)``，由模型触发 dataChanged。
    """

    updated = Signal(str)
    _MAX_CACHE = 128

    def __init__(self, icon_size: int = 96, parent=None):
        super().__init__(parent)
        self._icon_size = icon_size
        self._provider = None
        self._pixmap_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._url_cache: OrderedDict[str, str] = OrderedDict()
        self._meta_cache: dict[str, str] = {}
        self._pending: set[str] = set()
        self._generation = 0
        self._icon_dir = os.path.join(
            tempfile.gettempdir(), "xiaozhi_file_tray_thumbs"
        )
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(4)
        self._signals = _ThumbnailSignals(self)
        self._signals.loaded.connect(
            self._on_loaded, Qt.ConnectionType.QueuedConnection
        )

    # -- 内部 ---------------------------------------------------------------

    def _ensure_provider(self) -> QFileIconProvider:
        if self._provider is None:
            self._provider = QFileIconProvider()
        return self._provider

    def _queue(self, path: str):
        if not path or path in self._pending:
            return
        self._pending.add(path)
        self._pool.start(
            _ThumbnailTask(
                path,
                self._icon_size,
                self._generation,
                self._signals,
                self._icon_dir,
            )
        )

    # -- 预热 ---------------------------------------------------------------

    def prewarm(self, sample_paths=(), delay_ms: int = 0):
        """提前把冷启动开销从「首次拖入」挪到「应用空闲时」。

        一次拖入时用户能感知的卡顿来自三处一次性开销，全部与具体文件无关：

        1. 本进程第一次调用 ``IShellItemImageFactory::GetImage`` 时加载
           Shell 缩略图处理栈（实测 ~70ms，之后 1~2ms）；
        2. 每个工作线程的第一次 Shell 调用要建立自己的 COM 单元
           （实测 ~20ms/线程）；
        3. ``QFileIconProvider`` 的首次查询（实测 ~50ms）。

        这里用 ``sample_paths`` 里的真实文件（不存在也可以，Shell 会回退到
        内置图标）跑一遍与前台完全相同的任务链路，把上述状态提前建立起来。
        预热任务与正常任务共用 ``_pending``/``_generation``，因此不会覆盖或
        污染真实的图标请求。

        注意 ``QFileIconProvider`` 必须在 GUI 线程初始化，所以第 3 项在这里
        直接做一次空查询。
        """
        try:
            paths = [str(p) for p in sample_paths if p]
        except Exception:
            paths = []

        def _run():
            try:
                # QFileIconProvider 只能在 GUI 线程创建/查询，预建一次即可。
                self._ensure_provider()
                if paths:
                    try:
                        self._ensure_provider().icon(QFileInfo(paths[0]))
                    except Exception:
                        pass
            except Exception:
                pass
            # 让每个工作线程都跑一个任务：线程池是按需增长到 maxThreadCount 的，
            # 预热时把 4 个线程一次性拉起来，首次拖入就不会再等线程创建和
            # COM 单元初始化。
            for path in paths[: self._pool.maxThreadCount()]:
                self._queue(path)

        if delay_ms > 0:
            QTimer.singleShot(delay_ms, _run)
        else:
            _run()

    def _fallback_pixmap(self, path: str) -> QPixmap:
        """Shell 不可用时的回退：系统图标 → 内置矢量图标。"""
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        if not os.path.exists(path):
            return _glyph_pixmap(self._icon_size, ext, missing=True)
        try:
            icon = self._ensure_provider().icon(QFileInfo(path))
            if not icon.isNull():
                pixmap = icon.pixmap(self._icon_size, self._icon_size)
                if not pixmap.isNull():
                    return pixmap
        except Exception:
            pass
        return _glyph_pixmap(self._icon_size, ext, missing=False)

    def _sync_fallback_pixmap(self, path: str, size: int) -> QPixmap:
        """拖拽光标需要同步结果，直接走 Qt 系统图标。"""
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        try:
            icon = self._ensure_provider().icon(QFileInfo(path))
            if not icon.isNull():
                pixmap = icon.pixmap(size, size)
                if not pixmap.isNull():
                    return pixmap
        except Exception:
            pass
        return _glyph_pixmap(size, ext, missing=not os.path.exists(path))

    def _trim_caches(self, path: str) -> None:
        for cache in (self._pixmap_cache, self._url_cache):
            cache.move_to_end(path)
            while len(cache) > self._MAX_CACHE:
                cache.popitem(last=False)
        # metadata 之前无上限；长时间拖入大量文件会无限增长
        while len(self._meta_cache) > self._MAX_CACHE:
            self._meta_cache.pop(next(iter(self._meta_cache)))

    def _store(self, path: str, pixmap: QPixmap, meta: str):
        """仅更新内存缓存（PNG 由工作线程写盘，不需要 GUI 线程再压缩）。"""
        self._meta_cache[path] = meta
        if pixmap is None or pixmap.isNull():
            self._pixmap_cache[path] = QPixmap()
            self._url_cache[path] = ""
        else:
            self._pixmap_cache[path] = pixmap
            url = ""
            try:
                os.makedirs(self._icon_dir, exist_ok=True)
                name = hashlib.md5(path.encode("utf-8")).hexdigest() + ".png"
                png_path = os.path.join(self._icon_dir, name)
                if pixmap.save(png_path, "PNG"):
                    url = QUrl.fromLocalFile(png_path).toString()
            except Exception:
                url = ""
            self._url_cache[path] = url
        self._trim_caches(path)

    def _store_loaded(
        self, path: str, pixmap: QPixmap, meta: str, png_path: Optional[str]
    ):
        """工作线程已完成 PNG 编码：GUI 线程只更新缓存和 URL。"""
        self._meta_cache[path] = meta
        self._pixmap_cache[path] = pixmap
        if png_path and os.path.exists(png_path):
            self._url_cache[path] = QUrl.fromLocalFile(png_path).toString()
        else:
            self._url_cache[path] = ""
        self._trim_caches(path)

    def _on_loaded(self, path: str, payload: object):
        self._pending.discard(path)
        if not isinstance(payload, dict):
            return
        if payload.get("generation") != self._generation:
            return

        meta = payload.get("meta", "")
        png_path = payload.get("png_path")

        # GUI 线程只做一次 QImage→QPixmap 转换。工作线程已经把「Shell 缩略图
        # 或内置矢量回退图」统一编码成同一份 RGBA 并写好 PNG，因此这里既不必
        # 再查一遍 QFileIconProvider（首次约 50ms），也不必重新压缩 PNG。
        pixmap = None
        rgba = payload.get("rgba")
        width = int(payload.get("width") or 0)
        height = int(payload.get("height") or 0)
        if rgba and width > 0 and height > 0:
            image = QImage(
                rgba,
                width,
                height,
                width * 4,
                QImage.Format_RGBA8888_Premultiplied,
            )
            if not image.isNull():
                pixmap = QPixmap.fromImage(image)
        elif png_path:
            # 工作线程只回传了 PNG（理论上不会发生），退一步直接读盘。
            pixmap = QPixmap(png_path)

        if pixmap is None or pixmap.isNull():
            pixmap = self._fallback_pixmap(path)
            self._store(path, pixmap, meta)
        else:
            self._store_loaded(path, pixmap, meta, png_path)
        self.updated.emit(path)

    # -- 对外接口（保持旧签名） ---------------------------------------------

    def icon_url_for_path(self, path: str) -> str:
        """返回图标 PNG 的 file:/// URL；未就绪时返回空串并触发异步加载。"""
        url = self._url_cache.get(path)
        if url is not None:
            self._url_cache.move_to_end(path)
            return url
        self._queue(path)
        return ""

    def metadata_for_path(self, path: str) -> str:
        return self._meta_cache.get(path, "")

    def pixmap_for_path(self, path: str) -> QPixmap:
        pixmap = self._pixmap_cache.get(path)
        if pixmap is not None:
            self._pixmap_cache.move_to_end(path)
            return pixmap
        self._queue(path)
        return QPixmap()

    def drag_pixmap_for_path(self, path: str, size: int = 32) -> QPixmap:
        """拖拽光标用的小图标；缓存未命中时同步取系统图标。

        尺寸沿用旧行为（默认 32），避免拖拽图像明显大于资源管理器光标。
        """
        pixmap = self._pixmap_cache.get(path)
        if pixmap is None or pixmap.isNull():
            pixmap = self._sync_fallback_pixmap(path, max(size * 3, 64))
        if pixmap.isNull():
            return pixmap
        scaled = pixmap.scaled(
            size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        if scaled.width() == size and scaled.height() == size:
            return scaled
        # 缩略图可能是宽/高矩形；统一放到透明正方形画布，拖拽光标的
        # 落点和大小与旧版系统图标保持一致。
        canvas = QPixmap(size, size)
        canvas.fill(Qt.transparent)
        painter = QPainter(canvas)
        try:
            painter.drawPixmap(
                (size - scaled.width()) // 2,
                (size - scaled.height()) // 2,
                scaled,
            )
        finally:
            painter.end()
        return canvas

    def clear(self):
        """清空缓存，并让尚未完成的加载结果失效。"""
        self._generation += 1
        self._pending.clear()
        self._pixmap_cache.clear()
        self._url_cache.clear()
        self._meta_cache.clear()

    def wait_for_done(self, timeout_ms: int = 3000) -> bool:
        """退出前等待后台任务结束（可选）。"""
        return self._pool.waitForDone(timeout_ms)
