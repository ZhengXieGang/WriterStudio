"""应用图标：统一走 qtawesome 的 FontAwesome 6（solid）单一家族。

规矩（设计约定）：
    * 只用 **一个** 图标家族（fa6 solid），禁止混用多套风格；
    * 所有图标经 :func:`icon` 取用——名字写错或库缺失时返回 None，
      控件退化为纯文字，绝不因图标炸掉界面；
    * 图标只做视觉锚点，动作含义仍以菜单/工具提示文字为准。

颜色随主题：深色主题用白色、浅色主题用黑色；切换主题时调用方清缓存并重建
QIcon（见 :func:`clear_cache`）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)

try:
    import qtawesome as qta
except Exception:            # 依赖缺失（极端环境）：整体退化为纯文字
    qta = None

# 动作 → 图标名（fa6 solid）。集中一处，工具栏/菜单/按钮共用。
ACTION_ICONS: dict[str, str] = {
    "undo": "reply",
    "redo": "share",
    "new": "file",
    "open": "folder-open",
    "save": "floppy-disk",
    "new_text": "font",
    "edit_text": "pen-to-square",
    "insert_md": "table",
    "insert_eq": "square-root-variable",
    "insert_tex": "file-code",
    "insert_tikz": "shapes",
    "import_svg": "bezier-curve",
    "import_pdf": "file-pdf",
    "import_dxf": "compass-drafting",
    "add_ref_image": "image",
    "add_ref_svg": "vector-square",
    "add_ref_pdf": "file-pdf",
    "duplicate": "copy",
    "delete": "trash-can",
    "stroke_edit": "pen-nib",
    "raise": "arrow-up",
    "lower": "arrow-down",
    "page_setup": "gear",
    "rotate_cw": "custom:rotate-page-cw",
    "rotate_ccw": "custom:rotate-page-ccw",
    "zoom_out": "magnifying-glass-minus",
    "zoom_in": "magnifying-glass-plus",
    "fit": "up-right-and-down-left-from-center",
    "zoom_100": "magnifying-glass",
    # 面板/按钮用
    "reseed": "dice",
    "reshuffle_font": "shuffle",
    "warning": "triangle-exclamation",
    "check": "check",
    "pin": "thumbtack",
    "hide": "eye-slash",
    "import_font": "file-import",
    "add_dir": "folder-plus",
    "rescan": "arrows-rotate",
    "chevron_right": "chevron-right",
    "chevron_down": "chevron-down",
    "rotate_page_cw": "custom:rotate-page-cw",
    "notebook_wizard": "book-open",
    "add_page": "file-circle-plus",
    "link_text": "link",
    "prev_page": "chevron-left",
    "next_page": "chevron-right",
    "duplicate_page": "clone",
    "duplex_rotate": "rotate",
    "export": "file-export",
}


def _foreground_color() -> str:
    """图标前景色：深色主题白、浅色主题黑。

    不能读 QPalette：qdarktheme 调色板里的 ``WindowText`` 在深色主题下
    仍是黑色（文字颜色由 QSS 负责），图标会几乎看不见。颜色取自当前
    主题；切换主题后由 :func:`clear_cache` + 调用方重建 QIcon。
    """
    try:
        from . import theme
        if theme.current_theme() == theme.THEME_LIGHT:
            return "#000000"
    except Exception:
        pass
    return "#ffffff"


#: 图标渲染档位：QIcon 里塞两档位图，工具栏/菜单/HiDPI 由 Qt 平滑缩放取用
_ICON_SIZES = (32, 64)
#: (名字, 颜色, 尺寸) → QPixmap（同一图标被多处取用，只渲染一次）
_PIXMAP_CACHE: dict[tuple[str, str, int], QPixmap] = {}


def clear_cache() -> None:
    """清空位图缓存；切换主题后调用，让图标按新前景色重新渲染。"""
    _PIXMAP_CACHE.clear()


def _drop_qta_cache() -> None:
    """清掉 qtawesome 自己的图标缓存。

    那里存的是**引擎是 Python 对象**的 QIcon（CharIconEngine）：留着它们，
    Qt 侧就还持有 Python 实现的对象，解释器退出时会在 Python 拆了一半之后
    回头调用（实测直接踩坏堆）。位图已经拿到手，缓存没必要留。
    """
    try:
        qta._instance().icon_cache.clear()      # noqa: SLF001（第三方私有 API）
    except Exception:
        pass


def _render_page_rotate_pixmap(clockwise: bool, color: str, size: int) -> QPixmap:
    """预渲染「纸张 + 顺/逆时针 90° 旋转箭头」纯位图图标（不含 Python QIconEngine）。

    在 32×32 基准坐标系中以水平对称居中方式绘制并等比缩放到 ``size``：
    纸张主体水平严格居中，顶部紧贴一根跨越上缘的顺/逆时针圆弧箭头，四边保留均等边距，
    有效墨迹约 23×24px，视觉重心居中并与工具栏其余图标协调一致。
    """
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scale = size / 32.0
    p.scale(scale, scale)
    fg = QColor(color)

    if not clockwise:
        p.translate(32.0, 0.0)
        p.scale(-1.0, 1.0)

    # 1) 居中竖版纸张（x: 8..24 严格以 16.0 为中心，y: 12.2..27.6）
    pen_page = QPen(fg, 2.3, Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen_page)
    p.setBrush(Qt.BrushStyle.NoBrush)
    page_path = QPainterPath()
    page_path.moveTo(8.0, 12.2)
    page_path.lineTo(20.0, 12.2)
    page_path.lineTo(24.0, 16.2)
    page_path.lineTo(24.0, 27.6)
    page_path.lineTo(8.0, 27.6)
    page_path.closeSubpath()
    p.drawPath(page_path)

    # 纸内两条居中短横线强化「页面/文档」辨识度
    pen_line = QPen(fg, 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen_line)
    p.drawLine(QPointF(11.6, 18.6), QPointF(20.4, 18.6))
    p.drawLine(QPointF(11.6, 22.8), QPointF(18.0, 22.8))

    # 2) 顶部居中跨越的顺时针弯箭头（y: 4.5..11.5，宽展到 x: 5..27 与相邻图标同量级）
    pen_arc = QPen(fg, 2.4, Qt.PenStyle.SolidLine,
                   Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen_arc)
    arc_rect = QRectF(5.5, 4.6, 21.0, 13.0)
    # Qt 角度：150°（左侧偏上）顺时针扫过 116° 至 34°（右侧偏上）
    p.drawArc(arc_rect, 150 * 16, -116 * 16)

    # 右端实心三角箭头指向右下方（顺时针）；逆时针经水平镜像后指向左下方
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(fg)
    tip_x, tip_y = 26.8, 10.0
    head = QPolygonF([
        QPointF(tip_x, tip_y),
        QPointF(tip_x - 5.2, tip_y - 0.8),
        QPointF(tip_x - 0.5, tip_y - 5.2),
    ])
    p.drawPolygon(head)
    p.end()
    return pix


def _custom_pixmap(name: str, color: str, size: int) -> Optional[QPixmap]:
    """渲染内置自定义图标（以 ``custom:`` 为前缀）。"""
    if name == "custom:rotate-page-cw":
        return _render_page_rotate_pixmap(True, color, size)
    if name == "custom:rotate-page-ccw":
        return _render_page_rotate_pixmap(False, color, size)
    return None


def _pixmap(name: str, color: str, size: int) -> Optional[QPixmap]:
    key = (name, color, size)
    pix = _PIXMAP_CACHE.get(key)
    if pix is not None:
        return pix
    if name.startswith("custom:"):
        pix = _custom_pixmap(name, color, size)
        if pix is None or pix.isNull():
            return None
        _PIXMAP_CACHE[key] = pix
        return pix
    if qta is None:
        return None
    try:
        pix = qta.icon(f"fa6s.{name}", color=color).pixmap(size, size)
        _drop_qta_cache()
    except Exception:
        return None
    if pix.isNull():
        return None
    _PIXMAP_CACHE[key] = pix
    return pix


def icon(name: str) -> Optional[QIcon]:
    """按 fa6s（FontAwesome 6 solid）或 ``custom:`` 名字取图标；库缺失/名字无效时
    返回 None（控件退化为文字）。

    **不把 qtawesome 的 QIcon 直接交给控件**：它的引擎是 Python 对象，控件
    销毁/解释器退出时 Qt 会回头调用那个引擎——那一刻 Python 侧可能已经拆了
    一半，0.2.0 的退出段错误与 CI 门禁的 ``malloc(): unaligned fastbin chunk
    detected`` 都出在这条路径上。这里先渲染成位图，再包成 Qt 侧不含任何
    Python 对象的 QIcon。
    """
    if not name.startswith("custom:") and qta is None:
        return None
    color = _foreground_color()
    out = QIcon()
    for size in _ICON_SIZES:
        pix = _pixmap(name, color, size)
        if pix is not None:
            out.addPixmap(pix)
    return None if out.isNull() else out


def action_icon(key: str) -> Optional[QIcon]:
    """按动作键取图标（见 :data:`ACTION_ICONS`）。"""
    name = ACTION_ICONS.get(key)
    return icon(name) if name else None


#: 应用窗口/任务栏图标多档尺寸：Wayland xdg_toplevel_icon_v1、X11 与 Windows
#: 均会按需挑选对应像素缓冲，覆盖标题栏(16/24)、任务栏(32/48/96)与切换器(128/256)
_APP_ICON_SIZES = (16, 24, 32, 48, 64, 96, 128, 256)


def app_icon_path() -> Optional[Path]:
    """定位应用主图标（``app_icon.png`` / ``resources/icon.png``）。

    兼容源码直接运行、``pip install`` 安装包与 PyInstaller 打包（``_MEIPASS``）。
    """
    here = Path(__file__).resolve().parent
    candidates = [
        here / "app_icon.png",
        here.parent.parent / "resources" / "icon.png",
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass)
        candidates.extend([
            base / "writerstudio" / "ui" / "app_icon.png",
            base / "resources" / "icon.png",
        ])
    for path in candidates:
        if path.is_file():
            return path
    return None


def app_icon() -> QIcon:
    """加载应用主图标（含多档平滑缩放位图，供应用与主窗口绑定）。"""
    path = app_icon_path()
    if path is None:
        return QIcon()
    src = QPixmap(str(path))
    if src.isNull():
        return QIcon()
    out = QIcon()
    for size in _APP_ICON_SIZES:
        if src.width() == size and src.height() == size:
            out.addPixmap(src)
        else:
            out.addPixmap(
                src.scaled(
                    size, size,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
    return out
