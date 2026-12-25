"""富内容插入对话框：Markdown 表格 / LaTeX 公式 / LaTeX 文档 / SVG 导入。

一个对话框按「类型」切换编辑区，统一返回 (kind, payload)。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
    QTransform,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


from .. import _native as native_mod
from ..core.geometry import BBox
from ..core.strokes import ROLE_GLYPH, Stroke
from ..i18n import is_english, tr, trf
from ..content import (
    dxf_available,
    pdf_available,
    render_equation,
    render_markdown,
    svg_available,
    toolchain_report,
)
from ..content.tikz import TIKZ_SAMPLE, tikz_report
from ..fonts import resolve_fonts
from ..fonts.builder import TextSpec
from ..fonts.manager import FontManager
from ..perturb.engine import perturb_strokes
from . import filedialog
from .perturb_panel import PerturbPanel
from .style import (block_signals, fit_dialog_to_screen, localize_dialog_buttons,
                    set_role, spin, unify_inputs)
from .theme import THEME_DARK, current_theme, semantic_color, theme_active

# 类型标识
KIND_MARKDOWN = "markdown"
KIND_EQUATION = "equation"
KIND_LATEX = "latex"
KIND_TIKZ = "tikz"
KIND_SVG = "svg"
KIND_PDF = "pdf"
KIND_DXF = "dxf"

_MD_SAMPLE = """# 标题

段落文字，含公式 $a^2+b^2=c^2$ 与 **强调**。

