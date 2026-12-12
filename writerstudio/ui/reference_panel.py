"""参考层面板：添加图片/SVG 作为对齐底图。

参考层**不会被书写，也不会导出到 G-code**，只用于把纸上的实际内容与
屏幕上的排版对齐（例如把一张扫描好的表格照片垫在下面，再把文字摆正）。

面板功能：添加图片 / 添加 SVG / 适应页面 / 居中 / 显示隐藏 / 锁定 / 透明度 / 删除。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDockWidget,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)


from ..i18n import tr, trf
from ..core.geometry import AffineTransform, BBox
from ..core.reference import (
    KIND_IMAGE,
    KIND_PDF,
    KIND_SVG,
    REFERENCE_KINDS,
    ReferenceItem,
)
from .controller import DocumentController
from .style import set_role, unify_inputs

_ALIGN_LABELS = {"fit": "适应页边距", "center": "页面居中"}


def current_angle(t: AffineTransform) -> float:
    """从仿射矩阵提取旋转角（度）。"""
    import math
    return math.degrees(math.atan2(t.b, t.a))


class ReferencePanel(QDockWidget):
    """参考层管理面板。"""

    addImageRequested = Signal()
    addSvgRequested = Signal()
    addPdfRequested = Signal()

    def __init__(self, controller: DocumentController,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(tr("参考层"), parent)
        self.setObjectName("dock_reference")
        self.controller = controller
        self.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        self._loading = False
        self._cached_ids: list[str] = []

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        self.list = QListWidget()
        self.list.setMinimumHeight(90)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.ElideRight)
        self.list.itemSelectionChanged.connect(self._on_selection)
        self.list.itemChanged.connect(self._on_item_changed)
        root.addWidget(self.list, 1)

        # 透明度与旋转放入同一 QFormLayout，左侧标签对齐
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        row = QHBoxLayout()
        self.opacity = QSlider(Qt.Horizontal)
        self.opacity.setRange(5, 100)
        self.opacity.setValue(45)
        self.opacity.valueChanged.connect(self._on_opacity)
        row.addWidget(self.opacity, 1)
        self.opacity_label = QLabel("45%")
        self.opacity_label.setMinimumWidth(38)
        self.opacity_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.opacity_label)
        form.addRow(tr("透明度"), row)

        arow = QHBoxLayout()
        arow.setSpacing(4)
        self.angle_spin = QDoubleSpinBox()
        self.angle_spin.setRange(-180.0, 180.0)
        self.angle_spin.setDecimals(2)
        self.angle_spin.setSingleStep(0.5)
        self.angle_spin.setSuffix(" °")
        self.angle_spin.setWrapping(False)
        self.angle_spin.editingFinished.connect(self._on_angle)
        self.angle_spin.valueChanged.connect(self._on_angle)
        arow.addWidget(self.angle_spin, 1)
        self._reset_angle_btn = QPushButton(tr("归零"))
        self._reset_angle_btn.clicked.connect(lambda: self.angle_spin.setValue(0.0))
        arow.addWidget(self._reset_angle_btn)
        form.addRow(tr("旋转"), arow)
        root.addLayout(form)

        self.lock_check = QCheckBox(tr("锁定（不可拖动/缩放）"))
        self.lock_check.toggled.connect(self._on_lock)
        root.addWidget(self.lock_check)

        self.snap_resize_check = QCheckBox(tr("缩放时吸附纸张边缘"))
        self.snap_resize_check.setToolTip(
            tr("拖动参考图手柄缩放时，被拖动的边/角靠近纸张边缘或页边距线\n"
            "会自动吸附上去；按住 Shift 等比缩放时不吸附。"))
        self.snap_resize_check.toggled.connect(self._on_snap_resize)
        root.addWidget(self.snap_resize_check)

        # ---- 添加参考层 ----
        add_row = QHBoxLayout()
        add_row.setSpacing(4)
        add_img = QPushButton(tr("图片…"))
        add_img.setToolTip(tr("添加参考图片（PNG/JPG/BMP 等）"))
        add_img.clicked.connect(self.addImageRequested.emit)
        add_svg = QPushButton(tr("SVG…"))
        add_svg.setToolTip(tr("添加参考 SVG 矢量图"))
        add_svg.clicked.connect(self.addSvgRequested.emit)
        add_pdf = QPushButton(tr("PDF…"))
        add_pdf.setToolTip(tr("添加参考 PDF 文档（支持多页选页，不参与 G-code 输出）"))
        add_pdf.clicked.connect(self.addPdfRequested.emit)
        add_row.addWidget(add_img)
        add_row.addWidget(add_svg)
        add_row.addWidget(add_pdf)
        root.addLayout(add_row)

        # ---- 对齐定位（2×2 规范网格，避免 3 按钮挤一行在英文下撑爆左栏）----
        align_grid = QGridLayout()
        align_grid.setContentsMargins(0, 0, 0, 0)
        align_grid.setSpacing(4)
        fit = QPushButton(tr("适应页边距"))
        fit.clicked.connect(lambda: self._fit("fit"))
        center = QPushButton(tr("页面居中"))
        center.clicked.connect(lambda: self._fit("center"))
        snap_tl = QPushButton(tr("贴左上角"))
        snap_tl.clicked.connect(lambda: self._snap("top-left"))
        snap_c = QPushButton(tr("贴页中心"))
        snap_c.clicked.connect(lambda: self._snap("center"))
        align_grid.addWidget(fit, 0, 0)
        align_grid.addWidget(center, 0, 1)
        align_grid.addWidget(snap_tl, 1, 0)
        align_grid.addWidget(snap_c, 1, 1)
        align_grid.setColumnStretch(0, 1)
        align_grid.setColumnStretch(1, 1)
        root.addLayout(align_grid)

        # ---- 原尺寸与删除 ----
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(4)
        original = QPushButton(tr("原尺寸贴页"))
        original.setToolTip(tr("恢复到文件原始物理尺寸，并把左上角对齐页面原点，"
                            "用于按实际尺寸绘制的对齐模板"))
        original.clicked.connect(self._place_natural)
        rm = QPushButton(tr("删除"))
        set_role(rm, "danger")
        rm.clicked.connect(self._delete)
        bottom_row.addWidget(original, 2)
        bottom_row.addWidget(rm, 1)
        root.addLayout(bottom_row)

        # 需先选中参考图才能点击的操作按钮（联动禁用，避免误点无效）
        self._selection_buttons = (
            self._reset_angle_btn, fit, center, snap_tl, snap_c, original, rm,
        )

        scroll.setWidget(body)
        self.setWidget(scroll)
        unify_inputs(self, min_width=72, button_height=30)

        # 同行并排按钮改用 Ignored 水平策略 + 文案最小宽，防止英文文案撑宽左 Dock
        fm = self.fontMetrics()
        for b in (add_img, add_svg, add_pdf, fit, center, snap_tl, snap_c, original, rm):
            b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            b.setMinimumWidth(fm.horizontalAdvance(b.text()) + 12)
        # 归零按钮跟 Expanding 旋钮同行，必须用 Fixed 而非 Ignored 防止越界
        reset_w = max(44, fm.horizontalAdvance(self._reset_angle_btn.text()) + 16)
        self._reset_angle_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._reset_angle_btn.setFixedWidth(reset_w)

        self.refresh()

    # --------------------------------------------------------------- 列表
    def refresh(self) -> None:
        """重建列表（用于参考层增删等结构性变化）。"""
        before = self._selected_ids()
        self._rebuild()
        self._restore_selection(before)

    def refresh_if_changed(self) -> None:
        """仅当参考层集合发生变化时重建，否则只做轻量回显。

        画布拖动、透明度调整等都会触发 ``documentChanged``，若每次都重建列表，
        用户的选择会被清空（随后「删除/适应」等按钮对空选择无效）。
        """
        ids = [r.id for r in self.controller.doc.references]
        if self._cached_ids == ids:
            self._sync_rows()
            return
        before = self._selected_ids()
        self._rebuild()
        self._restore_selection(before)

    def _selected_ids(self) -> list[str]:        return [it.data(Qt.UserRole) for it in self.list.selectedItems()]

    def _restore_selection(self, ids) -> None:
        want = set(ids)
        self._loading = True
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.data(Qt.UserRole) in want:
                it.setSelected(True)
        self._loading = False
        self._on_selection()

    def _ref_label(self, ref: ReferenceItem) -> str:
        size = f"{ref.width_mm:.0f}×{ref.height_mm:.0f}mm"
        extra = f" P{ref.page_index + 1}" if ref.kind == KIND_PDF and ref.page_index > 0 else ""
        return (f"{ref.name}  "
                f"[{tr(REFERENCE_KINDS.get(ref.kind, ref.kind))}{extra}]  {size}")

    def _rebuild(self) -> None:
        self._loading = True
        self.list.clear()
        for ref in self.controller.doc.references:
            label = self._ref_label(ref)
            item = QListWidgetItem(label)
            item.setToolTip(label)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if ref.visible else Qt.Unchecked)
            item.setData(Qt.UserRole, ref.id)
            self.list.addItem(item)
        self._cached_ids = [r.id for r in self.controller.doc.references]
        self._loading = False

    def _sync_rows(self) -> None:
        """集合未变时，只更新勾选状态等显示内容。"""
        self._loading = True
        for i in range(self.list.count()):
            it = self.list.item(i)
            ref = self.controller.doc.find_reference(it.data(Qt.UserRole))
            if ref is None:
                continue
            want = Qt.Checked if ref.visible else Qt.Unchecked
            if it.checkState() != want:
                it.setCheckState(want)
            label = self._ref_label(ref)
            it.setText(label)
            it.setToolTip(label)
        self._loading = False

    def selected_refs(self) -> list[ReferenceItem]:
        out = []
        for it in self.list.selectedItems():
            ref = self.controller.doc.find_reference(it.data(Qt.UserRole))
            if ref is not None:
                out.append(ref)
        return out

    def _on_selection(self) -> None:
        refs = self.selected_refs()
        has = bool(refs)
        self.opacity.setEnabled(has)
        self.lock_check.setEnabled(has)
        self.angle_spin.setEnabled(has)
        self.snap_resize_check.setEnabled(has)
        for btn in getattr(self, "_selection_buttons", ()):
            btn.setEnabled(has)
        if not refs:
            return
        ref = refs[0]
        self._loading = True
        self.opacity.setValue(int(round(ref.opacity * 100)))
        self.opacity_label.setText(f"{int(round(ref.opacity * 100))}%")
        self.lock_check.setChecked(ref.locked)
        self.snap_resize_check.setChecked(ref.snap_to_page)
        self.angle_spin.setValue(current_angle(ref.transform))
        self._loading = False

    def _on_angle(self) -> None:
        """把参考图旋转到指定角度（绝对值，非增量），走撤销栈。"""
        if self._loading:
            return
        want = self.angle_spin.value()
        for ref in self.selected_refs():
            cur = current_angle(ref.transform)
            d = want - cur
            if abs(d) < 1e-9:
                continue
            # 绕图自身中心旋转
            local_c = ref.center_local()
            new_t = ref.transform @ AffineTransform.rotate_about(d, local_c)
            self.controller.edit_reference(ref, tr("旋转参考图"),
                                           {"transform": new_t})

    def _snap(self, kind: str) -> None:
        """把参考图贴到页面角/中心（保持尺寸，仅平移）。"""
        refs = self.selected_refs()
        if not refs:
            return
        page = self.controller.doc.page
        target = page.bbox() if kind == "center" else page.margin_bbox()
        for ref in refs:
            b = ref.world_bbox()
            if b.is_empty:
                continue
            if kind == "center":
                dx = target.center[0] - b.center[0]
                dy = target.center[1] - b.center[1]
                label = "居中参考图"
            else:  # top-left（Y 向上 → 左上角是 x0, y1）
                dx = target.x0 - b.x0
                dy = target.y1 - b.y1
                label = "贴左上角"
            self.controller.edit_reference(
                ref, label,
                {"transform": AffineTransform.translate(dx, dy) @ ref.transform})

    def _on_item_changed(self, item: QListWidgetItem) -> None:
        if self._loading:
            return
        ref = self.controller.doc.find_reference(item.data(Qt.UserRole))
        if ref is None:
            return
        want = item.checkState() == Qt.Checked
        if want != ref.visible:
            self.controller.edit_reference(
                ref, tr('显示参考图') if want else tr('隐藏参考图'), {"visible": want})

    def _on_opacity(self, value: int) -> None:
        if self._loading:
            return
        self.opacity_label.setText(f"{value}%")
        for ref in self.selected_refs():
            # 透明度属于显示微调，直接写入模型（不占撤销栈）
            ref.opacity = value / 100.0
        self.controller.notify()

    def _on_lock(self, checked: bool) -> None:
        if self._loading:
            return
        for ref in self.selected_refs():
            self.controller.edit_reference(
                ref, tr('锁定参考图') if checked else tr('解锁参考图'),
                {"locked": bool(checked)})

    def _on_snap_resize(self, checked: bool) -> None:
        if self._loading:
            return
        for ref in self.selected_refs():
            self.controller.edit_reference(
                ref, tr('缩放吸附纸张边缘') if checked else tr('关闭缩放吸附'),
                {"snap_to_page": bool(checked)})

    # --------------------------------------------------------------- 操作
    def _fit(self, align: str) -> None:
        refs = self.selected_refs()
        if not refs:
            return
        page = self.controller.doc.page
        box = page.margin_bbox() if align == "fit" else page.bbox()
        for ref in refs:
            changes = _fit_values(ref, box)
            self.controller.edit_reference(ref, tr(_ALIGN_LABELS[align]), changes)

    def _delete(self) -> None:
        refs = self.selected_refs()
        if refs:
            self.controller.remove_references(refs)

    def _place_natural(self) -> None:
        """恢复文件原始物理尺寸并对齐到页面左下角原点（模板 1:1 对页）。"""
        refs = self.selected_refs()
        if not refs:
            return
        for ref in refs:
            w, h = ref.natural_size()
            self.controller.edit_reference(
                ref, tr("原尺寸贴页"),
                {"width_mm": w, "height_mm": h,
                 "transform": AffineTransform.identity()})
        self.controller.notify()

    def select_ref(self, ref: ReferenceItem) -> None:
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.data(Qt.UserRole) == ref.id:
                self.list.blockSignals(True)
                self.list.setCurrentItem(it)
                self.list.blockSignals(False)
                # blockSignals 挡掉了 itemSelectionChanged：手动同步一次
                # 控件值，否则滑条/数值框仍是上一个参考图的值，
                # 下一次拖动会把旧值写进新选中的参考图
                self._on_selection()
                break


def _fit_values(ref: ReferenceItem, box: BBox, margin: float = 2.0) -> dict:
    """计算把参考图等比放入 box 所需的新尺寸与变换（不修改 ref）。"""
    tmp = ref.clone(with_id=True)
    from ..core.reference import fit_reference_to_box
    fit_reference_to_box(tmp, box, align="center", margin=margin)
    return {"width_mm": tmp.width_mm, "height_mm": tmp.height_mm,
            "transform": tmp.transform}


def guess_reference_name(path: str) -> str:
    return trf('参考图：{v0}', v0=Path(path).name)


def make_reference_from_file(path: str, *, kind: Optional[str] = None,
                             page_index: int = 0) -> ReferenceItem:
    """根据文件创建参考图（读取原始物理尺寸；失败时给出默认尺寸）。

    原始尺寸同时记录到 ``natural_*``，供「原尺寸贴页」把按实际尺寸绘制的
    模板 1:1 对到页面上。
    """
    p = Path(path)
    sfx = p.suffix.lower()
    if kind is None:
        if sfx in (".svg", ".svgz"):
            kind = KIND_SVG
        elif sfx == ".pdf":
            kind = KIND_PDF
        else:
            kind = KIND_IMAGE
    page_idx = max(0, int(page_index or 0))
    name = guess_reference_name(path)
    if kind == KIND_PDF and page_idx > 0:
        name = f"{name} (P{page_idx + 1})"

    if kind == KIND_SVG:
        w, h = _svg_size(p)
    elif kind == KIND_PDF:
        w, h = _pdf_size(p, page_idx)
    else:
        w, h = _image_size(p)
    return ReferenceItem(name=name, kind=kind, path=str(p.resolve()),
                         width_mm=w, height_mm=h,
                         natural_width_mm=w, natural_height_mm=h,
                         page_index=page_idx if kind == KIND_PDF else 0)


def _pdf_size(path: Path, page_index: int = 0) -> tuple[float, float]:
    """读取 PDF 指定页的真实物理尺寸(mm)，失败退回 100×100mm。"""
    try:
        from ..content.pdf_import import pdf_page_size_mm
        w, h = pdf_page_size_mm(path, page_index)
        if w > 0 and h > 0:
            return (float(w), float(h))
    except Exception:
        pass
    return (100.0, 100.0)


_UNIT_MM = {
    "mm": 1.0, "cm": 10.0, "in": 25.4, "pt": 25.4 / 72.0, "pc": 25.4 / 6.0,
    "px": 25.4 / 96.0, "": 25.4 / 96.0,
}


def _length_to_mm(text: Optional[str]) -> Optional[float]:
    """把 SVG 的长度字符串（如 ``210mm``/``8.27in``/``800``）换算为 mm。"""
    if not text:
        return None
    t = str(text).strip().lower()
    if t.endswith("%"):
        return None
    m = re.match(r"^([0-9.+\-eE]+)\s*([a-z]*)$", t)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    unit = m.group(2)
    factor = _UNIT_MM.get(unit)
    if factor is None:
        return None
    return val * factor


def _svg_size(path: Path) -> tuple[float, float]:
    """读取 SVG 的物理尺寸(mm)。

    注意：Qt 的 ``QSvgRenderer`` 对 mm/cm/in 等物理单位按 **90dpi** 换算成像素，
    与 CSS 的 96dpi 不同，直接按 96dpi 反算会小约 6%。因此这里优先解析 SVG 根
    节点的 ``width``/``height``（含单位）得到真实毫米尺寸；缺失时再退回 viewBox
    与 Qt（按 96dpi 视作像素）。
    """
    try:
        import xml.etree.ElementTree as ET
        root = ET.parse(str(path)).getroot()
        w = _length_to_mm(root.get("width"))
        h = _length_to_mm(root.get("height"))
        if w and h and w > 0 and h > 0:
            return (w, h)
        # 有 viewBox 但无物理单位 → 按 96dpi 视作像素
        vb = root.get("viewBox")
        if vb:
            parts = re.split(r"[\s,]+", vb.strip())
            if len(parts) == 4:
                vw, vh = float(parts[2]), float(parts[3])
                if vw > 0 and vh > 0:
                    return (vw * 25.4 / 96.0, vh * 25.4 / 96.0)
    except Exception:
        pass
    try:
        from PySide6.QtSvg import QSvgRenderer
        r = QSvgRenderer(str(path))
        size = r.defaultSize()
        if size.isValid() and size.width() > 0 and size.height() > 0:
            return (size.width() * 25.4 / 96.0, size.height() * 25.4 / 96.0)
    except Exception:
        pass
    return (100.0, 100.0)


def _image_size(path: Path) -> tuple[float, float]:
    """返回图片的物理尺寸(mm)。

    优先用图片内嵌 DPI（扫描件常带 300dpi，可还原真实纸张大小）；
    注意 ``QImageReader`` **没有** dotsPerMeter 接口，需读入 ``QImage`` 后查询。
    """
    try:
        from PySide6.QtGui import QImageReader
        r = QImageReader(str(path))
        size = r.size()
        if not size.isValid() or size.width() <= 0 or size.height() <= 0:
            return (100.0, 100.0)
        dpi = 96.0
        try:
            # 缩到极小尺寸再读，既能拿到内嵌 DPI 又不会为超大扫描件吃内存
            probe = QImageReader(str(path))
            probe.setScaledSize(QSize(8, 8))
            img = probe.read()
            dpm = img.dotsPerMeterX() if not img.isNull() else 0
            if dpm and dpm > 1000:
                dpi = dpm * 0.0254
        except Exception:
            pass
        if dpi < 40 or dpi > 2400:
            dpi = 96.0
        return (size.width() * 25.4 / dpi, size.height() * 25.4 / dpi)
    except Exception:
        return (100.0, 100.0)


__all__ = [
    "ReferencePanel",
    "make_reference_from_file",
    "guess_reference_name",
    "KIND_IMAGE",
    "KIND_SVG",
    "KIND_PDF",
]
