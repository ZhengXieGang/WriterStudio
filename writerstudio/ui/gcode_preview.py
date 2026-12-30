"""G-code 预览与编辑器对话框：交互式路径可视化 + 行号代码编辑 + 直接发送。"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QPointF, QRect, QSize, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QShortcut,
    QTextFormat,
    QTransform,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .. import _native as native_mod
from ..core.strokes import Stroke
from ..i18n import tr, trf
from ..machine.config import PEN_LASER, PEN_M3M5, PEN_M7M9, PEN_SERVO_ANGLE, PEN_Z
from ..machine.gcode_gen import GCodeResult, format_duration
from ..machine.gcode_parser import (
    ParsedGCode,
    load_gcode_file,
    parse_gcode,
    save_gcode_file,
)
from ..machine.serial_link import State
from . import filedialog
from .style import (
    ask_save_discard_cancel,
    block_signals,
    fit_dialog_to_screen,
    localize_dialog_buttons,
    set_role,
)
from .theme import semantic_color


class GCodePreview(QWidget):
    """把 G-code 的绘制路径画出来（含空程虚线、起点与滚轮缩放/拖拽平移）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.strokes: list[Stroke] = []
        self.travels: list[tuple[tuple[float, float], tuple[float, float]]] = []
        self.start_pos: Optional[tuple[float, float]] = None
        self._ink_path: Optional[QPainterPath] = None
        self._travel_path: Optional[QPainterPath] = None
        self._native_mesh: Optional[native_mod.NativeStrokeMesh] = None
        self._rect_cache = None
        self._invert_x_display: bool = False
        self._invert_y_display: bool = False
        self._swap_xy_display: bool = False
        self._page_rect: Optional[tuple[float, float, float, float]] = None
        self._rotation_badge: str = ""
        self._user_zoom: float = 1.0
        self._user_pan: QPointF = QPointF(0.0, 0.0)
        self._dragging: bool = False
        self._drag_last = QPointF()
        self.setMinimumSize(360, 280)

    def set_invert_x_display(self, on: bool) -> None:
        """切换预览是否翻转 X 轴（仅改显示方向，不改写 G-code 内容）。"""
        flag = bool(on)
        if self._invert_x_display != flag:
            self._invert_x_display = flag
            self.update()

    def set_invert_y_display(self, on: bool) -> None:
        """切换预览是否翻转 Y 轴（适配不同坐标原点方向的机器导出文件）。"""
        flag = bool(on)
        if self._invert_y_display != flag:
            self._invert_y_display = flag
            self.update()

    def set_swap_xy_display(self, on: bool) -> None:
        """切换预览是否对调 X/Y 轴（配合翻转适应 90°/180° 装机视角）。"""
        flag = bool(on)
        if self._swap_xy_display != flag:
            self._swap_xy_display = flag
            self.update()

    def set_page_overlay(
        self,
        page_rect: Optional[tuple[float, float, float, float]] = None,
        badge_text: str = "",
    ) -> None:
        """设置纸张外框 (x0, y0, x1, y1) 与右上角视角提示文案。"""
        norm_rect = tuple(float(v) for v in page_rect) if page_rect is not None else None
        norm_badge = str(badge_text or "")
        if self._page_rect != norm_rect or self._rotation_badge != norm_badge:
            self._page_rect = norm_rect
            self._rotation_badge = norm_badge
            self._rect_cache = None
            self.update()

    def reset_view(self) -> None:
        """恢复自适应居中视图。"""
        self._user_zoom = 1.0
        self._user_pan = QPointF(0.0, 0.0)
        self.update()

    def set_paths(self, strokes: list[Stroke],
                  travels: Optional[list[tuple]] = None,
                  start_pos: Optional[tuple[float, float]] = None) -> None:
        self.strokes = strokes
        self.travels = travels or []
        self.start_pos = start_pos
        self._ink_path = None
        self._travel_path = None
        self._native_mesh = (
            native_mod.NativeStrokeMesh.from_strokes(strokes)
            if native_mod.is_available()
            else None
        )
        self._rect_cache = None
        self.update()

    def _content_rect(self):
        if self._rect_cache is not None:
            return self._rect_cache
        from ..core.geometry import BBox
        box = BBox()
        if self._native_mesh is not None and not self._native_mesh.is_empty:
            r = self._native_mesh.bbox()
            box.expand((r.left(), r.top()))
            box.expand((r.right(), r.bottom()))
        else:
            for s in self.strokes:
                for p in s.points:
                    box.expand(p)
        for a, b in self.travels:
            box.expand(a)
            box.expand(b)
        if self.start_pos is not None:
            box.expand(self.start_pos)
        if self._page_rect is not None:
            x0, y0, x1, y1 = self._page_rect
            box.expand((x0, y0))
            box.expand((x1, y1))
        self._rect_cache = box
        return box

    def _build_paths(self) -> None:
        """mm 坐标的绘制路径与空程路径（各构建一次，重绘复用）。"""
        if self._native_mesh is None:
            ink = QPainterPath()
            for s in self.strokes:
                if len(s.points) < 2:
                    continue
                ink.moveTo(*s.points[0])
                for p in s.points[1:]:
                    ink.lineTo(*p)
            self._ink_path = ink
        travel = QPainterPath()
        for a, b in self.travels:
            travel.moveTo(*a)
            travel.lineTo(*b)
        self._travel_path = travel

    def _compute_transform(self, box) -> tuple[float, float, float, float, float, float]:
        """计算 6 参数仿射矩阵 ``(a, b, c, d, tx, ty)``，保证原生渲染、回退路径与起点标记同源。

        映射方程：``px = a * x + b * y + tx``，``py = c * x + d * y + ty``。
        """
        margin = 12.0
        cx = (box.x0 + box.x1) * 0.5
        cy = (box.y0 + box.y1) * 0.5
        view_cx = self.width() * 0.5 + self._user_pan.x()
        view_cy = self.height() * 0.5 + self._user_pan.y()
        if self._swap_xy_display:
            u_span = max(1e-6, box.height)
            v_span = max(1e-6, box.width)
            s = min((self.width() - 2 * margin) / u_span,
                    (self.height() - 2 * margin) / v_span) * self._user_zoom
            su = -s if self._invert_x_display else s
            sv = s if self._invert_y_display else -s
            # x_screen 随 y 变化，y_screen 随 x 变化
            tx = view_cx - su * cy
            ty = view_cy - sv * cx
            return (0.0, su, sv, 0.0, tx, ty)
        w = max(1e-6, box.width)
        h = max(1e-6, box.height)
        s = min((self.width() - 2 * margin) / w,
                (self.height() - 2 * margin) / h) * self._user_zoom
        # 默认 mm（Y 向上）→ 像素（Y 向下）即 sv = -s；翻转预览分别取反
        su = -s if self._invert_x_display else s
        sv = s if self._invert_y_display else -s
        tx = view_cx - su * cx
        ty = view_cy - sv * cy
        return (su, 0.0, 0.0, sv, tx, ty)

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.15 if delta > 0 else (1.0 / 1.15)
        new_zoom = max(0.2, min(50.0, self._user_zoom * factor))
        ratio = new_zoom / self._user_zoom
        if abs(ratio - 1.0) > 1e-6:
            pos = event.position()
            vcx = self.width() * 0.5
            vcy = self.height() * 0.5
            # 围绕鼠标所在位置缩放
            dx = pos.x() - (vcx + self._user_pan.x())
            dy = pos.y() - (vcy + self._user_pan.y())
            self._user_pan = QPointF(
                pos.x() - vcx - dx * ratio,
                pos.y() - vcy - dy * ratio,
            )
            self._user_zoom = new_zoom
            self.update()
        event.accept()

    def mousePressEvent(self, event) -> None:
        if event.button() in (Qt.LeftButton, Qt.MiddleButton):
            self._dragging = True
            self._drag_last = event.position()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            cur = event.position()
            self._user_pan += cur - self._drag_last
            self._drag_last = cur
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._dragging:
            self._dragging = False
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.reset_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), QColor(255, 255, 255))
        box = self._content_rect()
        if box.is_empty:
            p.setPen(QColor(120, 120, 120))
            p.drawText(self.rect(), Qt.AlignCenter, tr("无路径"))
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(semantic_color("preview_border")), 1))
            p.drawRect(0, 0, self.width() - 1, self.height() - 1)
            return

        if self._travel_path is None or (self._native_mesh is None and self._ink_path is None):
            self._build_paths()

        a, b, c, d, tx, ty = self._compute_transform(box)

        p.save()
        # Qt QTransform 参数顺序为 (m11, m12, m21, m22, dx, dy)，
        # 对应 x' = m11*x + m21*y + dx，y' = m12*x + m22*y + dy，故传 (a, c, b, d, tx, ty)
        p.setTransform(QTransform(a, c, b, d, tx, ty), combine=False)
        if self._page_rect is not None:
            px0, py0, px1, py1 = self._page_rect
            pp = QPen(QColor(150, 155, 165))
            pp.setCosmetic(True)
            pp.setWidthF(1.0)
            pp.setStyle(Qt.DashLine)
            p.setPen(pp)
            p.setBrush(Qt.NoBrush)
            p.drawRect(px0, py0, px1 - px0, py1 - py0)
        if self.travels:
            tp = QPen(QColor(200, 120, 120))
            tp.setCosmetic(True)
            tp.setStyle(Qt.DashLine)
            p.setPen(tp)
            p.drawPath(self._travel_path)
        if self._native_mesh is None or not native_mod.is_available():
            pen = QPen(QColor(30, 60, 160))
            pen.setCosmetic(True)
            pen.setWidthF(1.3)
            p.setPen(pen)
            p.drawPath(self._ink_path)
        p.restore()

        if self._native_mesh is not None and native_mod.is_available() and not self._native_mesh.is_empty:
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
            pw = max(1, int(round(self.width() * dpr)))
            ph = max(1, int(round(self.height() * dpr)))
            transform6 = (
                a * dpr,
                b * dpr,
                c * dpr,
                d * dpr,
                tx * dpr,
                ty * dpr,
            )
            img = native_mod.get_gui_renderer().render_to_image(
                self._native_mesh,
                transform6,
                pw,
                ph,
                1.3,
                (30, 60, 160, 255),
                draw_single_points=False,
            )
            if img is not None:
                img.setDevicePixelRatio(dpr)
                p.save()
                p.setWorldTransform(QTransform())
                p.setRenderHint(QPainter.SmoothPixmapTransform, False)
                p.drawImage(QPointF(0.0, 0.0), img)
                p.restore()

        # 起点标记：优先画真实作业起笔点，未传入时回退至第一笔起笔处
        marker_pt = self.start_pos
        if marker_pt is None and self.strokes and self.strokes[0].points:
            marker_pt = self.strokes[0].points[0]
        if marker_pt is not None:
            fx = a * marker_pt[0] + b * marker_pt[1] + tx
            fy = c * marker_pt[0] + d * marker_pt[1] + ty
            p.setBrush(QColor(0, 160, 0))
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(fx, fy), 4, 4)

        # 右上角视角提示胶囊（如 180° 倒放预览）
        if self._rotation_badge:
            p.save()
            badge_font = QFont(self.font())
            badge_font.setPointSize(max(8, badge_font.pointSize() - 1))
            badge_font.setBold(True)
            p.setFont(badge_font)
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(self._rotation_badge)
            th = fm.height()
            pad_x, pad_y = 8, 4
            bw = tw + pad_x * 2
            bh = th + pad_y * 2
            bx = float(self.width()) - bw - 8.0
            by = 8.0
            p.setPen(QPen(QColor(190, 140, 40, 190), 1.0))
            p.setBrush(QColor(255, 248, 224, 232))
            p.drawRoundedRect(bx, by, bw, bh, 5.0, 5.0)
            p.setPen(QColor(110, 72, 8))
            p.drawText(
                QRect(int(round(bx)), int(round(by)), int(round(bw)), int(round(bh))),
                Qt.AlignCenter,
                self._rotation_badge,
            )
            p.restore()

        # 外框细边框：深浅主题下均清晰区分预览画布边界
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(semantic_color("preview_border")), 1))
        p.drawRect(0, 0, self.width() - 1, self.height() - 1)


