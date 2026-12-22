"""纸张设置对话框与纸张预设编辑器。

对应需求「增加 A4 纸张预设、增加纸张预设编辑器」。

* :class:`PagePresetEditorDialog` —— 新建/编辑一个用户预设（名称+尺寸+边距）。
* :class:`PageSetupDialog` —— 页面设置主对话框：选预设、切方向、调尺寸/边距、
  显示页边距参考线开关，并可另存/删除用户预设。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


from ..i18n import tr, trf
from ..core.document import (
    DEFAULT_GUIDE_LINE_WIDTH,
    DUPLEX_EVEN,
    DUPLEX_NONE,
    DUPLEX_ODD,
    GUIDE_DOUBLE_LINES,
    GUIDE_GRID,
    GUIDE_LINES,
    GUIDE_NONE,
    PageSpec,
    default_guide,
    normalize_guide_color,
    normalized_guide,
)
from ..page_presets import PagePreset, PagePresetStore
from .style import (ask_yes_no, localize_dialog_buttons, set_role, spin,
                    unify_inputs)

_CUSTOM_LABEL = "自定义尺寸"


def _spin(lo: float, hi: float, val: float, decimals: int = 1) -> QDoubleSpinBox:
    return spin(lo, hi, val, suffix=" mm", step=1.0, decimals=decimals)


class PagePresetEditorDialog(QDialog):
    """新建/编辑用户纸张预设。"""

    def __init__(self, store: PagePresetStore,
                 preset: Optional[PagePreset] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.store = store
        self._original = preset
        self.setWindowTitle(tr("纸张预设编辑器"))
        self.setMinimumWidth(360)

        root = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        self.name_edit = QComboBox()
        self.name_edit.setEditable(True)
        for p in store.builtin():
            self.name_edit.addItem(
                trf('{v0}（{v1:g}×{v2:g}）', v0=tr(p.name),
                    v1=p.width, v2=p.height), p.name)
        self.name_edit.setCurrentIndex(-1)
        self.name_edit.setEditText(preset.name if preset else "")
        self.name_edit.activated.connect(self._on_base_chosen)
        form.addRow(tr("名称"), self.name_edit)

        self.width_spin = _spin(10.0, 5000.0, preset.width if preset else 210.0)
        self.height_spin = _spin(10.0, 5000.0, preset.height if preset else 297.0)
        size_row = QHBoxLayout()
        size_row.addWidget(QLabel(tr("宽")))
        size_row.addWidget(self.width_spin, 1)
        size_row.addWidget(QLabel(tr("高")))
        size_row.addWidget(self.height_spin, 1)
        form.addRow(tr("尺寸"), size_row)

        self.margin_spin = _spin(0.0, 200.0, preset.margin if preset else 10.0)
        form.addRow(tr("页边距"), self.margin_spin)

        root.addLayout(form)

        hint = QLabel(tr("尺寸按纵向保存，使用时可在页面设置里切换横向。"))
        hint.setWordWrap(True)
        set_role(hint, "muted")
        root.addWidget(hint)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)
        localize_dialog_buttons(self)
        unify_inputs(self, button_height=30)

    def _on_base_chosen(self, index: int) -> None:
        name = self.name_edit.itemData(index)
        if not name:
            return
        p = self.store.find(name)
        if p is None:
            return
        self.name_edit.setEditText(tr(name))
        self.width_spin.setValue(p.width)
        self.height_spin.setValue(p.height)
        self.margin_spin.setValue(p.margin)

    def _on_accept(self) -> None:
        if not self.result_preset().name:
            QMessageBox.warning(self, tr("名称为空"), tr("请填写预设名称。"))
            return
        self.accept()

    def result_preset(self) -> PagePreset:
        return PagePreset(
            name=self.name_edit.currentText().strip(),
            width=self.width_spin.value(),
            height=self.height_spin.value(),
            margin=self.margin_spin.value(),
        )


class PageSetupDialog(QDialog):
    """页面设置：纸张预设 + 方向 + 尺寸/边距 + 参考线开关。"""

    def __init__(self, page: PageSpec, store: PagePresetStore,
                 guide_visible: bool = True,
                 parent: Optional[QWidget] = None,
                 on_rotate=None,
                 duplex_mode: str = DUPLEX_NONE) -> None:
        super().__init__(parent)
        self.store = store
        self._page = page
        self._on_rotate = on_rotate
        self._preset_name = page.preset_name or ""
        self._landscape = page.width > page.height
        self.setWindowTitle(tr("页面设置"))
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

        # ---- 纸张设置分组 ----
        paper_box = QGroupBox(tr("纸张"))
        paper_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self._paper_box = paper_box
        form = _make_form(paper_box)

        self.preset_combo = QComboBox()
        self._reload_presets()
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        form.addRow(tr("纸张预设"), self.preset_combo)

        manage = QHBoxLayout()
        save_btn = QPushButton(tr("另存为预设…"))
        save_btn.clicked.connect(self._save_as_preset)
        del_btn = QPushButton(tr("删除预设"))
        del_btn.clicked.connect(self._delete_preset)
        manage.addWidget(save_btn)
        manage.addWidget(del_btn)
        manage.addStretch(1)
        form.addRow("", manage)

        self.orient_combo = QComboBox()
        self.orient_combo.addItem(tr("横向"), True)
        self.orient_combo.addItem(tr("纵向"), False)
        self.orient_combo.setCurrentIndex(0 if self._landscape else 1)
        self.orient_combo.currentIndexChanged.connect(self._on_orientation)
        form.addRow(tr("方向"), self.orient_combo)

        self.width_spin = _spin(10.0, 5000.0, page.width)
        self.height_spin = _spin(10.0, 5000.0, page.height)
        sub_labels: list[QLabel] = []

        def _sub_lbl(text: str) -> QLabel:
            lb = QLabel(text)
            lb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            sub_labels.append(lb)
            return lb

        srow = QHBoxLayout()
        srow.setSpacing(6)
        srow.addWidget(_sub_lbl(tr("宽")))
        srow.addWidget(self.width_spin, 1)
        srow.addWidget(_sub_lbl(tr("高")))
        srow.addWidget(self.height_spin, 1)
        form.addRow(tr("尺寸"), srow)
        for s in (self.width_spin, self.height_spin):
            s.valueChanged.connect(self._on_manual_size)

        self.info = QLabel(tr("—"))
        set_role(self.info, "muted")
        form.addRow("", self.info)

        self.margin_spin = _spin(0.0, 200.0, page.margin)
        form.addRow(tr("页边距"), self.margin_spin)

        self.guide_check = QCheckBox(tr("显示页边距参考线"))
        self.guide_check.setChecked(bool(guide_visible))
        form.addRow("", self.guide_check)

        self.duplex_combo = QComboBox()
        self.duplex_combo.addItem(tr("单面"), DUPLEX_NONE)
        self.duplex_combo.addItem(tr("双面（偶数页 180°）"), DUPLEX_EVEN)
        self.duplex_combo.addItem(tr("双面（奇数页 180°）"), DUPLEX_ODD)
        d_idx = self.duplex_combo.findData(duplex_mode or DUPLEX_NONE)
        self.duplex_combo.setCurrentIndex(max(0, d_idx))
        self.duplex_combo.setToolTip(
            tr("仅多页时生效；画布保持正向编辑，导出 G-code 时自动旋转反面页"))
        form.addRow(tr("多页书写"), self.duplex_combo)

        # ---- 旋转纸张（连同内容，仅提供回调时显示整行） ----
        if on_rotate is not None:
            rot_row = QHBoxLayout()
            extra = tr("\n坐标映射（原点对齐/对调/反转）随页面坐标系自动换算，"
                       "机械原点标注与书写位置保持一致；撤销时一并还原。")
            for label, direction, tip in (
                    (tr("顺时针 90°"), "cw",
                     tr("纸张与内容一起顺时针旋转 90°") + extra),
                    (tr("逆时针 90°"), "ccw",
                     tr("纸张与内容一起逆时针旋转 90°") + extra),
                    (tr("180°"), "180",
                     tr("纸张与内容一起旋转 180°") + extra)):
                b = QPushButton(label)
                b.setToolTip(tip)
                b.clicked.connect(
                    lambda _=False, d=direction: self._rotate(d))
                rot_row.addWidget(b)
            rot_row.addStretch(1)
            form.addRow(tr("旋转纸张"), rot_row)

        root.addWidget(paper_box)

        # ---- 辅助线设置分组 ----
        g = normalized_guide(page.guide) or default_guide()
        self._guide_rotation: int = int(g.get("rotation", 0) or 0)
        guide_box = QGroupBox(tr("辅助线"))
        guide_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self._guide_box = guide_box
        self._guide_form = _make_form(guide_box)

        self.guide_style_combo = QComboBox()
        self.guide_style_combo.addItem(tr("网格"), GUIDE_GRID)
        self.guide_style_combo.addItem(tr("横线"), GUIDE_LINES)
        self.guide_style_combo.addItem(tr("双横线"), GUIDE_DOUBLE_LINES)
        self.guide_style_combo.addItem(tr("无"), GUIDE_NONE)
        s_idx = self.guide_style_combo.findData(g.get("style", GUIDE_GRID))
        self.guide_style_combo.setCurrentIndex(max(0, s_idx))
        self._guide_form.addRow(tr("样式"), self.guide_style_combo)

        # 网格间距（横向 / 纵向）
        self._grid_row_widget = QWidget()
        grid_lay = QHBoxLayout(self._grid_row_widget)
        grid_lay.setContentsMargins(0, 0, 0, 0)
        grid_lay.setSpacing(6)
        self.grid_x_spin = _spin(1.0, 500.0, float(g.get("grid_x", 10.0)))
        self.grid_y_spin = _spin(1.0, 500.0, float(g.get("grid_y", 10.0)))
        grid_lay.addWidget(_sub_lbl(tr("横向")))
        grid_lay.addWidget(self.grid_x_spin, 1)
        grid_lay.addWidget(_sub_lbl(tr("纵向")))
        grid_lay.addWidget(self.grid_y_spin, 1)
        self._guide_form.addRow(tr("网格间距"), self._grid_row_widget)

        # 横线间距与副线间距
        self._lines_row_widget = QWidget()
        lines_lay = QHBoxLayout(self._lines_row_widget)
        lines_lay.setContentsMargins(0, 0, 0, 0)
        lines_lay.setSpacing(6)
        self.line_spacing_spin = _spin(2.0, 100.0, float(g.get("line_spacing", 8.0)))
        self._sub_gap_label = QLabel(tr("副线"))
        self._sub_gap_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.double_gap_spin = _spin(0.5, 20.0, float(g.get("double_gap", 2.0)))
        lines_lay.addWidget(self.line_spacing_spin, 1)
        lines_lay.addWidget(self._sub_gap_label)
        lines_lay.addWidget(self.double_gap_spin, 1)
        self._guide_form.addRow(tr("行距"), self._lines_row_widget)

        # 上下留白（顶部 / 底部）
        self._margins_row_widget = QWidget()
        margins_lay = QHBoxLayout(self._margins_row_widget)
        margins_lay.setContentsMargins(0, 0, 0, 0)
        margins_lay.setSpacing(6)
        self.line_top_spin = _spin(0.0, 200.0, float(g.get("top_margin", 20.0)))
        self.line_bot_spin = _spin(0.0, 200.0, float(g.get("bottom_margin", 15.0)))
        margins_lay.addWidget(_sub_lbl(tr("顶部")))
        margins_lay.addWidget(self.line_top_spin, 1)
        margins_lay.addWidget(_sub_lbl(tr("底部")))
        margins_lay.addWidget(self.line_bot_spin, 1)
        self._guide_form.addRow(tr("上下留白"), self._margins_row_widget)

        # 左右留白（左侧 / 右侧，默认 1cm = 10mm）
        self._lr_margins_row_widget = QWidget()
        lr_lay = QHBoxLayout(self._lr_margins_row_widget)
        lr_lay.setContentsMargins(0, 0, 0, 0)
        lr_lay.setSpacing(6)
        self.line_left_spin = _spin(
            0.0, 200.0,
            float(g.get("left_margin", 10.0) if g.get("left_margin") is not None else 10.0),
        )
        self.line_right_spin = _spin(
            0.0, 200.0,
            float(g.get("right_margin", 10.0) if g.get("right_margin") is not None else 10.0),
        )
        lr_lay.addWidget(_sub_lbl(tr("左侧")))
        lr_lay.addWidget(self.line_left_spin, 1)
        lr_lay.addWidget(_sub_lbl(tr("右侧")))
        lr_lay.addWidget(self.line_right_spin, 1)
        self._guide_form.addRow(tr("左右留白"), self._lr_margins_row_widget)

        # 辅助线粗细与颜色（仅画布显示）
        self._appearance_row_widget = QWidget()
        app_lay = QHBoxLayout(self._appearance_row_widget)
        app_lay.setContentsMargins(0, 0, 0, 0)
        app_lay.setSpacing(6)
        self.guide_width_spin = spin(
            0.5, 6.0,
            float(g.get("line_width", DEFAULT_GUIDE_LINE_WIDTH)),
            suffix=" px", step=0.2, decimals=1,
        )
        self._guide_color: str = normalize_guide_color(g.get("color", ""))
        self.guide_color_btn = QPushButton()
        self.guide_color_btn.setToolTip(tr("选择辅助线颜色"))
        self.guide_color_btn.clicked.connect(self._pick_guide_color)
        self.guide_color_reset_btn = QPushButton(tr("重置"))
        self.guide_color_reset_btn.clicked.connect(lambda: self.set_guide_color(""))
        app_lay.addWidget(_sub_lbl(tr("粗细")))
        app_lay.addWidget(self.guide_width_spin, 1)
        app_lay.addWidget(_sub_lbl(tr("颜色")))
        app_lay.addWidget(self.guide_color_btn, 1)
        app_lay.addWidget(self.guide_color_reset_btn)
        self._guide_form.addRow(tr("线条"), self._appearance_row_widget)
        self._update_guide_color_button()

        # 对齐上下两组表单的标签列宽度，以及成对输入控件的内嵌标签宽度
        form_labels: list[QLabel] = []
        for frm in (form, self._guide_form):
            for r in range(frm.rowCount()):
                item = frm.itemAt(r, QFormLayout.LabelRole)
                if item is not None:
                    w = item.widget()
                    if isinstance(w, QLabel) and w.text():
                        form_labels.append(w)
        if form_labels:
            max_w = max(w.sizeHint().width() for w in form_labels)
            for w in form_labels:
                w.setMinimumWidth(max_w)
                w.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        if sub_labels:
            sub_max_w = max(w.sizeHint().width() for w in sub_labels)
            for w in sub_labels:
                w.setMinimumWidth(sub_max_w)

        self.guide_style_combo.currentIndexChanged.connect(self._on_guide_style_changed)
        root.addWidget(guide_box)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)
        localize_dialog_buttons(self)
        self._update_info()
        unify_inputs(self, button_height=30)
        self._sync_guide_rows()

    # --------------------------------------------------------------- 预设列表
    def _reload_presets(self) -> None:
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItem(tr(_CUSTOM_LABEL), "")
        for p in self.store.builtin():
            self.preset_combo.addItem(
                f"{tr(p.name)}  ({p.width:g}×{p.height:g})", p.name)
        users = self.store.user()
        if users:
            self.preset_combo.insertSeparator(self.preset_combo.count())
            for p in users:
                self.preset_combo.addItem(
                    f"{p.name}  ({p.width:g}×{p.height:g})", p.name)
        idx = self.preset_combo.findData(self._preset_name)
        if idx < 0 and self._preset_name:
            # 预设可能已被删除 → 退化为自定义尺寸，避免保留失效名字
            self._preset_name = ""
            idx = 0
        self.preset_combo.setCurrentIndex(max(0, idx))
        self.preset_combo.blockSignals(False)

    def _current_landscape(self) -> bool:
        return bool(self.orient_combo.currentData())

    def _on_preset_changed(self, index: int) -> None:
        name = self.preset_combo.itemData(index) or ""
        self._preset_name = name
        if not name:
            self._update_info()
            return
        p = self.store.find(name)
        if p is None:
            return
        w, h = p.oriented(self._current_landscape())
        self.width_spin.blockSignals(True)
        self.height_spin.blockSignals(True)
        self.width_spin.setValue(w)
        self.height_spin.setValue(h)
        self.margin_spin.setValue(p.margin)
        self.width_spin.blockSignals(False)
        self.height_spin.blockSignals(False)
        self._update_info()

    def _on_orientation(self) -> None:
        landscape = self._current_landscape()
        if self._preset_name:
            self._on_preset_changed(self.preset_combo.currentIndex())
            return
        # 自定义尺寸：交换宽高
        w, h = self.width_spin.value(), self.height_spin.value()
        if (w > h) != landscape:
            self.width_spin.blockSignals(True)
            self.height_spin.blockSignals(True)
            self.width_spin.setValue(h)
            self.height_spin.setValue(w)
            self.width_spin.blockSignals(False)
            self.height_spin.blockSignals(False)
        self._update_info()

    def _on_manual_size(self) -> None:
        # 手动改尺寸即视为自定义
        if self.preset_combo.currentIndex() != 0:
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentIndex(0)
            self.preset_combo.blockSignals(False)
            self._preset_name = ""
        self._update_info()

    def _update_info(self) -> None:
        w, h = self.width_spin.value(), self.height_spin.value()
        self.info.setText(
            trf('{v0:.1f} × {v1:.1f} mm   （{v2:.2f} × {v3:.2f} 英寸）', v0=w, v1=h, v2=w / 25.4, v3=h / 25.4))

    def _guide_preview_hex(self) -> str:
        """返回当前辅助线色块预览使用的颜色（未自定义时按样式取默认色）。"""
        if self._guide_color:
            return self._guide_color
        style = str(self.guide_style_combo.currentData() or GUIDE_GRID)
        return "#7a7a7a" if style == GUIDE_GRID else "#417dc3"

    def _update_guide_color_button(self) -> None:
        """刷新辅助线颜色按钮色块图标、文案及重置按钮可用状态。"""
        pm = QPixmap(14, 14)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.fillRect(1, 1, 12, 12, QColor(self._guide_preview_hex()))
        p.setPen(QColor(128, 128, 128, 180))
        p.drawRect(0, 0, 13, 13)
        p.end()
        self.guide_color_btn.setIcon(QIcon(pm))
        self.guide_color_btn.setText(self._guide_color if self._guide_color else tr("默认"))
        self.guide_color_reset_btn.setEnabled(bool(self._guide_color))

    def set_guide_color(self, color: str) -> None:
        """设置自定义辅助线颜色（空串表示恢复样式默认色）。"""
        self._guide_color = normalize_guide_color(color)
        self._update_guide_color_button()

    def _pick_guide_color(self) -> None:
        initial = QColor(self._guide_preview_hex())
        col = QColorDialog.getColor(initial, self, tr("选择辅助线颜色"))
        if col.isValid():
            self.set_guide_color(col.name())

    def _on_guide_style_changed(self, _index: int) -> None:
        # 用户主动切换辅助线样式时复位旋转角，避免切到新样式仍沿用旧方向
        self._guide_rotation = 0
        self._sync_guide_rows()

    def _sync_guide_rows(self) -> None:
        style = str(self.guide_style_combo.currentData() or GUIDE_GRID)
        is_grid = (style == GUIDE_GRID)
        is_lines = style in (GUIDE_LINES, GUIDE_DOUBLE_LINES)
        is_double = (style == GUIDE_DOUBLE_LINES)
        rows = (
            (self._grid_row_widget, is_grid),
            (self._lines_row_widget, is_lines),
            (self._margins_row_widget, is_lines),
            (self._lr_margins_row_widget, is_lines),
            (self._appearance_row_widget, style != GUIDE_NONE),
        )
        # 先隐藏再显示，避免切换中途两套控件同时撑高布局
        for widget, vis in rows:
            if not vis:
                self._guide_form.setRowVisible(widget, False)
        self._sub_gap_label.setVisible(is_double)
        self.double_gap_spin.setVisible(is_double)
        for widget, vis in rows:
            if vis:
                self._guide_form.setRowVisible(widget, True)
        self._update_guide_color_button()
        self._guide_form.invalidate()
        self._guide_form.activate()
        self._guide_box.updateGeometry()
        if self.layout() is not None:
            self.layout().invalidate()
            self.layout().activate()
        if self.isVisible():
            self.adjustSize()

    def _rotate(self, direction: str) -> None:
        """在对话框内就地旋转纸张（会改动文档并立即刷新界面）。"""
        if self._on_rotate is None:
            return
        self._on_rotate(direction)
        # 旋转后页面尺寸与辅助线方向已变，刷新控件与缓存旋转角
        page = self._page
        self._guide_rotation = int((normalized_guide(page.guide) or default_guide()).get("rotation", 0) or 0)
        self.width_spin.blockSignals(True)
        self.height_spin.blockSignals(True)
        self.width_spin.setValue(page.width)
        self.height_spin.setValue(page.height)
        self.width_spin.blockSignals(False)
        self.height_spin.blockSignals(False)
        self._landscape = page.width > page.height
        self.orient_combo.blockSignals(True)
        self.orient_combo.setCurrentIndex(0 if self._landscape else 1)
        self.orient_combo.blockSignals(False)
        self._update_info()

    # --------------------------------------------------------------- 预设管理
    def _save_as_preset(self) -> None:
        init = PagePreset(
            name=self._preset_name or "我的纸张",
            width=min(self.width_spin.value(), self.height_spin.value()),
            height=max(self.width_spin.value(), self.height_spin.value()),
            margin=self.margin_spin.value(),
        )
        dlg = PagePresetEditorDialog(self.store, init, self)
        if dlg.exec() != QDialog.Accepted:
            return
        preset = dlg.result_preset()
        if self.store.is_builtin(preset.name):
            QMessageBox.warning(self, tr("名称冲突"),
                                trf('「{v0}」是内置预设名，请换一个名称。', v0=preset.name))
            return
        try:
            self.store.add(preset)
        except ValueError as exc:
            QMessageBox.warning(self, tr("无法保存预设"), str(exc))
            return
        self._preset_name = preset.name
        self._reload_presets()
        self._on_preset_changed(self.preset_combo.currentIndex())

    def _delete_preset(self) -> None:
        name = self.preset_combo.currentData() or ""
        if not name:
            QMessageBox.information(self, tr("删除预设"), tr("当前是自定义尺寸，无可删除的预设。"))
            return
        if self.store.is_builtin(name):
            QMessageBox.information(self, tr("删除预设"), trf('「{v0}」是内置预设，无法删除。', v0=name))
            return
        if not ask_yes_no(self, tr("删除预设"),
                          trf('确定删除用户预设「{v0}」？', v0=name)):
            return
        self.store.remove(name)
        self._preset_name = ""
        self._reload_presets()
        self.preset_combo.setCurrentIndex(0)

    # --------------------------------------------------------------- 取值
    def result_width(self) -> float:
        return self.width_spin.value()

    def result_height(self) -> float:
        return self.height_spin.value()

    def result_margin(self) -> float:
        return self.margin_spin.value()

    def result_preset_name(self) -> str:
        return self._preset_name

    def guide_visible(self) -> bool:
        return self.guide_check.isChecked()

    def result_duplex_mode(self) -> str:
        return str(self.duplex_combo.currentData() or DUPLEX_NONE)

    def result_guide(self) -> Optional[dict]:
        return normalized_guide({
            "style": str(self.guide_style_combo.currentData() or GUIDE_GRID),
            "grid_x": self.grid_x_spin.value(),
            "grid_y": self.grid_y_spin.value(),
            "line_spacing": self.line_spacing_spin.value(),
            "top_margin": self.line_top_spin.value(),
            "bottom_margin": self.line_bot_spin.value(),
            "left_margin": self.line_left_spin.value(),
            "right_margin": self.line_right_spin.value(),
            "double_gap": self.double_gap_spin.value(),
            "baseline_offset": float((self._page.guide or {}).get("baseline_offset", 0.0)),
            "line_width": self.guide_width_spin.value(),
            "color": self._guide_color,
            "rotation": self._guide_rotation,
        })