| 列一 | 列二 | 列三 |
|:-----|:----:|-----:|
| 甲 | 1 | 3.14 |
| 乙 | 2 | 2.72 |
"""

_EQ_SAMPLE = r"\frac{-b \pm \sqrt{b^2-4ac}}{2a}"

_LATEX_SAMPLE = r"""\section*{勾股定理}
设直角三角形两直角边为 $a, b$，斜边为 $c$，则
\[ a^2 + b^2 = c^2 \]
"""


@dataclass
class ContentPayload:
    kind: str
    data: dict[str, Any]


class VectorPreviewWidget(QWidget):
    """交互式矢量预览画布（支持滚轮缩放、拖拽平移、双击适应窗口及几何/文字配色区分）。"""

    zoomChanged = Signal(float)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._strokes: list[Stroke] = []
        self._geom_strokes: list[Stroke] = []
        self._glyph_strokes: list[Stroke] = []
        self._geom_path: Optional[QPainterPath] = None
        self._glyph_path: Optional[QPainterPath] = None
        self._geom_mesh: Optional[Any] = None
        self._glyph_mesh: Optional[Any] = None
        self._box: Optional[BBox] = None
        self._placeholder: str = tr("选择文件后在此预览")
        self._user_zoom: float = 1.0
        self._user_pan: QPointF = QPointF(0.0, 0.0)
        self._dragging: bool = False
        self._drag_last = QPointF()
        self.setMinimumSize(240, 220)
        self.setToolTip(tr("滚轮缩放，拖拽平移，双击适应窗口"))

    def _is_dark_surface(self) -> bool:
        if theme_active():
            return current_theme() == THEME_DARK
        return self.palette().window().color().lightness() < 128

    def surface_bg_color(self) -> QColor:
        """返回与当前界面主题无缝融合的画布底色。"""
        if theme_active():
            return QColor(semantic_color("field_bg"))
        return self.palette().base().color()

    def set_strokes(
        self,
        strokes: list[Stroke],
        *,
        placeholder: str = "",
        reset_view: bool = True,
    ) -> None:
        """更新待预览的矢量笔画（可选重置视角）。"""
        self._strokes = list(strokes)
        self._geom_strokes = [s for s in self._strokes if s.role != ROLE_GLYPH]
        self._glyph_strokes = [s for s in self._strokes if s.role == ROLE_GLYPH]
        self._geom_path = None
        self._glyph_path = None
        self._geom_mesh = (
            native_mod.NativeStrokeMesh.from_strokes(self._geom_strokes)
            if self._geom_strokes and native_mod.is_available()
            else None
        )
        self._glyph_mesh = (
            native_mod.NativeStrokeMesh.from_strokes(self._glyph_strokes)
            if self._glyph_strokes and native_mod.is_available()
            else None
        )
        box = BBox.from_points(p for s in self._strokes for p in s.points)
        self._box = None if box.is_empty else box
        if placeholder:
            self._placeholder = placeholder
        if reset_view:
            self._user_zoom = 1.0
            self._user_pan = QPointF(0.0, 0.0)
            self.zoomChanged.emit(self._user_zoom)
        self.update()

    def clear(self, placeholder: str = "") -> None:
        """清空预览内容并显示占位提示。"""
        self.set_strokes([], placeholder=placeholder or tr("选择文件后在此预览"), reset_view=True)

    def reset_view(self) -> None:
        """恢复自适应居中视图。"""
        self._user_zoom = 1.0
        self._user_pan = QPointF(0.0, 0.0)
        self.zoomChanged.emit(self._user_zoom)
        self.update()

    def stroke_count(self) -> int:
        return len(self._strokes)

    def zoom(self) -> float:
        return self._user_zoom

    def content_size_mm(self) -> tuple[float, float]:
        if self._box is None or self._box.is_empty:
            return (0.0, 0.0)
        return (self._box.width, self._box.height)

    @staticmethod
    def _strokes_to_qpath(strokes: list[Stroke]) -> QPainterPath:
        path = QPainterPath()
        for s in strokes:
            if len(s.points) < 2:
                continue
            path.moveTo(*s.points[0])
            for p in s.points[1:]:
                path.lineTo(*p)
        return path

    def _compute_transform(self, box: BBox) -> tuple[float, float, float, float]:
        """计算 `(scale_x, scale_y, tx, ty)`，兼容退化单轴线段并保持居中适配。"""
        span_w = box.width if box.width > 1e-4 else max(box.height, 1.0)
        span_h = box.height if box.height > 1e-4 else max(box.width, 1.0)
        margin = 14.0
        vw = max(20.0, self.width() - 2 * margin)
        vh = max(20.0, self.height() - 2 * margin)
        s = min(vw / span_w, vh / span_h) * self._user_zoom
        cx = (box.x0 + box.x1) * 0.5
        cy = (box.y0 + box.y1) * 0.5
        view_cx = self.width() * 0.5 + self._user_pan.x()
        view_cy = self.height() * 0.5 + self._user_pan.y()
        scale_x = s
        scale_y = -s
        tx = view_cx - scale_x * cx
        ty = view_cy - scale_y * cy
        return scale_x, scale_y, tx, ty

    def wheelEvent(self, event) -> None:
        if self._box is None:
            super().wheelEvent(event)
            return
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
            dx = pos.x() - (vcx + self._user_pan.x())
            dy = pos.y() - (vcy + self._user_pan.y())
            self._user_pan = QPointF(
                pos.x() - vcx - dx * ratio,
                pos.y() - vcy - dy * ratio,
            )
            self._user_zoom = new_zoom
            self.zoomChanged.emit(self._user_zoom)
            self.update()
        event.accept()

    def mousePressEvent(self, event) -> None:
        if self._box is not None and event.button() in (Qt.LeftButton, Qt.MiddleButton):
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
        if event.button() == Qt.LeftButton and self._box is not None:
            self.reset_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _draw_stroke_group(
        self,
        p: QPainter,
        mesh: Optional[Any],
        strokes: list[Stroke],
        path_attr: str,
        rgba: tuple[int, int, int, int],
        scale_x: float,
        scale_y: float,
        tx: float,
        ty: float,
    ) -> None:
        if not strokes:
            return
        if mesh is not None and native_mod.is_available() and not mesh.is_empty:
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
            pw = max(1, int(round(self.width() * dpr)))
            ph = max(1, int(round(self.height() * dpr)))
            transform6 = (
                scale_x * dpr,
                0.0,
                0.0,
                scale_y * dpr,
                tx * dpr,
                ty * dpr,
            )
            img = native_mod.get_gui_renderer().render_to_image(
                mesh, transform6, pw, ph, 1.2, rgba, draw_single_points=False,
            )
            if img is not None:
                img.setDevicePixelRatio(dpr)
                p.save()
                p.setWorldTransform(QTransform())
                p.setRenderHint(QPainter.SmoothPixmapTransform, False)
                p.drawImage(QPointF(0.0, 0.0), img)
                p.restore()
                return
        path = getattr(self, path_attr)
        if path is None:
            path = self._strokes_to_qpath(strokes)
            setattr(self, path_attr, path)
        p.save()
        p.translate(tx, ty)
        p.scale(scale_x, scale_y)
        pen = QPen(QColor(*rgba))
        pen.setCosmetic(True)
        pen.setWidthF(1.2)
        p.setPen(pen)
        p.drawPath(path)
        p.restore()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        frame_rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(frame_rect, 6.0, 6.0)
        bg = self.surface_bg_color()
        dark = self._is_dark_surface()
        p.fillPath(clip, bg)

        border_color = QColor(semantic_color("field_border" if dark else "preview_border"))
        box = self._box
        if box is None or box.is_empty:
            p.setPen(QColor(semantic_color("muted")))
            p.drawText(self.rect(), Qt.AlignCenter, self._placeholder)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(border_color, 1))
            p.drawPath(clip)
            return

        scale_x, scale_y, tx, ty = self._compute_transform(box)
        p.save()
        p.setClipPath(clip)

        # 浅灰虚线包围盒参考框
        if box.width > 1e-4 or box.height > 1e-4:
            p.save()
            p.translate(tx, ty)
            p.scale(scale_x, scale_y)
            bpen = QPen(QColor(255, 255, 255, 38) if dark else QColor(0, 0, 0, 34))
            bpen.setCosmetic(True)
            bpen.setWidthF(1.0)
            bpen.setStyle(Qt.DashLine)
            p.setPen(bpen)
            p.setBrush(Qt.NoBrush)
            p.drawRect(QRectF(
                box.x0,
                box.y0,
                max(box.width, 1e-4),
                max(box.height, 1e-4),
            ))
            p.restore()

        geom_rgba = (108, 182, 255, 255) if dark else (30, 60, 160, 255)
        glyph_rgba = (238, 241, 246, 255) if dark else (24, 24, 24, 255)
        self._draw_stroke_group(
            p, self._geom_mesh, self._geom_strokes, "_geom_path",
            geom_rgba, scale_x, scale_y, tx, ty,
        )
        self._draw_stroke_group(
            p, self._glyph_mesh, self._glyph_strokes, "_glyph_path",
            glyph_rgba, scale_x, scale_y, tx, ty,
        )
        p.restore()

        # 圆角细边框收口，无缝融入对话框界面
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(border_color, 1))
        p.drawPath(clip)


class ContentDialog(QDialog):
    """富内容编辑对话框。"""

    def __init__(self, manager: FontManager, initial_kind: str = KIND_MARKDOWN,
                 parent: Optional[QWidget] = None,
                 default_font_chain: Optional[list[str]] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("插入富内容"))
        self.manager = manager
        self._default_font_chain = list(default_font_chain or [])
        self._vector_import_cache: dict[str, tuple[tuple, Any]] = {}
        self._last_preview_source_key: Optional[tuple] = None
        self._preview_shown_kind: Optional[str] = None
        self._suppress_preview: bool = False
        self._build_ui()
        self._suppress_preview = True
        try:
            self._select_kind(initial_kind)
        finally:
            self._suppress_preview = False
        self._update_preview()
        # 内容区最小高度约 840px（Markdown 页嵌了整套扰动面板）——
        # 先在 stack 里套滚动区，再按屏幕收敛默认尺寸，768 高的笔记本
        # 屏幕也能完整操作；矢量预览无缝嵌入下方并在无内容时自动折叠。
        self.setMinimumWidth(500)   # 英文页最小宽约 440，留出滚动条/边距
        fit_dialog_to_screen(self, 780, 720)

    @staticmethod
    def _make_param_form() -> QFormLayout:
        """构造右对齐标签、等宽伸缩输入域的参数表单。"""
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        return form

    @staticmethod
    def _scroll_page(page: QWidget, *, allow_horizontal: bool = False) -> QScrollArea:
        """把页签内容放进滚动区：窗口变矮时滚动，而不是把对话框顶出屏幕。"""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        # 矢量导入页采用左右分栏，左侧按需允许横向滚动防止英文长标签被裁切
        area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarAsNeeded if allow_horizontal else Qt.ScrollBarAlwaysOff
        )
        area.setWidget(page)
        return area

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel(tr("类型:")))
        self.kind_combo = QComboBox()
        self.kind_combo.addItem(tr("Markdown（含表格）"), KIND_MARKDOWN)
        self.kind_combo.addItem(tr("LaTeX 公式"), KIND_EQUATION)
        self.kind_combo.addItem(tr("LaTeX 文档"), KIND_LATEX)
        self.kind_combo.addItem(tr("TikZ 图形"), KIND_TIKZ)
        self.kind_combo.addItem(tr("SVG 矢量图"), KIND_SVG)
        self.kind_combo.addItem(tr("PDF 文档"), KIND_PDF)
        self.kind_combo.addItem(tr("CAD DXF 图纸"), KIND_DXF)
        self.kind_combo.currentIndexChanged.connect(
            lambda: self._select_kind(self.kind_combo.currentData()))
        top.addWidget(self.kind_combo)
        top.addStretch(1)
        root.addLayout(top)

        self._body_splitter = QSplitter(Qt.Horizontal)
        self._body_splitter.setHandleWidth(6)
        self._body_splitter.setChildrenCollapsible(False)
        self.stack = QStackedWidget()
        self._body_splitter.addWidget(self.stack)

        # 右侧交互式矢量预览画布（仅 SVG / PDF / DXF 有有效内容时展开，无内容自动折叠）
        self.vector_preview_panel = QWidget()
        vp_lay = QVBoxLayout(self.vector_preview_panel)
        vp_lay.setContentsMargins(6, 0, 0, 0)
        vp_lay.setSpacing(0)
        self.vector_preview = VectorPreviewWidget()
        vp_lay.addWidget(self.vector_preview, 1)

        self._body_splitter.addWidget(self.vector_preview_panel)
        # 左栏保持参数区最小需求宽度，额外窗口空间全部交给右侧矢量预览
        self._body_splitter.setStretchFactor(0, 0)
        self._body_splitter.setStretchFactor(1, 1)
        self.vector_preview_panel.setVisible(False)
        root.addWidget(self._body_splitter, 1)

        self._build_markdown_page()
        self._build_equation_page()
        self._build_latex_page()
        self._build_tikz_page()
        self._build_svg_page()
        self._build_pdf_page()
        self._build_dxf_page()

        # 底部状态行：左侧统计信息，右侧并入预览缩放与适应窗口按钮（无预览时隐藏）
        info_row = QHBoxLayout()
        info_row.setSpacing(8)
        self.preview_label = QLabel(tr("—"))
        self.preview_label.setWordWrap(True)
        set_role(self.preview_label, "muted")
        info_row.addWidget(self.preview_label, 1)

        self.vector_preview_info = QLabel("")
        set_role(self.vector_preview_info, "muted")
        self.vector_preview_reset_btn = QPushButton(tr("适应窗口"))
        self.vector_preview_reset_btn.clicked.connect(self.vector_preview.reset_view)
        self.vector_preview.zoomChanged.connect(self._update_vector_preview_info)
        self.vector_preview_info.setVisible(False)
        self.vector_preview_reset_btn.setVisible(False)
        info_row.addWidget(self.vector_preview_info)
        info_row.addWidget(self.vector_preview_reset_btn)
        root.addLayout(info_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        localize_dialog_buttons(self)
        unify_inputs(self, button_height=30)

    # -- Markdown 页 -------------------------------------------------------
    def _build_markdown_page(self) -> None:
        tabs = QTabWidget()

        content_page = QWidget()
        clay = QVBoxLayout(content_page)
        md_hint = QLabel(tr("Markdown 内容："))
        md_hint.setToolTip(tr("支持标题、列表、引用、代码块、表格与 $公式$。"))
        clay.addWidget(md_hint)
        self.md_edit = QTextEdit()
        self.md_edit.setMinimumHeight(235)   # 至少 12 行，编辑/预览都够用
        self.md_edit.setPlainText(_MD_SAMPLE)
        self.md_edit.setFont(self._mono())
        self.md_edit.textChanged.connect(self._update_preview)
        clay.addWidget(self.md_edit, 1)
        tabs.addTab(content_page, tr("内容"))

        layout_page = QWidget()
        lay = QVBoxLayout(layout_page)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(12)

        self.md_size = spin(1.0, 30.0, 4.0, " mm", 0.5)
        self.md_size.valueChanged.connect(self._on_md_size_changed)
        self.md_cs = spin(-5.0, 20.0, 0.0, " mm", 0.1)
        self.md_cs.setToolTip(tr("额外字距：均匀加在每个字符的步距上"))
        self.md_cs.valueChanged.connect(self._update_preview)
        self.md_wrap = spin(20.0, 400.0, 120.0, " mm", 5.0)
        self.md_wrap.valueChanged.connect(self._update_preview)
        self.md_table_w = spin(0.0, 1000.0, 0.0, " mm", 5.0)
        self.md_table_w.setToolTip(
            tr("表格整体宽度：0 = 按内容自适应。\n"
            "设了宽度后各列按该总宽缩放、过宽的单元格自动折行——\n"
            "也可在画布上直接拖动表格左右缘手柄调整（与文本框同手感）。"))
        self.md_table_w.valueChanged.connect(self._update_preview)
        self.md_tab_ej = spin(0.0, 3.0, 0.5, " mm", 0.1, 2)
        self.md_tab_ej.setToolTip(
            tr("线端随机偏移 σ：每条表格线的两端沿轴向随机平移，并带垂直分量\n"
            "（线条微倾）——线不再横平竖直、精确交在角上。0 = 规整。"))
        self.md_tab_os = spin(0.0, 3.0, 0.6, " mm", 0.1, 2)
        self.md_tab_os.setToolTip(
            tr("线端出头上限：线端随机越过相交线一点，手绘表格的「过线」笔感。\n"
            "0 = 不出头。"))
        self.md_tab_rj = spin(0.0, 3.0, 0.0, " mm", 0.1, 2)
        self.md_tab_rj.setToolTip(
            tr("行界随机偏移 σ：各行高度不再一致（顶/底界与外框不动，\n"
            "单元格文字随行界走）。0 = 行高一致。"))
        self.md_tab_cj = spin(0.0, 3.0, 0.0, " mm", 0.1, 2)
        self.md_tab_cj.setToolTip(
            tr("列界随机偏移 σ：各列宽度不再一致（外框不动；折行走抖动后的\n"
            "列宽，文字不会越过列线）。0 = 列宽规整。"))
        for w in (self.md_tab_ej, self.md_tab_os, self.md_tab_rj,
                  self.md_tab_cj):
            w.valueChanged.connect(self._update_preview)

        # 卡片 1：排版参数
        param_group = QGroupBox(tr("排版参数"))
        param_cols = QHBoxLayout(param_group)
        param_cols.setSpacing(24)
        form_pl = self._make_param_form()
        form_pr = self._make_param_form()
        form_pl.addRow(tr("正文字号"), self.md_size)
        form_pr.addRow(tr("字距"), self.md_cs)
        form_pl.addRow(tr("换行宽度"), self.md_wrap)
        form_pr.addRow(tr("表格宽度"), self.md_table_w)
        param_cols.addLayout(form_pl, 1)
        param_cols.addLayout(form_pr, 1)
        lay.addWidget(param_group)

        # 卡片 2：表格样式
        tbl_group = QGroupBox(tr("表格样式"))
        tbl_cols = QHBoxLayout(tbl_group)
        tbl_cols.setSpacing(24)
        form_tl = self._make_param_form()
        form_tr = self._make_param_form()
        form_tl.addRow(tr("线端偏移"), self.md_tab_ej)
        form_tr.addRow(tr("线端出头"), self.md_tab_os)
        form_tl.addRow(tr("行界抖动"), self.md_tab_rj)
        form_tr.addRow(tr("列界抖动"), self.md_tab_cj)
        tbl_cols.addLayout(form_tl, 1)
        tbl_cols.addLayout(form_tr, 1)
        lay.addWidget(tbl_group)

        # 统一上下两张卡片左列和右列的标签列宽，保证输入框左边线垂直对齐
        for col_forms in ((form_pl, form_tl), (form_pr, form_tr)):
            lbls = []
            for frm in col_forms:
                for r in range(frm.rowCount()):
                    item = frm.itemAt(r, QFormLayout.LabelRole)
                    if item is not None and isinstance(item.widget(), QLabel):
                        lbls.append(item.widget())
            if lbls:
                max_w = max(w.sizeHint().width() for w in lbls)
                for w in lbls:
                    w.setMinimumWidth(max_w)
                    w.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.md_fonts = _FontChainWidget(self.manager, expandable=True)
        if self._default_font_chain:
            self.md_fonts.set_names(self._default_font_chain)
        self.md_fonts.changed.connect(self._update_preview)
        lay.addWidget(self.md_fonts, 1)
        tabs.addTab(self._scroll_page(layout_page), tr("字体 / 排版"))

        self.md_perturb = PerturbPanel(
            size_hint=self.md_size.value(), columns=2, mode="all")
        self.md_perturb.paramsChanged.connect(self._update_preview)
        tabs.addTab(self.md_perturb, tr("手写扰动"))
        self.stack.addWidget(tabs)

    # -- 公式页 ------------------------------------------------------------
    def _build_equation_page(self) -> None:
        tabs = QTabWidget()

        content_page = QWidget()
        clay = QVBoxLayout(content_page)
        clay.addWidget(QLabel(tr("LaTeX 公式：")))
        self.eq_edit = QTextEdit()
        self.eq_edit.setMinimumHeight(140)
        self.eq_edit.setPlainText(_EQ_SAMPLE)
        self.eq_edit.setFont(self._mono())
        self.eq_edit.textChanged.connect(self._update_preview)
        clay.addWidget(self.eq_edit, 1)
        tips = QLabel(tr("示例：\\frac{a}{b}　\\sqrt{x^2+1}　\\sum_{i=1}^{n}　"
                      "\\int_0^\\infty　\\alpha \\beta \\gamma　x^{2}　a_{i}"))
        tips.setWordWrap(True)
        tips.setStyleSheet("font-size:11px;")
        set_role(tips, "muted")
        clay.addWidget(tips)
        tabs.addTab(content_page, tr("内容"))

        layout_page = QWidget()
        lay = QVBoxLayout(layout_page)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(12)

        param_group = QGroupBox(tr("排版参数"))
        param_cols = QHBoxLayout(param_group)
        param_cols.setSpacing(24)
        form_l = self._make_param_form()
        form_r = self._make_param_form()
        self.eq_size = spin(1.0, 60.0, 6.0, " mm", 0.5)
        self.eq_size.valueChanged.connect(self._update_preview)
        self.eq_text_scale = spin(0.2, 5.0, 1.0, " ×", 0.05)
        self.eq_text_scale.setToolTip(tr("替换文字的字号微调"))
        self.eq_text_scale.valueChanged.connect(self._update_preview)
        form_l.addRow(tr("公式字号"), self.eq_size)
        form_r.addRow(tr("文字字号"), self.eq_text_scale)
        param_cols.addLayout(form_l, 1)
        param_cols.addLayout(form_r, 1)
        lay.addWidget(param_group)

        # 公式字体链：字母/数字等链上画得出的字符改用本软件字体（手写
        # 字迹）重排，位置与字号由 mathtext 保证；链画不出的数学符号
        # （∑ ∫ ≤ 等）与分式线保留 mathtext 轮廓。清空 = 全部用轮廓。
        self.eq_fonts = _FontChainWidget(self.manager, expandable=True)
        if self._default_font_chain:
            self.eq_fonts.set_names(self._default_font_chain)
        self.eq_fonts.changed.connect(self._update_preview)
        lay.addWidget(self.eq_fonts, 1)
        tabs.addTab(self._scroll_page(layout_page), tr("字体 / 排版"))
        self.stack.addWidget(tabs)

    # -- LaTeX 文档页 ------------------------------------------------------
    def _build_latex_page(self) -> None:
        tabs = QTabWidget()

        content_page = QWidget()
        clay = QVBoxLayout(content_page)
        report = toolchain_report()
        if not report["ok"]:
            lab = QLabel(tr("未检测到 TeX，仅支持基础排版。安装 texlive 和 poppler 可启用完整编译。"))
            lab.setWordWrap(True)
            set_role(lab, "danger")
            clay.addWidget(lab)

        clay.addWidget(QLabel(tr("LaTeX 源码：")))
        self.tex_edit = QTextEdit()
        self.tex_edit.setMinimumHeight(240)
        self.tex_edit.setPlainText(_LATEX_SAMPLE)
        self.tex_edit.setFont(self._mono())
        clay.addWidget(self.tex_edit, 1)
        tabs.addTab(content_page, tr("内容"))

        layout_page = QWidget()
        lay = QVBoxLayout(layout_page)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(12)

        param_group = QGroupBox(tr("排版参数"))
        param_cols = QHBoxLayout(param_group)
        param_cols.setSpacing(24)
        form = self._make_param_form()
        self.tex_width = spin(10.0, 500.0, 150.0, " mm", 5.0)
        form.addRow(tr("目标宽度"), self.tex_width)
        param_cols.addLayout(form, 1)
        param_cols.addWidget(QWidget(), 1)  # 右侧占位使宽度与双列页一致，避免拉成长条
        lay.addWidget(param_group)
        # 内置引擎回退路径用字体链渲染文字（TeX 编译路径忽略此项）
        self.tex_fonts = _FontChainWidget(self.manager, expandable=True)
        if self._default_font_chain:
            self.tex_fonts.set_names(self._default_font_chain)
        self.tex_fonts.changed.connect(self._update_preview)
        lay.addWidget(self.tex_fonts, 1)
        tabs.addTab(self._scroll_page(layout_page), tr("字体 / 排版"))
        self.stack.addWidget(tabs)

    # -- TikZ 页 -----------------------------------------------------------
    def _build_tikz_page(self) -> None:
        tabs = QTabWidget()

        content_page = QWidget()
        clay = QVBoxLayout(content_page)
        rep = tikz_report()
        if not rep["ok"]:
            note = tr("TikZ 不可用：") + tr("；").join(
                tr(note) for note in rep["notes"])
            lab = QLabel(note)
            lab.setWordWrap(True)
            set_role(lab, "danger")
            clay.addWidget(lab)

        clay.addWidget(QLabel(tr("TikZ 源码：")))
        self.tikz_edit = QTextEdit()
        self.tikz_edit.setMinimumHeight(240)
        self.tikz_edit.setPlainText(TIKZ_SAMPLE)
        self.tikz_edit.setFont(self._mono())
        clay.addWidget(self.tikz_edit, 1)
        tabs.addTab(content_page, tr("内容"))

        layout_page = QWidget()
        lay = QVBoxLayout(layout_page)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(12)

        param_group = QGroupBox(tr("排版参数"))
        param_cols = QHBoxLayout(param_group)
        param_cols.setSpacing(24)
        form_l = self._make_param_form()
        form_r = self._make_param_form()
        self.tikz_width = self._make_target_width_spin(step=5.0, connect_preview=False)
        self.tikz_text_scale = spin(0.2, 5.0, 1.0, " ×", 0.05)
        self.tikz_text_scale.setToolTip(
            tr("替换文字的字号微调（相对 TeX 排版得到的字号）"))
        form_l.addRow(tr("目标宽度"), self.tikz_width)
        form_r.addRow(tr("文字字号"), self.tikz_text_scale)
        param_cols.addLayout(form_l, 1)
        param_cols.addLayout(form_r, 1)
        lay.addWidget(param_group)

        # 文字字体：TikZ 节点/标注文字改用**本软件的字体**（如自己的手写真迹）
        # 重排——TeX 只负责把图形画准，文字笔画由本软件生成。
        # 图形线条与该设置无关。清空列表 = 保留 TeX 原生文字轮廓。
        self.tikz_fonts = _FontChainWidget(self.manager, expandable=True)
        if self._default_font_chain:
            self.tikz_fonts.set_names(self._default_font_chain)
        self.tikz_fonts.changed.connect(self._update_preview)
        lay.addWidget(self.tikz_fonts, 1)
        tabs.addTab(self._scroll_page(layout_page), tr("字体 / 排版"))
        self.stack.addWidget(tabs)

    def _make_target_width_spin(
        self, *, step: float = 5.0, connect_preview: bool = True,
    ) -> QDoubleSpinBox:
        """构造「目标宽度」微调框：0 显示为「原始尺寸」，调整后按 mm 显示。"""
        box = QDoubleSpinBox()
        box.setRange(0.0, 500.0)
        box.setSingleStep(step)
        box.setValue(0.0)
        box.setSuffix(" mm")
        box.setSpecialValueText(tr("原始尺寸"))
        box.setDecimals(1)
        box.setToolTip(tr("导入后等比缩放到该宽度（mm）；设为 0 时按文件原始尺寸 1:1 导入。"))
        if connect_preview:
            box.valueChanged.connect(self._update_preview)
        return box

    # -- SVG 页 ------------------------------------------------------------
    def _build_svg_page(self) -> None:
        # 拆为「文件 / 参数」与「手写扰动（矢量）」双页签，消灭嵌套滚动区并隐藏字符级参数
        tabs = QTabWidget()
        page = QWidget()
        lay = QVBoxLayout(page)
        if not svg_available():
            lab = QLabel(tr("未安装 svgelements，无法导入 SVG：pip install svgelements"))
            set_role(lab, "danger")
            lay.addWidget(lab)

        row = QHBoxLayout()
        self.svg_path = QLineEdit()
        self.svg_path.setMinimumWidth(80)
        self.svg_path.setPlaceholderText(tr("选择 SVG 文件…"))
        self.svg_path.editingFinished.connect(self._update_preview)
        self.svg_browse_btn = QPushButton(tr("浏览…"))
        self.svg_browse_btn.clicked.connect(self._browse_svg)
        row.addWidget(self.svg_path, 1)
        row.addWidget(self.svg_browse_btn)
        lay.addLayout(row)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        self.svg_width = self._make_target_width_spin()
        grid.addWidget(QLabel(tr("目标宽度")), 0, 0)
        grid.addWidget(self.svg_width, 0, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        lay.addStretch(1)
        tabs.addTab(self._scroll_page(page, allow_horizontal=True), tr("文件 / 参数"))

        self.svg_perturb = PerturbPanel(columns=1, vector_only=True)
        self.svg_perturb.paramsChanged.connect(self._update_preview)
        tabs.addTab(self.svg_perturb, tr("手写扰动"))
        self.stack.addWidget(tabs)

    # -- PDF 页 ------------------------------------------------------------
    def _build_pdf_page(self) -> None:
        tabs = QTabWidget()
        page = QWidget()
        lay = QVBoxLayout(page)
        if not pdf_available():
            lab = QLabel(tr("PDF 导入不可用"))
            set_role(lab, "danger")
            lay.addWidget(lab)

        row = QHBoxLayout()
        self.pdf_path = QLineEdit()
        self.pdf_path.setMinimumWidth(80)
        self.pdf_path.setPlaceholderText(tr("选择 PDF 文件…"))
        self.pdf_path.editingFinished.connect(self._on_pdf_path_changed)
        self.pdf_browse_btn = QPushButton(tr("浏览…"))
        self.pdf_browse_btn.clicked.connect(self._browse_pdf)
        row.addWidget(self.pdf_path, 1)
        row.addWidget(self.pdf_browse_btn)
        lay.addLayout(row)

        # 左右分栏下采用单列双栏位表单（标签 + 控件），彻底避免右侧预览展开时横向挤出或截断
        form = QFormLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(6)
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        self.pdf_page = QSpinBox()
        self.pdf_page.setRange(1, 9999)
        self.pdf_page.setValue(1)
        self.pdf_page.setMaximumWidth(80)
        self.pdf_page.valueChanged.connect(self._update_preview)
        self.pdf_pages_label = QLabel("")
        set_role(self.pdf_pages_label, "muted")

        self.pdf_width = self._make_target_width_spin()

        self.pdf_text_mode = QComboBox()
        self.pdf_text_mode.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.pdf_text_mode.setMinimumContentsLength(6)
        self.pdf_text_mode.addItem(tr("单线字体重排（保持排版）"), "font")
        self.pdf_text_mode.addItem(tr("保留原始字体轮廓"), "outline")
        self.pdf_text_mode.addItem(tr("仅图形（忽略文字）"), "none")
        self.pdf_text_mode.currentIndexChanged.connect(self._on_pdf_text_mode_changed)

        self.pdf_text_scale = spin(0.2, 5.0, 1.0, " ×", 0.05)
        self.pdf_text_scale.setToolTip(tr("重排文字的字号微调（相对 PDF 原排版的字号）"))
        self.pdf_text_scale.valueChanged.connect(self._update_preview)

        page_row = QHBoxLayout()
        page_row.addWidget(self.pdf_page)
        page_row.addWidget(self.pdf_pages_label, 1)
        form.addRow(tr("页码"), page_row)
        form.addRow(tr("目标宽度"), self.pdf_width)
        form.addRow(tr("文字处理"), self.pdf_text_mode)
        form.addRow(tr("文字字号"), self.pdf_text_scale)
        lay.addLayout(form)

        self.pdf_fonts = _FontChainWidget(self.manager)
        if self._default_font_chain:
            self.pdf_fonts.set_names(self._default_font_chain)
        self.pdf_fonts.changed.connect(self._update_preview)
        lay.addWidget(self.pdf_fonts)
        lay.addStretch(1)
        tabs.addTab(self._scroll_page(page, allow_horizontal=True), tr("文件 / 参数"))

        self.pdf_perturb = PerturbPanel(size_hint=6.0, columns=1, mode="strokes")
        self.pdf_perturb.paramsChanged.connect(self._update_preview)
        tabs.addTab(self.pdf_perturb, tr("手写扰动"))
        self.stack.addWidget(tabs)

    # -- CAD DXF 页 --------------------------------------------------------
    def _build_dxf_page(self) -> None:
        tabs = QTabWidget()
        page = QWidget()
        lay = QVBoxLayout(page)
        if not dxf_available():
            lab = QLabel(tr("DXF 导入不可用"))
            set_role(lab, "danger")
            lay.addWidget(lab)

        row = QHBoxLayout()
        self.dxf_path = QLineEdit()
        self.dxf_path.setMinimumWidth(80)
        self.dxf_path.setPlaceholderText(tr("选择 CAD DXF 文件…"))
        self.dxf_path.editingFinished.connect(self._on_dxf_path_changed)
        self.dxf_browse_btn = QPushButton(tr("浏览…"))
        self.dxf_browse_btn.clicked.connect(self._browse_dxf)
        row.addWidget(self.dxf_path, 1)
        row.addWidget(self.dxf_browse_btn)
        lay.addLayout(row)

        form = QFormLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(6)
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        self.dxf_unit = QComboBox()
        self.dxf_unit.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.dxf_unit.setMinimumContentsLength(6)
        self.dxf_unit.addItem(tr("自动检测"), "auto")
        for u in ("mm", "cm", "m", "in", "ft", "pt"):
            self.dxf_unit.addItem(u, u)
        self.dxf_unit.currentIndexChanged.connect(self._update_preview)

        self.dxf_layer = QComboBox()
        self.dxf_layer.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.dxf_layer.setMinimumContentsLength(6)
        self.dxf_layer.addItem(tr("全部开启图层"), "")
        self.dxf_layer.currentIndexChanged.connect(self._update_preview)

        self.dxf_width = self._make_target_width_spin()

        form.addRow(tr("图纸单位"), self.dxf_unit)
        form.addRow(tr("图层筛选"), self.dxf_layer)
        form.addRow(tr("目标宽度"), self.dxf_width)
        lay.addLayout(form)
        lay.addStretch(1)
        tabs.addTab(self._scroll_page(page, allow_horizontal=True), tr("文件 / 参数"))

        self.dxf_perturb = PerturbPanel(columns=1, vector_only=True)
        self.dxf_perturb.paramsChanged.connect(self._update_preview)
        tabs.addTab(self.dxf_perturb, tr("手写扰动"))
        self.stack.addWidget(tabs)

    # --------------------------------------------------------------- 工具
    def _mono(self) -> QFont:
        f = QFont("monospace")
        f.setStyleHint(QFont.Monospace)
        return f

    def _browse_svg(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("选择 SVG"), filedialog.start_dir(), "SVG (*.svg)")
        if path:
            self.svg_path.setText(path)
            filedialog.remember(path)
            self._update_preview()

    def _on_md_size_changed(self) -> None:
        if hasattr(self, "md_perturb"):
            self.md_perturb.set_size_hint(self.md_size.value())
        self._update_preview()

    def _on_pdf_text_mode_changed(self) -> None:
        mode_val = self.pdf_text_mode.currentData()
        is_font = mode_val == "font"
        self.pdf_text_scale.setEnabled(is_font)
        self.pdf_fonts.setEnabled(is_font)
        if hasattr(self, "pdf_perturb"):
            self.pdf_perturb.set_mode("vector" if mode_val == "none" else "strokes")
        self._update_preview()

    def _browse_pdf(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("选择 PDF"), filedialog.start_dir(), "PDF (*.pdf)")
        if path:
            self.pdf_path.setText(path)
            filedialog.remember(path)
            self._on_pdf_path_changed()

    def _on_pdf_path_changed(self) -> None:
        path = self.pdf_path.text().strip()
        if path and Path(path).is_file():
            try:
                from ..content.pdf_import import pdf_page_count
                total = pdf_page_count(path)
                with block_signals(self.pdf_page):
                    self.pdf_page.setRange(1, max(1, total))
                    if self.pdf_page.value() > total:
                        self.pdf_page.setValue(1)
                self.pdf_pages_label.setText(trf("共 {v0} 页", v0=total))
            except Exception:
                self.pdf_pages_label.setText("")
        else:
            self.pdf_pages_label.setText("")
        self._update_preview()

    def _browse_dxf(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("选择 CAD DXF"), filedialog.start_dir(), "CAD DXF (*.dxf)")
        if path:
            self.dxf_path.setText(path)
            filedialog.remember(path)
            self._on_dxf_path_changed()

    def _on_dxf_path_changed(self) -> None:
        path = self.dxf_path.text().strip()
        cur_layer = self.dxf_layer.currentData()
        with block_signals(self.dxf_layer):
            self.dxf_layer.clear()
            self.dxf_layer.addItem(tr("全部开启图层"), "")
            if path and Path(path).is_file():
                try:
                    from ..content.dxf_import import inspect_dxf
                    info = inspect_dxf(path)
                    for lname in info.get("layers", []):
                        self.dxf_layer.addItem(lname, lname)
                except Exception:
                    pass
            if cur_layer:
                idx = self.dxf_layer.findData(cur_layer)
                if idx >= 0:
                    self.dxf_layer.setCurrentIndex(idx)
        self._update_preview()

    def _select_kind(self, kind: str) -> None:
        idx = {
            KIND_MARKDOWN: 0, KIND_EQUATION: 1,
            KIND_LATEX: 2, KIND_TIKZ: 3, KIND_SVG: 4,
            KIND_PDF: 5, KIND_DXF: 6,
        }.get(kind, 0)
        if kind not in (KIND_SVG, KIND_PDF, KIND_DXF):
            self._set_vector_preview_visible(False)
        self.stack.setCurrentIndex(idx)
        self.kind_combo.setCurrentIndex(idx)
        self._update_preview()

    # ------------------------------------------------------------- 预览
    def _update_preview(self) -> None:
        if self._suppress_preview:
            return
        kind = self.kind_combo.currentData()
        try:
            if kind == KIND_MARKDOWN:
                self._preview_markdown()
            elif kind == KIND_EQUATION:
                self._preview_equation()
            elif kind == KIND_LATEX:
                rep = toolchain_report()
                if rep["ok"]:
                    self.preview_label.setText(
                        tr("已就绪，点击确定开始编译。"))
                else:
                    nfonts = len(self.tex_fonts.names())
                    sep = " " if is_english() else ""
                    self.preview_label.setText(
                        tr("未检测到 TeX，将按基础排版插入。")
                        + (sep + trf('文字将用所选 {v0} 款本软件字体重排。', v0=nfonts)
                           if nfonts else ""))
            elif kind == KIND_TIKZ:
                rep = tikz_report()
                if not rep["ok"]:
                    self.preview_label.setText(
                        tr("TikZ 不可用，无法编译：")
                        + tr("；").join(tr(note) for note in rep["notes"]))
                else:
                    nfonts = len(self.tikz_fonts.names())
                    sep = " " if is_english() else ""
                    self.preview_label.setText(
                        tr("TikZ 已就绪，点击确定开始编译。")
                        + sep
                        + (trf('节点文字将用所选 {v0} 款本软件字体重排。', v0=nfonts)
                           if nfonts else
                           tr('未选字体，节点文字保留原始轮廓。')))
            elif kind == KIND_SVG:
                self._preview_svg()
            elif kind == KIND_PDF:
                self._preview_pdf()
            elif kind == KIND_DXF:
                self._preview_dxf()
        except Exception as exc:
            msg = trf('预览失败：{v0}', v0=exc)
            self.preview_label.setText(msg)
            if kind in (KIND_SVG, KIND_PDF, KIND_DXF):
                self._clear_vector_preview(msg)

    def _preview_markdown(self) -> None:
        fonts = self.md_fonts.resolve()
        if not fonts:
            self.preview_label.setText(tr("未选择有效字体"))
            return
        from ..content.markdown import MarkdownStyle
        st = MarkdownStyle(size=self.md_size.value(),
                           char_spacing=self.md_cs.value(),
                           wrap_width=self.md_wrap.value(),
                           table_width=self.md_table_w.value(),
                           table_end_jitter=self.md_tab_ej.value(),
                           table_overshoot=self.md_tab_os.value(),
                           table_row_jitter=self.md_tab_rj.value(),
                           table_col_jitter=self.md_tab_cj.value())
        r = render_markdown(self.md_edit.toPlainText(), fonts, st)
        self.preview_label.setText(
            trf('块类型：{v0}\n笔画 {v1} 条，尺寸 {v2:.1f} × {v3:.1f} mm', v0=', '.join(r.blocks) or '—', v1=len(r.strokes), v2=r.width, v3=r.height))

    def _preview_equation(self) -> None:
        strokes = render_equation(
            self.eq_edit.toPlainText(), self.eq_size.value(),
            font_names=self.eq_fonts.names() or None,
            manager=self.manager,
            text_scale=self.eq_text_scale.value())
        from ..core.geometry import BBox
        b = BBox.from_points(p for s in strokes for p in s.points)
        if b.is_empty:
            self.preview_label.setText("")
        else:
            replaced = sum(1 for s in strokes if s.role == "glyph")
            self.preview_label.setText(
                trf('笔画 {v0} 条（字体替换 {v1} 条），尺寸 {v2:.1f} × {v3:.1f} mm', v0=len(strokes), v1=replaced, v2=b.width, v3=b.height))

    @staticmethod
    def _file_mtime_ns(p: Path) -> int:
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return 0

    @staticmethod
    def _scale_import_result(r: Any, target_width_mm: Optional[float]) -> Any:
        """按目标宽度在内存中线性缩放已解析结果，避免修改宽度时重新解析源文件。"""
        if not target_width_mm or target_width_mm <= 0 or getattr(r, "width", 0.0) <= 1e-9:
            return r
        factor = float(target_width_mm) / float(r.width)
        if abs(factor - 1.0) <= 1e-9:
            return r
        scaled = copy.copy(r)
        scaled.strokes = [
            Stroke([(x * factor, y * factor) for x, y in s.points], s.closed, s.role)
            for s in r.strokes
        ]
        scaled.width = float(r.width) * factor
        scaled.height = float(r.height) * factor
        return scaled

    @staticmethod
    def _apply_preview_effects(
        strokes: list[Stroke],
        perturb_panel: PerturbPanel,
    ) -> list[Stroke]:
        """在预览中叠加「手写扰动」面板效果，未启用时零开销直接返回。"""
        p = perturb_panel.params()
        if p.is_active():
            return perturb_strokes(strokes, p)
        return list(strokes)

    @staticmethod
    def _load_vector_perturb(panel: PerturbPanel, data: dict[str, Any]) -> None:
        """回填矢量扰动参数，并将旧项目中的独立手绘抖动平滑迁移到统一面板。"""
        from ..perturb.params import PerturbParams
        p = PerturbParams.from_data(data.get("perturb"))
        wobble_amp = float(data.get("wobble_amplitude", 0.0) or 0.0)
        if wobble_amp > 0.0 and p.line_wobble <= 1e-9:
            p.enabled = True
            p.line_wobble = wobble_amp
            p.line_wobble_wavelength = float(data.get("wobble_wavelength", 20.0) or 20.0)
        panel.set_params(p)

    def cached_import(self, payload: ContentPayload) -> Optional[Any]:
        """若对话框缓存了与 payload 一致的底层导入结果，直接按目标宽缩放返回。"""
        d = payload.data or {}
        path = str(d.get("path") or "").strip()
        if not path:
            return None
        p = Path(path)
        if not p.is_file():
            return None
        mtime = self._file_mtime_ns(p)
        w = d.get("target_width")
        if payload.kind == KIND_SVG:
            key = (str(p), mtime)
            cached = self._vector_import_cache.get("svg")
            if cached is not None and cached[0] == key:
                return self._scale_import_result(cached[1], w)
        elif payload.kind == KIND_PDF:
            page_idx = max(0, int(d.get("page_index", 0) or 0))
            mode = str(d.get("text_mode") or "font")
            fnames = tuple(d.get("font_names") or ()) if mode == "font" else ()
            tscale = round(float(d.get("text_scale", 1.0) or 1.0), 4) if mode == "font" else 1.0
            key = (str(p), mtime, page_idx, mode, fnames, tscale)
            cached = self._vector_import_cache.get("pdf")
            if cached is not None and cached[0] == key:
                return self._scale_import_result(cached[1], w)
        elif payload.kind == KIND_DXF:
            unit_raw = d.get("unit_override")
            unit_key = None if (not unit_raw or unit_raw == "auto") else unit_raw
            layers = tuple(str(x) for x in (d.get("layers") or ()))
            key = (str(p), mtime, unit_key, layers)
            cached = self._vector_import_cache.get("dxf")
            if cached is not None and cached[0] == key:
                return self._scale_import_result(cached[1], w)
        return None

    def _required_left_width(self) -> int:
        """计算当前左栏各子页签完整展示（零横向裁切）所需的最小宽度。"""
        need = 320
        cur = self.stack.currentWidget()
        if isinstance(cur, QTabWidget):
            for i in range(cur.count()):
                tab = cur.widget(i)
                if isinstance(tab, QScrollArea) and tab.widget() is not None:
                    inner = tab.widget()
                    if inner.layout() is not None:
                        inner.layout().activate()
                    need = max(need, inner.minimumSizeHint().width() + 36)
                elif tab is not None:
                    need = max(need, tab.minimumSizeHint().width() + 24)
        return need

    def _apply_splitter_sizes(self, force: bool = False) -> None:
        """按当前窗口实际宽度分配左右分栏，始终守住左侧参数区不被预览遮挡。"""
        if self.vector_preview_panel.isHidden():
            return
        min_left = self._required_left_width()
        self.stack.setMinimumWidth(min_left)
        total_w = max(self._body_splitter.width(), self.width() - 28)
        if not force:
            sizes = self._body_splitter.sizes()
            if sizes and sizes[0] >= min_left and sizes[1] >= 240:
                return
        # 左栏优先给足自然宽度，剩余宽敞空间全部交给右侧矢量预览
        target_left = max(min_left, min(420, int(round(total_w * 0.40))))
        max_left = max(min_left, total_w - 240)
        left_w = min(target_left, max_left)
        right_w = max(240, total_w - left_w)
        self._body_splitter.setSizes([left_w, right_w])

    def _set_vector_preview_visible(self, visible: bool) -> None:
        """控制右侧矢量预览及底栏缩放控件的显隐，并在展开或切页时保障左栏不被遮挡。"""
        was_visible = not self.vector_preview_panel.isHidden()
        self.vector_preview_panel.setVisible(visible)
        self.vector_preview_info.setVisible(visible)
        self.vector_preview_reset_btn.setVisible(visible)
        kind = self.kind_combo.currentData()
        if not visible:
            self._preview_shown_kind = None
            self.stack.setMinimumWidth(0)
            return
        need_relayout = (not was_visible) or (self._preview_shown_kind != kind)
        self._preview_shown_kind = kind
        min_left = self._required_left_width()
        self.stack.setMinimumWidth(min_left)
        if not need_relayout:
            self._apply_splitter_sizes(force=False)
            return
        if not was_visible and self.width() < 980:
            fit_dialog_to_screen(self, 1080, max(self.height(), 700))
        self._apply_splitter_sizes(force=not was_visible)
        # 带接收者绑定：弹窗提前销毁时 Qt 自动取消延迟校正
        QTimer.singleShot(0, self, self._ensure_splitter_sizes)

    def _ensure_splitter_sizes(self) -> None:
        self._apply_splitter_sizes(force=False)

    def _update_vector_preview_info(self, *_args) -> None:
        if self.vector_preview.stroke_count() <= 0:
            self.vector_preview_info.setText("")
            return
        w, h = self.vector_preview.content_size_mm()
        pct = self.vector_preview.zoom() * 100.0
        self.vector_preview_info.setText(f"{w:.1f} × {h:.1f} mm · {pct:.0f}%")

    def _clear_vector_preview(self, placeholder: str) -> None:
        self._last_preview_source_key = None
        self.vector_preview.clear(placeholder)
        self._update_vector_preview_info()
        self._set_vector_preview_visible(False)

    def _show_vector_preview(self, source_key: tuple, strokes: list[Stroke]) -> None:
        if not strokes:
            self._clear_vector_preview(tr("无可预览的矢量路径"))
            return
        source_changed = source_key != self._last_preview_source_key
        self._last_preview_source_key = source_key
        self.vector_preview.set_strokes(
            strokes,
            placeholder=tr("无可预览的矢量路径"),
            reset_view=source_changed,
        )
        self._update_vector_preview_info()
        self._set_vector_preview_visible(True)

    def _preview_svg(self) -> None:
        path = self.svg_path.text().strip()
        p = Path(path)
        if not path or not p.is_file():
            msg = tr("请选择 SVG 文件")
            self.preview_label.setText(msg)
            self._clear_vector_preview(tr("选择文件后在此预览"))
            return
        from ..content import import_svg
        w = self.svg_width.value() or None
        key = (str(p), self._file_mtime_ns(p))
        cached = self._vector_import_cache.get("svg")
        if cached is not None and cached[0] == key:
            raw_r = cached[1]
        else:
            raw_r = import_svg(path, target_width_mm=None)
            self._vector_import_cache["svg"] = (key, raw_r)
        r = self._scale_import_result(raw_r, w)
        vis_strokes = self._apply_preview_effects(r.strokes, self.svg_perturb)
        self._show_vector_preview((KIND_SVG, str(p)), vis_strokes)
        extra = trf('；{v0} 条警告', v0=len(r.warnings)) if r.warnings else ""
        self.preview_label.setText(
            trf('矢量元素 {v0} 条，尺寸 {v1:.1f} × {v2:.1f} mm', v0=len(r.strokes), v1=r.width, v2=r.height)
            + (trf('（目标宽 {v0:.0f} mm）', v0=w) if w else "") + extra)

    def _preview_pdf(self) -> None:
        path = self.pdf_path.text().strip()
        p = Path(path)
        if not path or not p.is_file():
            msg = tr("请选择 PDF 文件")
            self.preview_label.setText(msg)
            self._clear_vector_preview(tr("选择文件后在此预览"))
            return
        from ..content.pdf_import import import_pdf
        w = self.pdf_width.value() or None
        page_idx = max(0, self.pdf_page.value() - 1)
        mode = self.pdf_text_mode.currentData() or "font"
        fnames = tuple(self.pdf_fonts.names()) if mode == "font" else ()
        tscale = round(self.pdf_text_scale.value(), 4) if mode == "font" else 1.0
        key = (str(p), self._file_mtime_ns(p), page_idx, mode, fnames, tscale)
        cached = self._vector_import_cache.get("pdf")
        if cached is not None and cached[0] == key:
            raw_r = cached[1]
        else:
            raw_r = import_pdf(
                p, page_index=page_idx, target_width_mm=None,
                text_mode=mode, font_names=list(fnames) or None,
                manager=self.manager, text_scale=tscale,
            )
            self._vector_import_cache["pdf"] = (key, raw_r)
        r = self._scale_import_result(raw_r, w)
        vis_strokes = self._apply_preview_effects(r.strokes, self.pdf_perturb)
        self._show_vector_preview((KIND_PDF, str(p), page_idx), vis_strokes)
        parts = [trf('第 {v0}/{v1} 页，笔画 {v2} 条，尺寸 {v3:.1f} × {v4:.1f} mm',
                     v0=r.page_index + 1, v1=r.page_count,
                     v2=len(r.strokes), v3=r.width, v4=r.height)]
        if r.text_count:
            parts.append(trf('（提取文字 {v0} 段）', v0=r.text_count))
        if r.raw_stroke_count > len(r.strokes):
            parts.append(trf('（优化合并自 {v0} 条）', v0=r.raw_stroke_count))
        if w:
            parts.append(trf('（目标宽 {v0:.0f} mm）', v0=w))
        if r.warnings:
            parts.append(trf('；{v0} 条警告', v0=len(r.warnings)))
        self.preview_label.setText("".join(parts))

    def _preview_dxf(self) -> None:
        path = self.dxf_path.text().strip()
        p = Path(path)
        if not path or not p.is_file():
            msg = tr("请选择 CAD DXF 文件")
            self.preview_label.setText(msg)
            self._clear_vector_preview(tr("选择文件后在此预览"))
            return
        from ..content.dxf_import import import_dxf
        w = self.dxf_width.value() or None
        unit = self.dxf_unit.currentData() or None
        unit_key = None if (not unit or unit == "auto") else unit
        layer = self.dxf_layer.currentData()
        layers = [layer] if layer else None
        key = (str(p), self._file_mtime_ns(p), unit_key, tuple(layers) if layers else ())
        cached = self._vector_import_cache.get("dxf")
        if cached is not None and cached[0] == key:
            raw_r = cached[1]
        else:
            raw_r = import_dxf(path, target_width_mm=None, unit_override=unit_key, layers=layers)
            self._vector_import_cache["dxf"] = (key, raw_r)
        r = self._scale_import_result(raw_r, w)
        vis_strokes = self._apply_preview_effects(r.strokes, self.dxf_perturb)
        self._show_vector_preview((KIND_DXF, str(p), unit_key or "auto", layer or ""), vis_strokes)
        extra = trf('；{v0} 条警告', v0=len(r.warnings)) if r.warnings else ""
        self.preview_label.setText(
            trf('矢量元素 {v0} 条，尺寸 {v1:.1f} × {v2:.1f} mm（单位 {v3}，{v4} 个图层）',
                v0=len(r.strokes), v1=r.width, v2=r.height,
                v3=r.unit_name, v4=len(r.layers))
            + (trf('（目标宽 {v0:.0f} mm）', v0=w) if w else "") + extra)

    # ------------------------------------------------------------- 结果
    def load_from_object(self, obj) -> None:
        """用已有对象的源内容填充对话框（用于「编辑」而非新建）。"""
        kind = obj.source.kind
        data = obj.source.data
        # 批量回填各控件期间抑制预览刷新，避免在中间状态重复全量解析大文件
        self._suppress_preview = True
        try:
            self._load_object_fields(kind, data)
        finally:
            self._suppress_preview = False
        self._update_preview()

    def _load_object_fields(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "markdown":
            self._select_kind(KIND_MARKDOWN)
            self.md_edit.setPlainText(data.get("text", ""))
            # 样式存在嵌套的 "style" 里（make_markdown_object 写入）；
            # 兼容历史版本的扁平键
            st = data.get("style") or {}
            if "size" in st:
                self.md_size.setValue(float(st["size"]))
            elif "size" in data:
                self.md_size.setValue(float(data["size"]))
            if "char_spacing" in st:
                self.md_cs.setValue(float(st["char_spacing"]))
            elif "char_spacing" in data:
                self.md_cs.setValue(float(data["char_spacing"]))
            if "wrap_width" in st:
                self.md_wrap.setValue(float(st["wrap_width"]))
            elif "wrap_width" in data:
                self.md_wrap.setValue(float(data["wrap_width"]))
            if "table_width" in st:
                self.md_table_w.setValue(float(st["table_width"]))
            elif "table_width" in data:
                self.md_table_w.setValue(float(data["table_width"]))
            for key, w in (("table_end_jitter", self.md_tab_ej),
                           ("table_overshoot", self.md_tab_os),
                           ("table_row_jitter", self.md_tab_rj),
                           ("table_col_jitter", self.md_tab_cj)):
                if key in st:
                    w.setValue(float(st[key]))
            names = data.get("font_names") or []
            if names:
                self.md_fonts.set_names(names)
            if data.get("perturb"):
                from ..perturb.params import PerturbParams
                self.md_perturb.set_size_hint(self.md_size.value())
                self.md_perturb.set_params(PerturbParams.from_data(data["perturb"]))
        elif kind == "equation":
            self._select_kind(KIND_EQUATION)
            self.eq_edit.setPlainText(data.get("latex", ""))
            if "size" in data:
                self.eq_size.setValue(float(data["size"]))
            self.eq_text_scale.setValue(
                float(data.get("text_scale", 1.0) or 1.0))
            names = data.get("font_names") or []
            if names:
                self.eq_fonts.set_names(names)
        elif kind == "svg":
            self._select_kind(KIND_SVG)
            self.svg_path.setText(data.get("path", ""))
            if data.get("target_width"):
                self.svg_width.setValue(float(data["target_width"]))
            self._load_vector_perturb(self.svg_perturb, data)
        elif kind == "pdf":
            self._select_kind(KIND_PDF)
            self.pdf_path.setText(data.get("path", ""))
            self._on_pdf_path_changed()
            self.pdf_page.setValue(max(1, int(data.get("page_index", 0) or 0) + 1))
            if data.get("target_width"):
                self.pdf_width.setValue(float(data["target_width"]))
            mode_val = data.get("text_mode") or "font"
            m_idx = self.pdf_text_mode.findData(mode_val)
            if m_idx >= 0:
                self.pdf_text_mode.setCurrentIndex(m_idx)
            self.pdf_text_scale.setValue(float(data.get("text_scale", 1.0) or 1.0))
            names = data.get("font_names") or []
            if names:
                self.pdf_fonts.set_names(names)
            self._load_vector_perturb(self.pdf_perturb, data)
        elif kind == "dxf":
            self._select_kind(KIND_DXF)
            self.dxf_path.setText(data.get("path", ""))
            self._on_dxf_path_changed()
            u_idx = self.dxf_unit.findData(data.get("unit_override") or "auto")
            if u_idx >= 0:
                self.dxf_unit.setCurrentIndex(u_idx)
            layers = data.get("layers") or []
            if layers:
                l_idx = self.dxf_layer.findData(layers[0])
                if l_idx >= 0:
                    self.dxf_layer.setCurrentIndex(l_idx)
            if data.get("target_width"):
                self.dxf_width.setValue(float(data["target_width"]))
            self._load_vector_perturb(self.dxf_perturb, data)
        elif kind == "latex":
            self._select_kind(KIND_LATEX)
            self.tex_edit.setPlainText(data.get("source", ""))
            if data.get("target_width"):
                self.tex_width.setValue(float(data["target_width"]))
            names = data.get("font_names") or []
            if names:
                self.tex_fonts.set_names(names)
        elif kind == "tikz":
            self._select_kind(KIND_TIKZ)
            self.tikz_edit.setPlainText(data.get("source", ""))
            if data.get("target_width"):
                self.tikz_width.setValue(float(data["target_width"]))
            self.tikz_text_scale.setValue(
                float(data.get("text_scale", 1.0) or 1.0))
            names = data.get("font_names") or []
            if names:
                self.tikz_fonts.set_names(names)

    def payload(self) -> ContentPayload:
        kind = self.kind_combo.currentData()
        if kind == KIND_MARKDOWN:
            return ContentPayload(kind, {
                "text": self.md_edit.toPlainText(),
                "size": self.md_size.value(),
                "char_spacing": self.md_cs.value(),
                "wrap_width": self.md_wrap.value(),
                "table_width": self.md_table_w.value(),
                "table_end_jitter": self.md_tab_ej.value(),
                "table_overshoot": self.md_tab_os.value(),
                "table_row_jitter": self.md_tab_rj.value(),
                "table_col_jitter": self.md_tab_cj.value(),
                "font_names": self.md_fonts.names(),
                "perturb": self.md_perturb.params().to_data(),
            })
        if kind == KIND_EQUATION:
            return ContentPayload(kind, {
                "latex": self.eq_edit.toPlainText(),
                "size": self.eq_size.value(),
                "font_names": self.eq_fonts.names(),
                "text_scale": self.eq_text_scale.value(),
            })
        if kind == KIND_LATEX:
            return ContentPayload(kind, {
                "source": self.tex_edit.toPlainText(),
                "target_width": self.tex_width.value() or None,
                "font_names": self.tex_fonts.names(),
            })
        if kind == KIND_TIKZ:
            return ContentPayload(kind, {
                "source": self.tikz_edit.toPlainText(),
                "target_width": self.tikz_width.value() or None,
                "font_names": self.tikz_fonts.names(),
                "text_scale": self.tikz_text_scale.value(),
            })
        if kind == KIND_PDF:
            return ContentPayload(kind, {
                "path": self.pdf_path.text().strip(),
                "page_index": max(0, self.pdf_page.value() - 1),
                "target_width": self.pdf_width.value() or None,
                "wobble_amplitude": 0.0,
                "wobble_wavelength": 20.0,
                "text_mode": self.pdf_text_mode.currentData() or "font",
                "font_names": self.pdf_fonts.names(),
                "text_scale": self.pdf_text_scale.value(),
                "perturb": self.pdf_perturb.params().to_data(),
            })
        if kind == KIND_DXF:
            unit_val = self.dxf_unit.currentData()
            layer_val = self.dxf_layer.currentData()
            return ContentPayload(kind, {
                "path": self.dxf_path.text().strip(),
                "unit_override": None if (not unit_val or unit_val == "auto") else unit_val,
                "layers": [layer_val] if layer_val else None,
                "target_width": self.dxf_width.value() or None,
                "wobble_amplitude": 0.0,
                "wobble_wavelength": 20.0,
                "perturb": self.dxf_perturb.params().to_data(),
            })
        return ContentPayload(kind, {
            "path": self.svg_path.text().strip(),
            "target_width": self.svg_width.value() or None,
            "wobble_amplitude": 0.0,
            "wobble_wavelength": 20.0,
            "perturb": self.svg_perturb.params().to_data(),
        })


class _FontChainWidget(QWidget):
    """简化的字体回退链选择控件（下拉 + 顺序列表，可选卡片全高舒展模式）。"""

    changed = Signal()

    def __init__(self, manager: FontManager, parent=None, *, expandable: bool = False) -> None:
        super().__init__(parent)
        self.manager = manager
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.list = QListWidget()
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.ElideRight)

        self.combo = QComboBox()
        self.combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setMinimumContentsLength(5)
        for e in manager.visible_entries():
            self.combo.addItem(f"{e.display_name}  [{e.kind}]", e.name)

        add = QPushButton(tr("添加"))
        add.clicked.connect(self._add)
        rm = QPushButton(tr("移除"))
        rm.clicked.connect(self._remove)

        if expandable:
            group = QGroupBox(tr("字体（按顺序回退）"))
            lay = QVBoxLayout(group)
            lay.setSpacing(8)
            self.list.setMinimumHeight(140)
            lay.addWidget(self.list, 1)

            add_row = QHBoxLayout()
            add_row.setSpacing(6)
            add_row.addWidget(self.combo, 1)
            add_row.addWidget(add)
            lay.addLayout(add_row)

            ops_row = QHBoxLayout()
            ops_row.setSpacing(6)
            up = QPushButton(tr("上移"))
            up.clicked.connect(lambda: self._move(-1))
            down = QPushButton(tr("下移"))
            down.clicked.connect(lambda: self._move(1))
            ops_row.addWidget(up)
            ops_row.addWidget(down)
            ops_row.addWidget(rm)
            lay.addLayout(ops_row)
            outer.addWidget(group, 1)
        else:
            outer.setSpacing(6)
            outer.addWidget(QLabel(tr("字体（按顺序回退）：")))
            self.list.setMinimumHeight(104)
            self.list.setMaximumHeight(160)
            outer.addWidget(self.list)

            row = QHBoxLayout()
            row.setSpacing(6)
            row.addWidget(self.combo, 1)
            row.addWidget(add)
            row.addWidget(rm)
            outer.addLayout(row)

        # 默认链
        for e in manager.entries():
            if e.kind == "stroke-json":
                self._append(e.name)
                break
        for cand in ("futural", "futuram", "scripts"):
            if manager.get_entry(cand):
                self._append(cand)
                break

    def _append(self, name: str) -> None:
        e = self.manager.get_entry(name)
        label = f"{e.display_name}  [{e.kind}]" if e else name
        item = QListWidgetItem(label)
        item.setData(Qt.UserRole, name)
        self.list.addItem(item)

    def _add(self) -> None:
        name = self.combo.currentData()
        if name:
            self._append(name)
            self.changed.emit()

    def _remove(self) -> None:
        r = self.list.currentRow()
        if r >= 0:
            self.list.takeItem(r)
            self.changed.emit()

    def _move(self, delta: int) -> None:
        row = self.list.currentRow()
        new = row + delta
        if row < 0 or new < 0 or new >= self.list.count():
            return
        item = self.list.takeItem(row)
        self.list.insertItem(new, item)
        self.list.setCurrentRow(new)
        self.changed.emit()

    def names(self) -> list[str]:
        return [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())]

    def set_names(self, names: list[str]) -> None:
        self.list.clear()
        for n in names:
            self._append(n)
        self.changed.emit()

    def resolve(self):
        spec = TextSpec(font_names=self.names())
        return resolve_fonts(spec, self.manager)
