"""文本编辑对话框：内容 + 字体回退链 + 排版参数，带实时预览。

「字体回退链」是单文档多字体的操作方式：把中文字体与英文字体都加入列表，
排版时自动按字选取首个含该字的字体，从而实现中英混排。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


from ..i18n import tr, trf
from ..fonts.builder import TextSpec
from ..fonts.manager import FontManager
from .perturb_panel import PerturbPanel
from .style import (fit_dialog_to_screen, localize_dialog_buttons,
                    set_role, spin, unify_inputs)


class TextEditDialog(QDialog):
    """编辑一个文本对象的源参数。"""

    def __init__(self, spec: TextSpec, manager: FontManager,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("文本编辑"))
        # 布局分为「内容」「字体」「排版」「手写扰动」四页签，底部常驻摘要栏。
        # 最小宽 780：英文双栏卡片实测可完整容纳且不挤压；高度下限 560，更矮屏幕由页面滚动兜底。
        self.setMinimumSize(780, 560)
        self.manager = manager
        self._spec = spec.clone()
        # 在 _build_ui 之前初始化：构建控件时会触发预览刷新，需要这些字段存在
        self._weights: dict[str, float] = {}
        self._font_seed = int(spec.font_seed)
        self._overrides: dict[str, dict] = {}
        self._flow_id = str(getattr(spec, "flow_id", "") or "").strip()
        self._flow_index = int(getattr(spec, "flow_index", 0) or 0)

        self._build_ui()
        self._load_spec(spec)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # ===== 页签 1：内容（独立编辑区，互不挤压） =====
        content_tab = QWidget()
        croot = QVBoxLayout(content_tab)
        croot.addWidget(QLabel(tr("文本内容：")))
        self.text_edit = QTextEdit()
        self.text_edit.setAcceptRichText(False)
        f = QFont("monospace")
        f.setStyleHint(QFont.Monospace)
        self.text_edit.setFont(f)
        self.text_edit.setMinimumHeight(240)
        self.text_edit.textChanged.connect(self._update_preview)
        croot.addWidget(self.text_edit, 1)
        self.tabs.addTab(content_tab, tr("内容"))

        # ===== 页签 2：字体（左：字体回退链 + 随机混用；右：指定字符字体） =====
        font_page = QWidget()
        font_scroll = QScrollArea()
        font_scroll.setWidgetResizable(True)
        font_scroll.setFrameShape(QFrame.NoFrame)
        font_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        font_scroll.setWidget(font_page)
        self._font_scroll = font_scroll
        self.tabs.addTab(font_scroll, tr("字体"))

        font_cols = QHBoxLayout(font_page)
        font_cols.setContentsMargins(8, 8, 8, 8)
        font_cols.setSpacing(12)

        # 左栏：字体回退链 + 随机混用字体（同一因果链）
        font_left = QVBoxLayout()
        font_left.setSpacing(10)

        chain_group = QGroupBox(tr("字体（按顺序回退）"))
        chain_lay = QVBoxLayout(chain_group)
        chain_lay.setSpacing(8)

        self.chain_list = QListWidget()
        self.chain_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.chain_list.setMinimumHeight(140)
        self.chain_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.chain_list.setTextElideMode(Qt.ElideRight)
        self.chain_list.currentRowChanged.connect(self._on_chain_row_changed)
        chain_lay.addWidget(self.chain_list, 1)

        ch_add_row = QHBoxLayout()
        ch_add_row.setSpacing(6)
        self.font_combo = QComboBox()
        self.font_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.font_combo.setMinimumContentsLength(8)
        for e in self.manager.visible_entries():
            self.font_combo.addItem(f"{e.display_name}  [{e.kind}]", e.name)
        ch_add_row.addWidget(self.font_combo, 1)
        add_btn = QPushButton(tr("添加"))
        add_btn.clicked.connect(self._add_font)
        ch_add_row.addWidget(add_btn)
        chain_lay.addLayout(ch_add_row)

        ch_ops_row = QHBoxLayout()
        ch_ops_row.setSpacing(6)
        up_btn = QPushButton(tr("上移"))
        up_btn.clicked.connect(lambda: self._move_font(-1))
        down_btn = QPushButton(tr("下移"))
        down_btn.clicked.connect(lambda: self._move_font(1))
        del_btn = QPushButton(tr("移除"))
        del_btn.clicked.connect(self._remove_font)
        ch_ops_row.addWidget(up_btn)
        ch_ops_row.addWidget(down_btn)
        ch_ops_row.addWidget(del_btn)
        chain_lay.addLayout(ch_ops_row)
        font_left.addWidget(chain_group, 1)

        rnd_group = QGroupBox(tr("随机混用字体"))
        rnd_lay = QVBoxLayout(rnd_group)
        rnd_lay.setSpacing(6)
        self.random_check = QCheckBox(tr("随机混用列表中的字体"))
        self.random_check.setToolTip(
            tr("按字体权重随机分配各字使用的字体"))
        self.random_check.toggled.connect(self._on_random_toggled)
        rnd_lay.addWidget(self.random_check)

        self._random_params_box = QWidget()
        rnd_form = QFormLayout(self._random_params_box)
        rnd_form.setContentsMargins(0, 0, 0, 0)
        rnd_form.setHorizontalSpacing(10)
        rnd_form.setVerticalSpacing(6)
        rnd_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        rnd_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        wrow = QHBoxLayout()
        wrow.setSpacing(6)
        self.weight_spin = QDoubleSpinBox()
        self.weight_spin.setRange(0.0, 100.0)
        self.weight_spin.setSingleStep(0.1)
        self.weight_spin.setDecimals(2)
        self.weight_spin.setValue(1.0)
        self.weight_spin.setToolTip(
            tr("越大越常被选中（0 = 仅作缺字回退，不参与随机）"))
        self.weight_spin.valueChanged.connect(self._on_weight_changed)
        wrow.addWidget(self.weight_spin, 1)
        reset_btn = QPushButton(tr("重置"))
        reset_btn.clicked.connect(lambda: self.weight_spin.setValue(1.0))
        wrow.addWidget(reset_btn)
        rnd_form.addRow(tr("字体权重"), wrow)

        fseed_row = QHBoxLayout()
        fseed_row.setSpacing(6)
        self.font_seed_spin = QSpinBox()
        self.font_seed_spin.setRange(0, 2147483647)
        self.font_seed_spin.setToolTip(
            tr("按权重随机选用字体时的随机数种子，可手动输入固定复现"))
        self.font_seed_spin.valueChanged.connect(self._on_font_seed_changed)
        fseed_row.addWidget(self.font_seed_spin, 1)
        self.reseed_font_btn = QPushButton(tr("随机"))
        self.reseed_font_btn.setToolTip(tr("换一个种子，重新随机分配各字使用哪款字体"))
        from .icons import action_icon
        _shf = action_icon("reshuffle_font")
        if _shf is not None:
            self.reseed_font_btn.setIcon(_shf)
        self.reseed_font_btn.clicked.connect(self._reseed_fonts)
        fseed_row.addWidget(self.reseed_font_btn)
        rnd_form.addRow(tr("随机种子"), fseed_row)
        rnd_lay.addWidget(self._random_params_box)
        font_left.addWidget(rnd_group, 0)
        font_cols.addLayout(font_left, 1)

        # 右栏：指定字符字体
        ov_group = QGroupBox(tr("指定字符字体"))
        ov_lay = QVBoxLayout(ov_group)
        ov_lay.setSpacing(8)
        ov_form = QFormLayout()
        ov_form.setContentsMargins(0, 0, 0, 0)
        ov_form.setHorizontalSpacing(10)
        ov_form.setVerticalSpacing(6)
        ov_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        ov_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        ov_top = QHBoxLayout()
        ov_top.setSpacing(6)
        self.ov_chars_edit = QLineEdit()
        self.ov_chars_edit.setPlaceholderText(tr("输入字符，如 ±×÷"))
        self.ov_chars_edit.returnPressed.connect(self._apply_char_override)
        ov_top.addWidget(self.ov_chars_edit, 1)
        ov_top.addWidget(QLabel(tr("缩放")))
        self.ov_scale_spin = spin(0.1, 3.0, 1.0, " ×", step=0.05)
        ov_top.addWidget(self.ov_scale_spin)
        ov_form.addRow(tr("字符"), ov_top)

        ov_font_row = QHBoxLayout()
        ov_font_row.setSpacing(6)
        self.ov_font_combo = QComboBox()
        self.ov_font_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.ov_font_combo.setMinimumContentsLength(6)
        for e in self.manager.visible_entries():
            self.ov_font_combo.addItem(f"{e.display_name}  [{e.kind}]", e.name)
        ov_font_row.addWidget(self.ov_font_combo, 1)
        self.ov_add_btn = QPushButton(tr("添加"))
        self.ov_add_btn.clicked.connect(self._apply_char_override)
        ov_font_row.addWidget(self.ov_add_btn)
        ov_form.addRow(tr("字体"), ov_font_row)
        ov_lay.addLayout(ov_form)

        # 分别统一左右两栏表单标签宽度
        for frm in (rnd_form, ov_form):
            lbls = []
            for r in range(frm.rowCount()):
                item = frm.itemAt(r, QFormLayout.LabelRole)
                if item is not None and isinstance(item.widget(), QLabel):
                    lbls.append(item.widget())
            if lbls:
                max_w = max(w.sizeHint().width() for w in lbls)
                for w in lbls:
                    w.setMinimumWidth(max_w)
                    w.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.ov_list = QListWidget()
        self.ov_list.setMinimumHeight(140)
        self.ov_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.ov_list.setTextElideMode(Qt.ElideRight)
        self.ov_list.currentRowChanged.connect(self._on_override_row_changed)
        ov_lay.addWidget(self.ov_list, 1)

        ov_del_row = QHBoxLayout()
        ov_del_row.addStretch(1)
        self.ov_del_btn = QPushButton(tr("删除"))
        self.ov_del_btn.setEnabled(False)
        self.ov_del_btn.clicked.connect(self._clear_selected_override)
        ov_del_row.addWidget(self.ov_del_btn)
        ov_lay.addLayout(ov_del_row)
        font_cols.addWidget(ov_group, 1)

        # ===== 页签 3：排版（按「文字与段落」「文本框与词距」两组双栏卡片排布） =====
        layout_page = QWidget()
        layout_scroll = QScrollArea()
        layout_scroll.setWidgetResizable(True)
        layout_scroll.setFrameShape(QFrame.NoFrame)
        layout_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        layout_scroll.setWidget(layout_page)
        self._layout_scroll = layout_scroll
        self.tabs.addTab(layout_scroll, tr("排版"))

        layout_root = QVBoxLayout(layout_page)
        layout_root.setContentsMargins(8, 8, 8, 8)
        layout_root.setSpacing(12)

        def _make_param_form() -> QFormLayout:
            f = QFormLayout()
            f.setContentsMargins(0, 0, 0, 0)
            f.setHorizontalSpacing(10)
            f.setVerticalSpacing(8)
            f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
            f.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
            return f

        # 卡片 1：文字与段落
        text_group = QGroupBox(tr("文字与段落"))
        text_cols = QHBoxLayout(text_group)
        text_cols.setSpacing(24)
        form_tl = _make_param_form()
        form_tr = _make_param_form()

        self.size_spin = spin(0.5, 500.0, 10.0, " mm")
        self.size_spin.valueChanged.connect(self._update_preview)
        form_tl.addRow(tr("字号"), self.size_spin)

        self.cs_spin = spin(-20.0, 50.0, 0.0, " mm", step=0.1)
        self.cs_spin.valueChanged.connect(self._update_preview)
        form_tr.addRow(tr("字距"), self.cs_spin)

        self.ls_spin = spin(0.5, 5.0, 1.4, " ×", step=0.05)
        self.ls_spin.valueChanged.connect(self._update_preview)
        form_tl.addRow(tr("行距"), self.ls_spin)

        self.fixed_lh_spin = spin(0.0, 200.0, 0.0, " mm", step=0.5)
        self.fixed_lh_spin.setSpecialValueText(tr("按倍数"))
        self.fixed_lh_spin.setToolTip(
            tr("绝对固定行距（mm）：大于 0 时固定行基线间距，改字号不跑偏横线。"))
        self.fixed_lh_spin.valueChanged.connect(self._update_preview)
        form_tr.addRow(tr("固定行距"), self.fixed_lh_spin)

        self.align_combo = QComboBox()
        self.align_combo.addItem(tr("左对齐"), "left")
        self.align_combo.addItem(tr("居中"), "center")
        self.align_combo.addItem(tr("右对齐"), "right")
        self.align_combo.currentIndexChanged.connect(self._update_preview)
        form_tl.addRow(tr("对齐"), self.align_combo)

        self.dir_combo = QComboBox()
        self.dir_combo.addItem(tr("横排"), "h")
        self.dir_combo.addItem(tr("竖排·右到左"), "v-rl")
        self.dir_combo.addItem(tr("竖排·左到右"), "v-lr")
        self.dir_combo.currentIndexChanged.connect(self._update_preview)
        form_tr.addRow(tr("书写方向"), self.dir_combo)

        text_cols.addLayout(form_tl, 1)
        text_cols.addLayout(form_tr, 1)
        layout_root.addWidget(text_group)

        # 卡片 2：文本框与词距
        box_group = QGroupBox(tr("文本框与词距"))
        box_cols = QHBoxLayout(box_group)
        box_cols.setSpacing(24)
        form_bl = _make_param_form()
        form_br = _make_param_form()

        self.fw_spin = spin(0.0, 2000.0, 0.0, " mm", step=5.0)
        self.fw_spin.setToolTip(
            tr("文本框宽度：大于 0 时按该宽度自动换行（0 = 不限宽）。\n"
            "也可以之后在画布上直接拖动文本框右缘的手柄调整。"))
        self.fw_spin.valueChanged.connect(self._update_preview)
        form_bl.addRow(tr("文本框宽度"), self.fw_spin)

        self.fh_spin = spin(0.0, 2000.0, 0.0, " mm", step=5.0)
        self.fh_spin.setSpecialValueText(tr("不限高"))
        self.fh_spin.setToolTip(
            tr("文本框高度上限（mm）：大于 0 时超出隐藏并在画布右下角显示红色 + 按钮。"))
        self.fh_spin.valueChanged.connect(self._update_preview)
        form_br.addRow(tr("文本框高度"), self.fh_spin)

        self.ws_spin = spin(0.0, 400.0, 100.0, " %", step=5.0)
        self.ws_spin.setDecimals(0)
        self.ws_spin.setToolTip(tr("空格宽度百分比（100=字体默认步距）"))
        self.ws_spin.valueChanged.connect(self._update_preview)
        form_bl.addRow(tr("词距"), self.ws_spin)

        self.wsr_spin = spin(0.0, 100.0, 0.0, " %", step=5.0)
        self.wsr_spin.setDecimals(0)
        self.wsr_spin.setToolTip(tr("空格宽度随机幅度（±%），模拟手写时词距忽大忽小"))
        self.wsr_spin.valueChanged.connect(self._update_preview)
        form_br.addRow(tr("词距随机"), self.wsr_spin)

        box_cols.addLayout(form_bl, 1)
        box_cols.addLayout(form_br, 1)
        layout_root.addWidget(box_group)

        # 上下两张卡片统一左列和右列的标签列宽，保证输入框左边线垂直对齐
        for col_forms in ((form_tl, form_bl), (form_tr, form_br)):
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

        layout_root.addStretch(1)

        # ===== 页签 4：手写扰动（宽弹窗双栏排布，纯文本隐藏图形线条分组） =====
        self.perturb_panel = PerturbPanel(
            params=self._spec.perturb, size_hint=10.0, columns=2, mode="text")
        self.perturb_panel.paramsChanged.connect(self._update_preview)
        self.perturb_panel.set_size_hint(self.size_spin.value())
        self.tabs.addTab(self.perturb_panel, tr("手写扰动"))

        # 实时摘要栏常驻在页签下方，空内容时不占视觉噪音
        self.preview_label = QLabel("")
        self.preview_label.setWordWrap(True)
        set_role(self.preview_label, "muted")
        self.preview_label.setVisible(False)
        root.addWidget(self.preview_label)

        # 按钮
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        localize_dialog_buttons(self)
        unify_inputs(self, button_height=30)
        # 充实紧凑默认高度；小屏由屏幕可用区域收敛，各页签可滚动。
        fit_dialog_to_screen(self, 800, 640)

    def _on_random_toggled(self, enabled: bool) -> None:
        self._random_params_box.setVisible(enabled)
        self._refresh_chain_labels()
        self._update_preview()

    # ------------------------------------------------------------- 数据装载
    def _load_spec(self, spec: TextSpec) -> None:
        self.text_edit.setPlainText(spec.text)
        self._weights = dict(spec.font_weights)
        self._font_seed = int(spec.font_seed)
        self.font_seed_spin.blockSignals(True)
        self.font_seed_spin.setValue(self._font_seed)
        self.font_seed_spin.blockSignals(False)
        self._overrides = {k: dict(v)
                           for k, v in getattr(spec, "char_overrides", {}).items()}
        self._refresh_override_list()

        # 向后兼容旧工程的 fallback_font：统一合并到字体列表末尾
        names = list(spec.font_names)
        if spec.fallback_font and spec.fallback_font not in names:
            names.append(spec.fallback_font)
            if spec.random_fonts and spec.fallback_font not in self._weights:
                self._weights[spec.fallback_font] = 0.0

        self.random_check.blockSignals(True)
        self.random_check.setChecked(bool(spec.random_fonts))
        self.random_check.blockSignals(False)

        for name in names:
            self._append_font(name)
        if self.chain_list.count() == 0:
            # 默认给一个英文字体
            for cand in ("futural", "scripts", "cursive"):
                if self.manager.get_entry(cand):
                    self._append_font(cand)
                    break

        self.size_spin.setValue(spec.size)
        self.ls_spin.setValue(spec.line_spacing)
        self.cs_spin.setValue(spec.char_spacing)
        self.fw_spin.setValue(float(getattr(spec, "frame_width", 0.0) or 0.0))
        self.fixed_lh_spin.setValue(float(getattr(spec, "fixed_line_height", 0.0) or 0.0))
        self.fh_spin.setValue(float(getattr(spec, "frame_height", 0.0) or 0.0))
        self._flow_id = str(getattr(spec, "flow_id", "") or "").strip()
        self._flow_index = int(getattr(spec, "flow_index", 0) or 0)
        ai = self.align_combo.findData(spec.align)
        if ai >= 0:
            self.align_combo.setCurrentIndex(ai)
        di = self.dir_combo.findData(getattr(spec, "direction", "h") or "h")
        if di >= 0:
            self.dir_combo.setCurrentIndex(di)
        self.ws_spin.setValue(float(getattr(spec, "word_space", 100.0)))
        self.wsr_spin.setValue(float(getattr(spec, "word_space_random", 0.0)))
        if self.chain_list.count():
            self.chain_list.setCurrentRow(0)
        self._on_random_toggled(self.random_check.isChecked())

    def _set_item_weight(self, item, weight: float, show_weight: Optional[bool] = None) -> None:
        base = item.text().split("  ×", 1)[0]
        if show_weight is None:
            show_weight = self.random_check.isChecked()
        item.setText(f"{base}  ×{weight:g}" if show_weight else base)

    def _refresh_chain_labels(self) -> None:
        show_w = self.random_check.isChecked()
        for i in range(self.chain_list.count()):
            item = self.chain_list.item(i)
            name = item.data(Qt.UserRole)
            self._set_item_weight(item, self._weights.get(name, 1.0), show_w)

    def _on_chain_row_changed(self, row: int) -> None:
        if row >= 0:
            name = self.chain_list.item(row).data(Qt.UserRole)
            self.weight_spin.blockSignals(True)
            self.weight_spin.setValue(self._weights.get(name, 1.0))
            self.weight_spin.blockSignals(False)
        self._update_preview()

    def _on_weight_changed(self, value: float) -> None:
        row = self.chain_list.currentRow()
        if row < 0:
            return
        item = self.chain_list.item(row)
        name = item.data(Qt.UserRole)
        self._weights[name] = float(value)
        self._set_item_weight(item, value)
        self._update_preview()

    def _on_font_seed_changed(self, value: int) -> None:
        self._font_seed = int(value)
        self._update_preview()

    def _reseed_fonts(self) -> None:
        self._font_seed = (self._font_seed * 1103515245 + 12345) % (2 ** 31)
        self.font_seed_spin.blockSignals(True)
        self.font_seed_spin.setValue(self._font_seed)
        self.font_seed_spin.blockSignals(False)
        self._update_preview()

    # ----------------------------------------------------- 指定字符字体
    def _apply_char_override(self) -> None:
        name = self.ov_font_combo.currentData()
        if not name:
            return
        chars = [ch for ch in self.ov_chars_edit.text() if not ch.isspace()]
        if not chars:
            self.ov_chars_edit.setFocus()
            return
        scale = self.ov_scale_spin.value()
        for ch in dict.fromkeys(chars):
            self._overrides[ch] = {"font": name, "scale": scale}
        self._refresh_override_list()
        self.ov_chars_edit.clear()
        self._update_preview()

    def _on_override_row_changed(self, row: int) -> None:
        has_row = row >= 0
        self.ov_del_btn.setEnabled(has_row)
        if not has_row:
            return
        ch = self.ov_list.item(row).data(Qt.UserRole)
        ov = self._overrides.get(ch)
        if not ov:
            return
        self.ov_chars_edit.setText(ch)
        fidx = self.ov_font_combo.findData(ov.get("font", ""))
        if fidx >= 0:
            self.ov_font_combo.setCurrentIndex(fidx)
        self.ov_scale_spin.setValue(float(ov.get("scale", 1.0) or 1.0))

    def _clear_selected_override(self) -> None:
        row = self.ov_list.currentRow()
        if row < 0:
            return
        self._overrides.pop(self.ov_list.item(row).data(Qt.UserRole), None)
        self._refresh_override_list()
        self._update_preview()

    def _refresh_override_list(self) -> None:
        self.ov_list.clear()
        for ch, ov in self._overrides.items():
            entry = self.manager.get_entry(str(ov.get("font", "")))
            label = entry.display_name if entry else str(ov.get("font", "?"))
            shown = ch if ch.strip() else repr(ch)
            item = QListWidgetItem(trf('「{v0}」→ {v1} ×{v2:g}', v0=shown, v1=label, v2=ov.get('scale', 1.0)))
            item.setData(Qt.UserRole, ch)
            self.ov_list.addItem(item)
        self.ov_del_btn.setEnabled(self.ov_list.currentRow() >= 0)

    def _append_font(self, name: str) -> None:
        entry = self.manager.get_entry(name)
        label = f"{entry.display_name}  [{entry.kind}]" if entry else name
        self.chain_list.addItem(label)
        item = self.chain_list.item(self.chain_list.count() - 1)
        item.setData(Qt.UserRole, name)
        self._set_item_weight(item, self._weights.get(name, 1.0))

    def _add_font(self) -> None:
        name = self.font_combo.currentData()
        if name:
            self._append_font(name)
            self._update_preview()

    def _remove_font(self) -> None:
        row = self.chain_list.currentRow()
        if row >= 0:
            self.chain_list.takeItem(row)
            self._update_preview()

    def _move_font(self, delta: int) -> None:
        row = self.chain_list.currentRow()
        new = row + delta
        if row < 0 or new < 0 or new >= self.chain_list.count():
            return
        item = self.chain_list.takeItem(row)
        self.chain_list.insertItem(new, item)
        self.chain_list.setCurrentRow(new)
        self._update_preview()

    # --------------------------------------------------------------- 预览
    def _current_spec(self) -> TextSpec:
        names = [self.chain_list.item(i).data(Qt.UserRole)
                 for i in range(self.chain_list.count())]
        return TextSpec(
            text=self.text_edit.toPlainText(),
            font_names=names,
            size=self.size_spin.value(),
            line_spacing=self.ls_spin.value(),
            char_spacing=self.cs_spin.value(),
            frame_width=self.fw_spin.value(),
            fixed_line_height=self.fixed_lh_spin.value(),
            frame_height=self.fh_spin.value(),
            flow_id=self._flow_id,
            flow_index=self._flow_index,
            direction=self.dir_combo.currentData(),
            word_space=self.ws_spin.value(),
            word_space_random=self.wsr_spin.value(),
            align=self.align_combo.currentData(),
            perturb=self.perturb_panel.params(),
            font_weights={n: self._weights.get(n, 1.0) for n in names},
            random_fonts=self.random_check.isChecked(),
            fallback_font="",
            font_seed=self._font_seed,
            char_overrides=dict(self._overrides),
        )

    def _update_preview(self) -> None:
        spec = self._current_spec()
        from ..fonts import resolve_fonts, render_text_strokes
        fonts = resolve_fonts(spec, self.manager)
        if not fonts:
            self.preview_label.setText(tr("未选择有效字体"))
            self.preview_label.setVisible(True)
            return
        if self.perturb_panel.isVisible() or spec.perturb.is_active():
            # 尺寸提示随字号更新
            self.perturb_panel.set_size_hint(spec.size)
        strokes, lay, pr = render_text_strokes(spec, fonts)
        from ..core.geometry import BBox
        box = BBox.from_points(p for s in strokes for p in s.points)
        if box.is_empty:
            self.preview_label.clear()
            self.preview_label.setVisible(False)
            return
        # 统计各字体承担的字数
        usage: dict[str, int] = {}
        for c in lay.chars:
            usage[c.font_name] = usage.get(c.font_name, 0) + 1
        parts = tr("，").join(trf('{v0} {v1}字', v0=k, v1=v) for k, v in usage.items())
        notes = []
        if pr is not None:
            notes.append(tr("含手写扰动"))
        if spec.random_fonts:
            notes.append(tr("字体按权重随机"))
        if spec.char_overrides:
            notes.append(trf('字符覆盖 {v0} 项', v0=len(spec.char_overrides)))
        missing = list(getattr(lay, "missing", []) or [])
        miss_line = ""
        if missing:
            miss_line = (tr("\n缺字未绘制：") + "".join(missing[:20])
                         + (trf(' 等 {v0} 个', v0=len(missing)) if len(missing) > 20 else ""))
        ov_line = ""
        if getattr(lay, "overflow_index", None) is not None:
            rem_count = len((lay.overflow_text or "").replace("\n", ""))
            ov_line = trf('\n超出框高截断：剩余 {v0} 字可串联至下一框', v0=rem_count)
        note_txt = trf('（{v0}）', v0=tr('，').join(notes)) if notes else ""
        self.preview_label.setText(
            trf('尺寸：{v0:.1f} × {v1:.1f} mm {v2}\n{v3} 行，{v4} 字\n字体使用：{v5}{v6}{v7}', v0=box.width, v1=box.height, v2=note_txt, v3=len(lay.lines), v4=len(lay.chars), v5=parts or '—', v6=miss_line, v7=ov_line)
        )
        self.preview_label.setVisible(True)

    def result_spec(self) -> TextSpec:
        return self._current_spec()
