"""导出选项对话框：PNG 分辨率与透明背景。

PNG 的 DPI 决定位图像素尺寸（页面物理尺寸固定不变），对话框实时显示
换算结果，避免用户在不清楚「300 DPI 到底多大」的情况下导出一张
几百 MB 的图。SVG 是矢量图，不需要 DPI，只保留透明背景选项。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..core.document import DUPLEX_EVEN, DUPLEX_NONE, DUPLEX_ODD, Document
from ..i18n import tr, trf
from .style import set_role, unify_inputs

#: 常用分辨率预设：屏显 / 草稿 / 印刷 / 精细
PRESET_DPIS = (72, 150, 300, 600)
#: 超过该像素总量给出内存提示（约 5000 万像素 ≈ 200 MB RGB32）
_LARGE_PIXELS = 50_000_000

_MM_PER_INCH = 25.4


def pixel_size(page, dpi: float) -> tuple[int, int]:
    """页面在该 DPI 下的像素尺寸——与实际导出的换算保持一致。"""
    return (max(1, round(page.width / _MM_PER_INCH * dpi)),
            max(1, round(page.height / _MM_PER_INCH * dpi)))


class ExportOptionsDialog(QDialog):
    """导出选项：PNG 选分辨率，PNG/SVG/PDF 可选透明背景，DXF 显示尺寸确认。"""

    def __init__(self, page, dpi: int = 300, fmt: str = "png",
                 transparent: bool = False, parent=None) -> None:
        super().__init__(parent)
        self._page = page
        self._fmt = fmt
        is_png = fmt == "png"
        titles = {
            "png": tr("导出为 PNG"),
            "svg": tr("导出为 SVG"),
            "pdf": tr("导出为 PDF"),
            "dxf": tr("导出为 DXF"),
        }
        self.setWindowTitle(titles.get(fmt, tr("导出为 SVG")))
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)

        self.dpi_spin: Optional[QSpinBox] = None
        self._dpi_buttons: dict[int, QPushButton] = {}
        if is_png:
            row = QHBoxLayout()
            row.addWidget(QLabel(tr("分辨率"), self))
            spin = QSpinBox(self)
            spin.setRange(36, 1200)
            spin.setSingleStep(10)
            spin.setSuffix(" DPI")
            spin.setValue(int(dpi))
            row.addWidget(spin, 1)
            for v in PRESET_DPIS:
                btn = QPushButton(str(v), self)
                btn.setCheckable(True)
                btn.setProperty("wsSegment", True)
                btn.setToolTip(trf('设为 {v0} DPI', v0=v))
                btn.clicked.connect(lambda _=False, v=v: spin.setValue(v))
                row.addWidget(btn)
                self._dpi_buttons[v] = btn
            root.addLayout(row)
            self.dpi_spin = spin

        self._size_label = QLabel(self)
        self._size_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._size_label.setWordWrap(True)
        root.addWidget(self._size_label)

        self.transparent_check = QCheckBox(tr("透明背景"), self)
        self.transparent_check.setChecked(bool(transparent) if fmt != "dxf" else False)
        if fmt == "dxf":
            self.transparent_check.setVisible(False)
        root.addWidget(self.transparent_check)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr("导出…"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("取消"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        if self.dpi_spin is not None:
            self.dpi_spin.valueChanged.connect(self._refresh)
        unify_inputs(self, button_height=30)
        self._refresh()

    # ------------------------------------------------------------ 逻辑
    def dpi(self) -> int:
        return int(self.dpi_spin.value()) if self.dpi_spin is not None else 0

    def transparent(self) -> bool:
        return self.transparent_check.isChecked()

    def options(self) -> tuple[int, bool]:
        """(DPI, 透明背景)；SVG 的 DPI 为 0（不使用）。"""
        return self.dpi(), self.transparent()

    def _refresh(self) -> None:
        if self._fmt != "png":
            set_role(self._size_label, "muted")
            if self._fmt == "pdf":
                self._size_label.setText(
                    trf('输出尺寸：{v0:g} × {v1:g} mm（PDF 矢量文档，1:1 物理尺寸）', v0=self._page.width, v1=self._page.height))
            elif self._fmt == "dxf":
                self._size_label.setText(
                    trf('输出尺寸：{v0:g} × {v1:g} mm（CAD DXF，1 单位 = 1 mm）', v0=self._page.width, v1=self._page.height))
            else:
                self._size_label.setText(
                    trf('输出尺寸：{v0:g} × {v1:g} mm（矢量图，1 单位 = 1 mm）', v0=self._page.width, v1=self._page.height))
            return
        cur = self.dpi()
        for v, btn in self._dpi_buttons.items():
            btn.setChecked(v == cur)
        w, h = pixel_size(self._page, cur)
        text = (trf('输出尺寸：{v0} × {v1} 像素（页面 {v2:g} × {v3:g} mm）', v0=w, v1=h, v2=self._page.width, v3=self._page.height))
        if w * h > _LARGE_PIXELS:
            set_role(self._size_label, "danger")
            text += "\n" + tr("尺寸很大，导出会占用较多内存与时间")
        else:
            set_role(self._size_label, "muted")
        self._size_label.setText(text)

    @classmethod
    def ask(cls, page, default_dpi: int = 300, fmt: str = "png",
            transparent: bool = False,
            parent=None) -> Optional[tuple[int, bool]]:
        """弹窗询问导出选项：确认返回 (DPI, 透明背景)，取消返回 None。"""
        dlg = cls(page, default_dpi, fmt=fmt, transparent=transparent,
                  parent=parent)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            return dlg.options()
        return None


def parse_page_range(expr: str, total: int) -> list[int]:
    """解析 1 起始页码范围表达式（如 ``"1-3, 5"``），返回升序去重的 0 起始页码列表。"""
    n = max(1, int(total))
    cleaned = (
        (expr or "")
        .replace("，", ",")
        .replace("、", ",")
        .replace("；", ",")
        .replace(";", ",")
        .replace("~", "-")
        .replace("—", "-")
        .replace("–", "-")
        .strip()
    )
    if not cleaned:
        raise ValueError(tr("请输入页码范围"))

    indices: set[int] = set()
    parts = [p.strip() for p in cleaned.split(",")]
    if not any(parts):
        raise ValueError(tr("请输入页码范围"))
    for part in parts:
        if not part:
            raise ValueError(tr("页码格式有误"))
        if "-" in part:
            bounds = part.split("-")
            if len(bounds) != 2 or not bounds[0].strip().isdigit() or not bounds[1].strip().isdigit():
                raise ValueError(trf("无效区间：{v0}", v0=part))
            lo, hi = int(bounds[0].strip()), int(bounds[1].strip())
            if lo < 1 or hi > n or lo > hi:
                raise ValueError(trf("页码需在 1 ~ {v0} 之间且起始不大于结束：{v1}", v0=n, v1=part))
            indices.update(range(lo - 1, hi))
        else:
            if not part.isdigit():
                raise ValueError(trf("无效页码：{v0}", v0=part))
            num = int(part)
            if num < 1 or num > n:
                raise ValueError(trf("页码超出范围 1 ~ {v0}：{v1}", v0=n, v1=part))
            indices.add(num - 1)
    if not indices:
        raise ValueError(tr("请输入页码范围"))
    return sorted(indices)


@dataclass
class ExportRequest:
    """统一导出弹窗返回的完整导出参数。"""

    fmt: str
    page_indices: list[int]
    dpi: int = 300
    stroke_width_mm: float = 0.35
    transparent: bool = False
    optimize_gcode: bool = True
    duplex_mode: str = "follow"
    merge_pdf: bool = True


class ExportDialog(QDialog):
    """统一导出窗口：选择导出格式、多页页码范围及对应格式参数。"""

    def __init__(
        self,
        doc: Document,
        *,
        initial_fmt: str = "gcode",
        dpi: int = 300,
        stroke_width_mm: float = 0.35,
        transparent: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._doc = doc
        self.setWindowTitle(tr("导出"))
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.setSizeConstraint(QLayout.SetFixedSize)

        def _make_form(box: QGroupBox) -> QFormLayout:
            f = QFormLayout(box)
            f.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
            f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
            f.setHorizontalSpacing(10)
            f.setVerticalSpacing(8)
            return f

        # ---- 分组 1：导出设置 ----
        base_box = QGroupBox(tr("导出设置"))
        base_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self._base_box = base_box
        self._base_form = _make_form(base_box)

        self.format_combo = QComboBox(self)
        for label, key in (
            ("G-code (*.gcode)", "gcode"),
            ("PNG (*.png)", "png"),
            ("SVG (*.svg)", "svg"),
            ("PDF (*.pdf)", "pdf"),
            ("CAD DXF (*.dxf)", "dxf"),
        ):
            self.format_combo.addItem(label, key)
        fidx = self.format_combo.findData(initial_fmt)
        self.format_combo.setCurrentIndex(max(0, fidx))
        self._base_form.addRow(tr("格式"), self.format_combo)

        self.page_range_combo = QComboBox(self)
        self.page_range_combo.addItem(tr("当前页"), "current")
        self.page_range_combo.addItem(tr("全部页面"), "all")
        self.page_range_combo.addItem(tr("自定义"), "custom")
        if doc.page_count > 1:
            self.page_range_combo.setCurrentIndex(1)
        self._range_row_widget = self.page_range_combo
        self._base_form.addRow(tr("页面范围"), self._range_row_widget)

        self._custom_range_widget = QWidget(self)
        c_lay = QVBoxLayout(self._custom_range_widget)
        c_lay.setContentsMargins(0, 0, 0, 0)
        c_lay.setSpacing(4)
        self.page_range_edit = QLineEdit(self._custom_range_widget)
        self.page_range_edit.setPlaceholderText(tr("例如：1-3, 5"))
        self.page_range_edit.setText(f"1-{doc.page_count}" if doc.page_count > 1 else "1")
        self._range_err_label = QLabel(self._custom_range_widget)
        set_role(self._range_err_label, "danger")
        self._range_err_label.setVisible(False)
        c_lay.addWidget(self.page_range_edit)
        c_lay.addWidget(self._range_err_label)
        self._base_form.addRow(tr("页码"), self._custom_range_widget)

        root.addWidget(base_box)

        # ---- 分组 2：格式参数 ----
        self._param_box = QGroupBox(tr("格式参数"))
        self._param_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self._param_form = _make_form(self._param_box)

        # PNG 分辨率
        self._dpi_widget = QWidget(self._param_box)
        dpi_lay = QHBoxLayout(self._dpi_widget)
        dpi_lay.setContentsMargins(0, 0, 0, 0)
        dpi_lay.setSpacing(4)
        self.dpi_spin = QSpinBox(self._dpi_widget)
        self.dpi_spin.setRange(36, 1200)
        self.dpi_spin.setSingleStep(10)
        self.dpi_spin.setSuffix(" DPI")
        self.dpi_spin.setValue(int(dpi))
        dpi_lay.addWidget(self.dpi_spin, 1)
        self._dpi_buttons: dict[int, QPushButton] = {}
        for v in PRESET_DPIS:
            btn = QPushButton(str(v), self._dpi_widget)
            btn.setCheckable(True)
            btn.setProperty("wsSegment", True)
            btn.setToolTip(trf("设为 {v0} DPI", v0=v))
            btn.clicked.connect(lambda _=False, val=v: self.dpi_spin.setValue(val))
            dpi_lay.addWidget(btn)
            self._dpi_buttons[v] = btn
        self._param_form.addRow(tr("分辨率"), self._dpi_widget)

        # 线宽（PNG / SVG / PDF）
        self.stroke_width_spin = QDoubleSpinBox(self._param_box)
        self.stroke_width_spin.setRange(0.10, 5.00)
        self.stroke_width_spin.setSingleStep(0.05)
        self.stroke_width_spin.setDecimals(2)
        self.stroke_width_spin.setSuffix(" mm")
        self.stroke_width_spin.setValue(max(0.10, min(5.00, float(stroke_width_mm))))
        self._param_form.addRow(tr("线宽"), self.stroke_width_spin)

        # 透明背景（PNG / SVG / PDF）
        self.transparent_check = QCheckBox(tr("透明背景"), self._param_box)
        self.transparent_check.setChecked(bool(transparent))
        self._param_form.addRow("", self.transparent_check)

        # 合并为多页 PDF（PDF 且多页选中）
        self.merge_pdf_check = QCheckBox(tr("合并为单个多页 PDF"), self._param_box)
        self.merge_pdf_check.setChecked(True)
        self._param_form.addRow("", self.merge_pdf_check)

        # G-code 笔序优化
        self.optimize_check = QCheckBox(tr("优化书写笔序（缩短空程）"), self._param_box)
        self.optimize_check.setChecked(True)
        self._param_form.addRow("", self.optimize_check)

        # G-code 多页书写覆盖
        self.duplex_combo = QComboBox(self._param_box)
        self.duplex_combo.addItem(tr("跟随页面设置"), "follow")
        self.duplex_combo.addItem(tr("单面"), DUPLEX_NONE)
        self.duplex_combo.addItem(tr("双面（偶数页 180°）"), DUPLEX_EVEN)
        self.duplex_combo.addItem(tr("双面（奇数页 180°）"), DUPLEX_ODD)
        self._param_form.addRow(tr("多页书写"), self.duplex_combo)

        # 对齐上下两组表单标签列宽度
        labels: list[QLabel] = []
        for frm in (self._base_form, self._param_form):
            for r in range(frm.rowCount()):
                item = frm.itemAt(r, QFormLayout.LabelRole)
                if item is not None and isinstance(item.widget(), QLabel) and item.widget().text():
                    labels.append(item.widget())
        if labels:
            max_w = max(w.sizeHint().width() for w in labels)
            for w in labels:
                w.setMinimumWidth(max_w)
                w.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        root.addWidget(self._param_box)

        # ---- 底部实时摘要 + 按钮 ----
        self._summary_label = QLabel(self)
        self._summary_label.setWordWrap(True)
        set_role(self._summary_label, "muted")
        root.addWidget(self._summary_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        self._ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok_btn.setText(tr("导出…"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("取消"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self.format_combo.currentIndexChanged.connect(lambda _i: self._refresh())
        self.page_range_combo.currentIndexChanged.connect(lambda _i: self._refresh())
        self.page_range_edit.textChanged.connect(lambda _t: self._refresh())
        self.dpi_spin.valueChanged.connect(lambda _v: self._refresh())
        self.merge_pdf_check.toggled.connect(lambda _c: self._refresh())

        unify_inputs(self, button_height=30)
        self._refresh()

    # ------------------------------------------------------------ 内部逻辑
    def _current_fmt(self) -> str:
        return str(self.format_combo.currentData() or "gcode")

    def selected_page_indices(self) -> list[int]:
        """返回当前选择的 0 起始页码列表；自定义无效时抛 ValueError。"""
        total = self._doc.page_count
        if total <= 1:
            return [0]
        mode = str(self.page_range_combo.currentData() or "current")
        if mode == "current":
            return [self._doc.current_page_index]
        if mode == "all":
            return list(range(total))
        return parse_page_range(self.page_range_edit.text(), total)

    def _refresh(self) -> None:
        fmt = self._current_fmt()
        total = self._doc.page_count
        has_multi = total > 1

        mode = str(self.page_range_combo.currentData() or "current")
        show_custom = has_multi and (mode == "custom")

        base_rows = (
            (self._range_row_widget, has_multi),
            (self._custom_range_widget, show_custom),
        )
        for widget, vis in base_rows:
            if not vis:
                self._base_form.setRowVisible(widget, False)
        for widget, vis in base_rows:
            if vis:
                self._base_form.setRowVisible(widget, True)

        range_err = ""
        try:
            indices = self.selected_page_indices()
        except ValueError as exc:
            indices = []
            range_err = str(exc)

        if show_custom and range_err:
            self._range_err_label.setText(range_err)
            self._range_err_label.setVisible(True)
            self._ok_btn.setEnabled(False)
        else:
            self._range_err_label.setVisible(False)
            self._ok_btn.setEnabled(bool(indices))

        is_gcode = fmt == "gcode"
        is_png = fmt == "png"
        is_pdf = fmt == "pdf"
        is_svg = fmt == "svg"
        is_dxf = fmt == "dxf"

        show_dpi = is_png
        show_stroke = is_png or is_svg or is_pdf
        show_trans = is_png or is_svg or is_pdf
        show_merge = is_pdf and len(indices) > 1
        show_opt = is_gcode
        show_duplex = is_gcode and has_multi

        param_rows = (
            (self._dpi_widget, show_dpi),
            (self.stroke_width_spin, show_stroke),
            (self.transparent_check, show_trans),
            (self.merge_pdf_check, show_merge),
            (self.optimize_check, show_opt),
            (self.duplex_combo, show_duplex),
        )
        # 先隐藏再显示，防止切换格式时两套控件同时撑高布局留下空白
        for widget, vis in param_rows:
            if not vis:
                self._param_form.setRowVisible(widget, False)
        for widget, vis in param_rows:
            if vis:
                self._param_form.setRowVisible(widget, True)
        self._param_box.setVisible(not is_dxf)

        if is_png:
            cur = int(self.dpi_spin.value())
            for v, btn in self._dpi_buttons.items():
                btn.setChecked(v == cur)

        # 摘要文案
        ref_page = (
            self._doc.pages[indices[0]].page
            if indices and 0 <= indices[0] < len(self._doc.pages)
            else self._doc.page
        )
        count = len(indices)
        if not indices:
            set_role(self._summary_label, "danger")
            self._summary_label.setText(range_err or tr("请至少选择一页"))
        elif is_png:
            w, h = pixel_size(ref_page, self.dpi_spin.value())
            txt = trf(
                "输出尺寸：{v0} × {v1} 像素（页面 {v2:g} × {v3:g} mm）",
                v0=w, v1=h, v2=ref_page.width, v3=ref_page.height,
            )
            if count > 1:
                txt += " · " + trf("共 {v0} 页，将逐页导出至文件夹", v0=count)
            if w * h > _LARGE_PIXELS:
                set_role(self._summary_label, "danger")
                txt += "\n" + tr("尺寸很大，导出会占用较多内存与时间")
            else:
                set_role(self._summary_label, "muted")
            self._summary_label.setText(txt)
        elif is_pdf:
            set_role(self._summary_label, "muted")
            txt = trf("输出尺寸：{v0:g} × {v1:g} mm（PDF 矢量文档，1:1 物理尺寸）", v0=ref_page.width, v1=ref_page.height)
            if count > 1:
                extra = (
                    trf("共 {v0} 页，合并为单个 PDF", v0=count)
                    if self.merge_pdf_check.isChecked()
                    else trf("共 {v0} 页，将逐页导出至文件夹", v0=count)
                )
                txt += " · " + extra
            self._summary_label.setText(txt)
        elif is_dxf:
            set_role(self._summary_label, "muted")
            txt = trf("输出尺寸：{v0:g} × {v1:g} mm（CAD DXF，1 单位 = 1 mm）", v0=ref_page.width, v1=ref_page.height)
            if count > 1:
                txt += " · " + trf("共 {v0} 页，将逐页导出至文件夹", v0=count)
            self._summary_label.setText(txt)
        elif is_svg:
            set_role(self._summary_label, "muted")
            txt = trf("输出尺寸：{v0:g} × {v1:g} mm（矢量图，1 单位 = 1 mm）", v0=ref_page.width, v1=ref_page.height)
            if count > 1:
                txt += " · " + trf("共 {v0} 页，将逐页导出至文件夹", v0=count)
            self._summary_label.setText(txt)
        else:
            set_role(self._summary_label, "muted")
            if count == 1:
                self._summary_label.setText(
                    trf("将导出第 {v0} 页为单个 .gcode 文件", v0=indices[0] + 1)
                )
            else:
                self._summary_label.setText(
                    trf("共 {v0} 页，将逐页导出 .gcode 至所选文件夹", v0=count)
                )

        self._base_form.invalidate()
        self._base_form.activate()
        self._base_box.updateGeometry()
        self._param_form.invalidate()
        self._param_form.activate()
        self._param_box.updateGeometry()
        if self.layout() is not None:
            self.layout().invalidate()
            self.layout().activate()
        if self.isVisible():
            self.adjustSize()

    def result_request(self) -> ExportRequest:
        return ExportRequest(
            fmt=self._current_fmt(),
            page_indices=self.selected_page_indices(),
            dpi=int(self.dpi_spin.value()),
            stroke_width_mm=float(self.stroke_width_spin.value()),
            transparent=bool(self.transparent_check.isChecked()),
            optimize_gcode=bool(self.optimize_check.isChecked()),
            duplex_mode=str(self.duplex_combo.currentData() or "follow"),
            merge_pdf=bool(self.merge_pdf_check.isChecked()),
        )

    @classmethod
    def ask(
        cls,
        doc: Document,
        *,
        initial_fmt: str = "gcode",
        dpi: int = 300,
        stroke_width_mm: float = 0.35,
        transparent: bool = False,
        parent=None,
    ) -> Optional[ExportRequest]:
        dlg = cls(
            doc,
            initial_fmt=initial_fmt,
            dpi=dpi,
            stroke_width_mm=stroke_width_mm,
            transparent=transparent,
            parent=parent,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            return dlg.result_request()
        return None