class _LineNumberArea(QWidget):
    """代码编辑器左侧行号区。"""

    def __init__(self, editor: "_GCodeCodeEdit") -> None:
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:
        return QSize(self._editor.line_number_area_width(), 0)

    def paintEvent(self, event) -> None:
        self._editor.paint_line_numbers(event)


class _GCodeCodeEdit(QPlainTextEdit):
    """带左侧行号与当前行高亮的等宽 G-code 文本编辑器。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        f = QFont("monospace")
        f.setStyleHint(QFont.Monospace)
        self.setFont(f)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._line_area = _LineNumberArea(self)
        self.blockCountChanged.connect(self._update_line_number_width)
        self.updateRequest.connect(self._update_line_number_area)
        self.cursorPositionChanged.connect(self._highlight_current_line)
        self._update_line_number_width(0)
        self._highlight_current_line()

    def line_number_area_width(self) -> int:
        digits = len(str(max(1, self.blockCount())))
        return 10 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_line_number_width(self, _count: int) -> None:
        self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)

    def _update_line_number_area(self, rect: QRect, dy: int) -> None:
        if dy:
            self._line_area.scroll(0, dy)
        else:
            self._line_area.update(0, rect.y(), self._line_area.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_line_number_width(0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._line_area.setGeometry(
            QRect(cr.left(), cr.top(), self.line_number_area_width(), cr.height())
        )

    def _highlight_current_line(self) -> None:
        sels = []
        if not self.isReadOnly():
            sel = QTextEdit.ExtraSelection()
            base = self.palette().base().color()
            hl = (
                QColor(255, 255, 255, 18)
                if base.lightness() < 128
                else QColor(0, 0, 0, 14)
            )
            sel.format.setBackground(hl)
            sel.format.setProperty(QTextFormat.FullWidthSelection, True)
            sel.cursor = self.textCursor()
            sel.cursor.clearSelection()
            sels.append(sel)
        self.setExtraSelections(sels)

    def paint_line_numbers(self, event) -> None:
        painter = QPainter(self._line_area)
        base = self.palette().base().color()
        is_dark = base.lightness() < 128
        bg = QColor(36, 39, 46) if is_dark else QColor(242, 244, 247)
        fg = QColor(135, 142, 155) if is_dark else QColor(120, 128, 140)
        painter.fillRect(event.rect(), bg)

        block = self.firstVisibleBlock()
        block_num = block.blockNumber()
        top = round(
            self.blockBoundingGeometry(block).translated(self.contentOffset()).top()
        )
        bottom = top + round(self.blockBoundingRect(block).height())
        lh = self.fontMetrics().height()

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.setPen(fg)
                painter.drawText(
                    0,
                    top,
                    self._line_area.width() - 5,
                    lh,
                    Qt.AlignRight | Qt.AlignVCenter,
                    str(block_num + 1),
                )
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            block_num += 1


def _pen_mode_display(parsed: ParsedGCode) -> str:
    """把自动推断到的抬落笔方式格式化为简短中文描述。"""
    m = parsed.inferred_pen_mode
    if m == PEN_Z and parsed.inferred_pen_up_z is not None:
        if parsed.inferred_pen_down_z is not None:
            return trf(
                'Z 轴（抬 {v0:g} / 落 {v1:g} mm）',
                v0=parsed.inferred_pen_up_z,
                v1=parsed.inferred_pen_down_z,
            )
        return trf('Z 轴（抬 {v0:g} mm）', v0=parsed.inferred_pen_up_z)
    if m == PEN_SERVO_ANGLE:
        return tr("舵机角度 (S)")
    if m == PEN_M3M5:
        return tr("主轴 M3/M5")
    if m == PEN_M7M9:
        return tr("冷却 M7/M9")
    if m == PEN_LASER:
        return tr("激光 M3/S")
    return tr("G0 空程 / G1 绘制")


class GCodeEditorDialog(QDialog):
    """可编辑 G-code 的预览、保存与直接发送到机器窗口。"""

    def __init__(
        self,
        *,
        text: str = "",
        file_path: Optional[str] = None,
        parsed: Optional[ParsedGCode] = None,
        strokes: Optional[list[Stroke]] = None,
        travels: Optional[list[tuple]] = None,
        start_pos: Optional[tuple[float, float]] = None,
        result: Optional[GCodeResult] = None,
        page_rect: Optional[tuple[float, float, float, float]] = None,
        rotated_180: bool = False,
        machine_to_page_fn: Optional[Callable[[tuple[float, float]], tuple[float, float]]] = None,
        send_callback: Optional[Callable[[list[str], float, str, Optional[dict]], bool]] = None,
        machine_panel=None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._file_path: Optional[str] = str(file_path) if file_path else None
        self._send_callback = send_callback
        self._machine_panel = machine_panel
        self._parsed: Optional[ParsedGCode] = parsed
        self._result: Optional[GCodeResult] = result
        self._page_rect = tuple(float(v) for v in page_rect) if page_rect is not None else None
        self._orig_page_rect = self._page_rect
        self._rotated_180: bool = bool(rotated_180)
        self._orig_rotated_180: bool = self._rotated_180
        self._machine_to_page_fn = machine_to_page_fn
        self._dirty: bool = False
        self.confirm_on_close: bool = True

        self._reparse_timer = QTimer(self)
        self._reparse_timer.setSingleShot(True)
        self._reparse_timer.timeout.connect(self._reparse_from_text)

        self.resize(960, 660)
        root = QVBoxLayout(self)
        root.setSpacing(6)

        # ---- 顶部工具条 ----
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.open_btn = QPushButton(tr("打开 G-code…"))
        self.open_btn.clicked.connect(self.open_file)
        self.save_btn = QPushButton(tr("保存"))
        self.save_btn.setToolTip(tr("保存到当前文件（Ctrl+S）"))
        self.save_btn.clicked.connect(self.save_file)
        self.save_as_btn = QPushButton(tr("另存为…"))
        self.save_as_btn.clicked.connect(self.save_file_as)
        self.reload_btn = QPushButton(tr("重新载入"))
        self.reload_btn.clicked.connect(self.reload_file)
        self.reload_btn.setEnabled(bool(self._file_path))
        self.invert_x_check = QCheckBox(tr("翻转 X 轴"))
        self.invert_x_check.setToolTip(
            tr("仅影响左侧路径显示方向（适配原点在右侧或倒放机台），不改写 G-code 内容。"))
        self.invert_x_check.toggled.connect(self._on_invert_x_toggled)
        self.invert_y_check = QCheckBox(tr("翻转 Y 轴"))
        self.invert_y_check.setToolTip(
            tr("仅影响左侧路径显示方向（部分机器原点在左上角时导出的 Y 坐标为负值），不改写 G-code 内容。"))
        self.invert_y_check.toggled.connect(self._on_invert_y_toggled)
        self.swap_xy_check = QCheckBox(tr("对调 X/Y"))
        self.swap_xy_check.setToolTip(
            tr("仅影响左侧路径显示方向（配合 X/Y 翻转适配旋转 90°/180° 装机视角），不改写 G-code 内容。"))
        self.swap_xy_check.toggled.connect(self._on_swap_xy_toggled)

        for w in (self.open_btn, self.save_btn, self.save_as_btn, self.reload_btn):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.invert_x_check)
        bar.addWidget(self.invert_y_check)
        bar.addWidget(self.swap_xy_check)
        root.addLayout(bar)

        # ---- 中部分栏：左侧路径预览 + 右侧 G-code 代码编辑 ----
        split = QSplitter(Qt.Horizontal)
        root.addWidget(split, 1)

        self.preview = GCodePreview()
        split.addWidget(self.preview)

        self.text = _GCodeCodeEdit()
        split.addWidget(self.text)
        split.setSizes([520, 440])

        # ---- 统计信息 ----
        self.info_label = QLabel()
        self.info_label.setWordWrap(True)
        root.addWidget(self.info_label)

        # ---- 运行时发送状态提示（自动换行完整展示，不截断报错详情） ----
        self.runtime_label = QLabel()
        self.runtime_label.setWordWrap(True)
        self.runtime_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        set_role(self.runtime_label, "muted")
        self.runtime_label.setVisible(False)
        root.addWidget(self.runtime_label)

        # ---- 底部图例 + 机器控制/发送按钮 ----
        legend_row = QHBoxLayout()
        legend_row.setContentsMargins(0, 0, 0, 0)
        legend_row.setSpacing(14)
        for swatch, color, label_txt in (
            ("━", "#1e3ca0", tr("绘制路径")),
            ("┄", "#c87878", tr("空程移动")),
            ("●", "#00a000", tr("起点")),
        ):
            item = QHBoxLayout()
            item.setContentsMargins(0, 0, 0, 0)
            item.setSpacing(4)
            mark = QLabel(swatch)
            mark.setStyleSheet(f"color: {color}; font-weight: bold;")
            lab = QLabel(label_txt)
            set_role(lab, "muted")
            item.addWidget(mark)
            item.addWidget(lab)
            legend_row.addLayout(item)
        legend_row.addStretch(1)

        self.send_btn = QPushButton(tr("发送到机器"))
        set_role(self.send_btn, "primary")
        self.send_btn.clicked.connect(self._on_send_clicked)
        self.pause_btn = QPushButton(tr("暂停"))
        self.pause_btn.clicked.connect(self._on_pause_clicked)
        self.abort_btn = QPushButton(tr("中止"))
        set_role(self.abort_btn, "danger")
        self.abort_btn.clicked.connect(self._on_abort_clicked)
        self.close_btn = QPushButton(tr("关闭"))
        self.close_btn.clicked.connect(self.close)

        has_machine_ctrl = (self._send_callback is not None or self._machine_panel is not None)
        self.send_btn.setVisible(self._send_callback is not None)
        self.pause_btn.setVisible(has_machine_ctrl and self._machine_panel is not None)
        self.abort_btn.setVisible(has_machine_ctrl and self._machine_panel is not None)
        for btn in (self.send_btn, self.pause_btn, self.abort_btn, self.close_btn):
            legend_row.addWidget(btn)
        root.addLayout(legend_row)

        # 快捷键 Ctrl+S 保存
        sc_save = QShortcut(QKeySequence.Save, self)
        sc_save.activated.connect(self.save_file)

        # 初始化文本与预览
        init_text = text if text else (result.text() if result is not None else "")
        with block_signals(self.text):
            self.text.setPlainText(init_text)

        if self._parsed is None and (strokes is None or result is None):
            self._parsed = parse_gcode(
                init_text,
                accel_xy=self._accel_xy(),
            )
        if self._parsed is not None:
            self.preview.set_paths(
                self._parsed.strokes,
                self._parsed.travels,
                start_pos=self._parsed.start_pos,
            )
        elif strokes is not None:
            self.preview.set_paths(strokes, travels, start_pos=start_pos)
        badge = tr("已旋转 180°（机台倒放视角）") if self._rotated_180 else ""
        self.preview.set_page_overlay(self._page_rect, badge)
        self._update_info_label()
        self._update_title()

        self.text.textChanged.connect(self._on_text_changed)

        self._state_timer: Optional[QTimer] = None
        if self._machine_panel is not None:
            self._sync_machine_buttons()
            self._state_timer = QTimer(self)
            self._state_timer.timeout.connect(self._sync_machine_buttons)
            self._state_timer.start(150)

        localize_dialog_buttons(self)
        fit_dialog_to_screen(self, 960, 660)

    def _accel_xy(self) -> float:
        if self._machine_panel is None:
            return 0.0
        prof = getattr(self._machine_panel.link, "profile", None)
        if prof is None:
            return 0.0
        return float(getattr(prof, "accel_xy", 0.0) or 0.0)

    def _on_invert_x_toggled(self, checked: bool) -> None:
        self.preview.set_invert_x_display(checked)

    def _on_invert_y_toggled(self, checked: bool) -> None:
        self.preview.set_invert_y_display(checked)

    def _on_swap_xy_toggled(self, checked: bool) -> None:
        self.preview.set_swap_xy_display(checked)

    def _on_text_changed(self) -> None:
        if not self._dirty:
            self._dirty = True
            self._update_title()
        delay = 800 if self.text.blockCount() > 20000 else 350
        self._reparse_timer.start(delay)

    def _reparse_from_text(self) -> ParsedGCode:
        parsed = parse_gcode(
            self.text.toPlainText(),
            accel_xy=self._accel_xy(),
        )
        self._parsed = parsed
        self._result = None
        if self._machine_to_page_fn is not None and self._orig_page_rect is not None:
            # 页面生成的预览持有坐标逆映射：将机器路径映回页面坐标系，避免编辑后画面倒转跳变
            inv = self._machine_to_page_fn
            mapped_strokes = [
                Stroke([inv(p) for p in s.points], s.closed, s.role, s.group)
                for s in parsed.strokes
                if s.points
            ]
            mapped_travels = [(inv(a), inv(b)) for a, b in parsed.travels]
            mapped_start = inv(parsed.start_pos) if parsed.start_pos is not None else None
            self._page_rect = self._orig_page_rect
            self._rotated_180 = self._orig_rotated_180
            badge = tr("已按 180° 旋转导出") if self._rotated_180 else ""
            self.preview.set_page_overlay(self._page_rect, badge)
            self.preview.set_paths(
                mapped_strokes,
                mapped_travels,
                start_pos=mapped_start,
            )
        else:
            # 独立打开的外部 G-code 无逆映射：保持机器坐标系，清除旧页面外框避免错位
            self._page_rect = None
            self._rotated_180 = False
            self.preview.set_page_overlay(None, "")
            self.preview.set_paths(
                parsed.strokes,
                parsed.travels,
                start_pos=parsed.start_pos,
            )
        self._update_info_label()
        return parsed

    def current_parsed(self) -> ParsedGCode:
        """若存在待执行的防抖重解析则立即执行，确保发送与统计都是最新版本。"""
        if self._reparse_timer.isActive():
            self._reparse_timer.stop()
            return self._reparse_from_text()
        if self._parsed is None:
            return self._reparse_from_text()
        return self._parsed

    def _update_title(self) -> None:
        name = Path(self._file_path).name if self._file_path else tr("G-code 预览")
        mark = " *" if self._dirty else ""
        if self._file_path:
            self.setWindowTitle(trf('G-code 编辑器 — {v0}{v1}', v0=name, v1=mark))
        else:
            self.setWindowTitle(f"{name}{mark}")

    def _update_info_label(self) -> None:
        if self._parsed is not None:
            p = self._parsed
            raw_lines = self.text.blockCount()
            parts = [
                trf(
                    '共 {v0} 行（有效 {v1} 条）\u3000|\u3000笔画 {v2} 条\u3000|\u3000绘制 {v3:.1f} mm\u3000|\u3000空程 {v4:.1f} mm\u3000|\u3000预计 {v5}',
                    v0=raw_lines,
                    v1=p.command_count,
                    v2=p.stroke_count,
                    v3=p.draw_length,
                    v4=p.travel_length,
                    v5=format_duration(p.estimated_seconds),
                )
            ]
            extra = [trf('笔控：{v0}', v0=_pen_mode_display(p))]
            if p.bounds is not None:
                x0, x1, y0, y1 = p.bounds
                extra.append(
                    trf('范围 X[{v0:.1f}, {v1:.1f}] Y[{v2:.1f}, {v3:.1f}] mm',
                        v0=x0, v1=x1, v2=y0, v3=y1)
                )
            if p.z_range is not None:
                extra.append(trf('Z[{v0:g}, {v1:g}]', v0=p.z_range[0], v1=p.z_range[1]))
            parts.append("\u3000|\u3000".join(extra))
            self.info_label.setText("\n".join(parts))
            return

        if self._result is not None:
            r = self._result
            info_text = trf(
                '共 {v0} 行\u3000|\u3000笔画 {v1} 条\u3000|\u3000绘制 {v2:.1f} mm\u3000|\u3000空程 {v3:.1f} mm\u3000|\u3000预计 {v4}',
                v0=len(r.lines),
                v1=r.stroke_count,
                v2=r.draw_length,
                v3=r.travel_length,
                v4=format_duration(r.estimated_seconds),
            )
            if self._rotated_180:
                info_text += "\u3000|\u3000" + tr("导出视角：已旋转 180°")
            stripped_n = int(getattr(r, "stripped_forbidden_count", 0) or 0)
            if stripped_n > 0:
                cmds = ", ".join(getattr(r, "stripped_forbidden_commands", []) or [])
                info_text += "\n" + trf(
                    "已按禁用规则剔除 {v0} 条指令（{v1}）",
                    v0=stripped_n,
                    v1=cmds,
                )
            if getattr(r, "suggested_draw_feed", 0.0) > 0:
                info_text += trf(
                    '\n提示：当前书写速度按本机加速度跑不满，一半笔画实际可达约 {v0:.0f} mm/min（耗时估算已按真实速度模型计算）',
                    v0=r.suggested_draw_feed,
                )
            self.info_label.setText(info_text)

    def _sync_machine_buttons(self) -> None:
        mp = self._machine_panel
        if mp is None:
            return
        link = mp.link
        st = link.state
        self.send_btn.setEnabled(
            st not in (State.RUNNING, State.PAUSED, State.ALARM)
        )
        if st is State.PAUSED:
            self.pause_btn.setText(tr("继续"))
            self.pause_btn.setEnabled(True)
        elif st is State.RUNNING:
            self.pause_btn.setText(tr("暂停"))
            self.pause_btn.setEnabled(True)
        else:
            self.pause_btn.setText(tr("暂停"))
            self.pause_btn.setEnabled(False)
        self.abort_btn.setEnabled(st in (State.RUNNING, State.PAUSED))
        # 同步展示机器面板运行时进度/错误提示，确保在弹窗发送时不被截断
        msg = (mp.progress_label.text() or "").strip()
        show_msg = bool(msg and msg != tr("—"))
        self.runtime_label.setVisible(show_msg)
        if show_msg:
            self.runtime_label.setText(msg)
            self.runtime_label.setToolTip(msg)

    def _on_send_clicked(self) -> None:
        if self._send_callback is None:
            return
        # 若从「生成预览」打开且未做任何编辑，直接沿用原生成结果，避免重解析丢失自定义指令或切换预览坐标系
        if not self._dirty and self._result is not None:
            raw_lines = [ln.strip() for ln in self._result.lines if ln.strip()]
            if not raw_lines:
                QMessageBox.information(self, tr("发送到机器"), tr("当前没有可发送的 G-code 指令。"))
                return
            source_name = Path(self._file_path).name if self._file_path else tr("G-code 预览")
            self._send_callback(
                raw_lines,
                float(self._result.draw_length or 0.0),
                source_name,
                None,
            )
            self._sync_machine_buttons()
            return
        parsed = self.current_parsed()
        if not parsed.lines:
            QMessageBox.information(self, tr("发送到机器"), tr("当前没有可发送的 G-code 指令。"))
            return
        pen_hint: dict = {}
        if parsed.inferred_pen_mode:
            pen_hint["pen_mode"] = parsed.inferred_pen_mode
        if parsed.inferred_pen_up_z is not None:
            pen_hint["pen_up_z"] = parsed.inferred_pen_up_z
        if parsed.inferred_pen_down_z is not None:
            pen_hint["pen_down_z"] = parsed.inferred_pen_down_z
        if parsed.inferred_pen_up_s is not None:
            pen_hint["pen_up_s"] = parsed.inferred_pen_up_s
        if parsed.inferred_pen_down_s is not None:
            pen_hint["pen_down_s"] = parsed.inferred_pen_down_s
        source_name = Path(self._file_path).name if self._file_path else tr("G-code 编辑器")
        self._send_callback(
            parsed.lines,
            parsed.draw_length,
            source_name,
            pen_hint or None,
        )
        self._sync_machine_buttons()

    def _on_pause_clicked(self) -> None:
        if self._machine_panel is not None:
            self._machine_panel._toggle_pause()
            self._sync_machine_buttons()

    def _on_abort_clicked(self) -> None:
        if self._machine_panel is not None:
            self._machine_panel._abort()
            self._sync_machine_buttons()

    def _confirm_discard_edit(self) -> bool:
        if not self._dirty or not self.confirm_on_close or not self.isVisible():
            return True
        choice = ask_save_discard_cancel(
            self,
            tr("未保存的 G-code 修改"),
            tr("当前 G-code 内容有未保存的修改，是否保存？"),
        )
        if choice == "save":
            return self.save_file()
        return choice == "discard"

    def load_file(self, path: str | Path) -> bool:
        """从磁盘加载指定 G-code 文件到编辑器并刷新预览。"""
        p = str(path)
        try:
            content = load_gcode_file(p)
        except Exception as exc:
            QMessageBox.critical(self, tr("打开失败"), f"{p}\n\n{exc}")
            return False
        self._file_path = p
        self._dirty = False
        self._reparse_timer.stop()
        # 切换为外部 G-code 文件时清空旧的页面逆映射，避免误将外部机器坐标映回原页面
        self._machine_to_page_fn = None
        self._orig_page_rect = None
        self._orig_rotated_180 = False
        with block_signals(self.text):
            self.text.setPlainText(content)
        self._reparse_from_text()
        self.preview.reset_view()
        self.reload_btn.setEnabled(True)
        self._update_title()
        return True

    def open_file(self) -> bool:
        if not self._confirm_discard_edit():
            return False
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("打开 G-code 文件"),
            filedialog.start_dir(),
            tr("G-code 文件 (*.gcode *.nc *.ngc);;所有文件 (*)"),
        )
        if not path:
            return False
        filedialog.remember(path)
        return self.load_file(path)

    def reload_file(self) -> bool:
        if not self._file_path:
            return False
        if not self._confirm_discard_edit():
            return False
        return self.load_file(self._file_path)

    def save_file(self) -> bool:
        if not self._file_path:
            return self.save_file_as()
        try:
            save_gcode_file(self._file_path, self.text.toPlainText())
        except Exception as exc:
            QMessageBox.critical(self, tr("保存失败"), str(exc))
            return False
        self._dirty = False
        self._update_title()
        return True

    def save_file_as(self) -> bool:
        default_name = Path(self._file_path).name if self._file_path else "output.gcode"
        path, _ = QFileDialog.getSaveFileName(
            self,
            tr("保存 G-code"),
            filedialog.path_for(default_name),
            tr("G-code (*.gcode *.nc *.ngc);;所有文件 (*)"),
        )
        if not path:
            return False
        if Path(path).suffix.lower() not in (".gcode", ".nc", ".ngc"):
            path += ".gcode"
        filedialog.remember(path)
        try:
            save_gcode_file(path, self.text.toPlainText())
        except Exception as exc:
            QMessageBox.critical(self, tr("保存失败"), str(exc))
            return False
        self._file_path = path
        self._dirty = False
        self.reload_btn.setEnabled(True)
        self._update_title()
        return True

    def closeEvent(self, event) -> None:
        if not self._confirm_discard_edit():
            event.ignore()
            return
        if self._reparse_timer.isActive():
            self._reparse_timer.stop()
        if self._state_timer is not None:
            self._state_timer.stop()
        super().closeEvent(event)


class GCodePreviewDialog(GCodeEditorDialog):
    """兼容原有接口的 G-code 预览对话框（现已支持直接编辑、保存与发送）。"""

    def __init__(
        self,
        result: GCodeResult,
        strokes: list[Stroke],
        travels: Optional[list[tuple]] = None,
        parent=None,
        *,
        start_pos: Optional[tuple[float, float]] = None,
        page_rect: Optional[tuple[float, float, float, float]] = None,
        rotated_180: bool = False,
        machine_to_page_fn: Optional[Callable[[tuple[float, float]], tuple[float, float]]] = None,
        send_callback: Optional[Callable[[list[str], float, str, Optional[dict]], bool]] = None,
        machine_panel=None,
    ) -> None:
        super().__init__(
            text=result.text(),
            file_path=None,
            parsed=None,
            strokes=strokes,
            travels=travels,
            start_pos=start_pos,
            result=result,
            page_rect=page_rect,
            rotated_180=rotated_180,
            machine_to_page_fn=machine_to_page_fn,
            send_callback=send_callback,
            machine_panel=machine_panel,
            parent=parent,
        )
        self.setWindowTitle(tr("G-code 预览"))
