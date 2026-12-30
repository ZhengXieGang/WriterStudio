"""手写扰动参数控件：文字三级扰动 + 线条手绘独立档位 + 预设 + 一键重摇。

可嵌入文本编辑对话框、富内容对话框，也可作为主窗口全局面板或独立弹窗使用。
通过 ``mode`` 按对象类型智能显隐：
    * ``"text"``   — 纯文本：隐藏不适用的「线条手绘」分组。
    * ``"vector"`` — 纯矢量：隐藏字符/行/基线分组，将「线条手绘」置顶并由顶部预设直接控制。
    * ``"all"``    — 混合内容（Markdown 表格/公式/含文字 PDF/TikZ 等）：全部显示，
                     并在「线条手绘」分组提供独立的「线条档位」，可不覆盖文字预设自由搭配。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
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
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)


from ..i18n import tr
from ..perturb.params import LINE_PRESETS, PRESETS, PerturbParams
from .icons import action_icon
from .style import (block_signals, fit_dialog_to_screen, localize_dialog_buttons,
                    set_role, unify_inputs)

_PRESET_ORDER = ["关闭", "轻微", "自然", "强烈", "自定义"]
_LINE_PRESET_ITEMS: tuple[tuple[str, str], ...] = (
    ("关闭", "关闭（直尺）"),
    ("轻微", "轻微"),
    ("自然", "自然"),
    ("强烈", "强烈"),
    ("自定义", "自定义"),
)
_LINE_FIELDS = frozenset(("line_wobble", "line_wobble_wavelength", "line_tremor"))
_TEXT_ONLY_FIELDS = frozenset((
    "size_sigma", "char_x_sigma", "char_y_sigma", "char_rot_sigma",
    "char_shear_sigma",
    "line_y_sigma", "line_start_sigma", "line_tilt_sigma",
    "char_spacing_sigma", "word_gap_em",
    "sine_amplitude", "sine_wavelength",
))
_VALID_MODES = frozenset(("text", "vector", "strokes", "all"))


class PerturbPanel(QWidget):
    """扰动参数编辑面板。参数变化时发出 :attr:`paramsChanged`。"""

    paramsChanged = Signal()
    reseedRequested = Signal()

    #: 用户连续调整控件时的防抖间隔(ms)：停顿后统一应用一次。
    #: 每个刻度都实时应用会让大文档整篇重排（选中越多越卡）。
    DEBOUNCE_MS = 80

    def __init__(self, params: Optional[PerturbParams] = None,
                 size_hint: float = 10.0, parent: Optional[QWidget] = None,
                 scrollable: bool = True, columns: int = 1,
                 vector_only: bool = False,
                 mode: Optional[str] = None) -> None:
        super().__init__(parent)
        self._params = (params or PerturbParams()).clone()
        self._size_hint = size_hint
        self._scrollable = bool(scrollable)
        self._columns = 2 if int(columns) >= 2 else 1
        if mode is None:
            self._mode = "vector" if vector_only else "all"
        else:
            self._mode = mode if mode in _VALID_MODES else "all"
        self._vector_only = self._mode == "vector"
        self._loading = False
        self._build_ui()
        # 参数改动防抖：spinbox 按住连点/拖动时每个刻度都会触发一次
        # 「快照 + 整篇重排 + 全场景同步」，大文档明显卡顿。停顿
        # DEBOUNCE_MS 后统一发一次 paramsChanged；flush() 可立即落盘。
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(self.DEBOUNCE_MS)
        self._debounce.timeout.connect(self.paramsChanged.emit)
        self._load(self._params)

    @property
    def mode(self) -> str:
        """当前面板展示模式：``'text'`` / ``'vector'`` / ``'all'``。"""
        return self._mode

    def flush(self) -> None:
        """立即发出挂起的参数改动（关闭窗口/导出前调用，避免丢最后一次调整）。"""
        if self._debounce.isActive():
            self._debounce.stop()
            self.paramsChanged.emit()

    def cancel_pending(self) -> None:
        """取消尚未发出的防抖改动（撤销/重做同步面板时调用，防止延迟反写）。"""
        if self._debounce.isActive():
            self._debounce.stop()

    def refresh_icons(self) -> None:
        """按当前主题前景色重建按钮图标（深色白 / 浅色黑）。"""
        button = getattr(self, "reseed_btn", None)
        if button is None:
            return
        ic = action_icon("reseed")
        button.setIcon(ic if ic is not None else QIcon())

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        # 顶部：启用一行；预设 + 重摇一行。挤一行时最小宽 ~324px，
        # 超过默认停靠宽 280px，整列会被强制撑宽、画布被挤出画面外
        top = QHBoxLayout()
        self.enable_check = QCheckBox(tr("启用手写扰动"))
        self.enable_check.toggled.connect(self._on_changed)
        top.addWidget(self.enable_check)
        top.addStretch(1)
        outer.addLayout(top)

        top2 = QHBoxLayout()
        top2.addWidget(QLabel(tr("预设:")))
        self.preset_combo = QComboBox()
        self.preset_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.preset_combo.setMinimumContentsLength(4)
        for name in _PRESET_ORDER:
            # 显示文字翻译，但 userData 保留内部预设键（PRESETS 的键是中文）
            self.preset_combo.addItem(tr(name), name)
        self.preset_combo.currentIndexChanged.connect(
            lambda _i: self._apply_preset(self.preset_combo.currentData()))
        top2.addWidget(self.preset_combo, 1)

        self.reseed_btn = QPushButton(tr("重新随机"))
        self.reseed_btn.setToolTip(tr("更换随机种子，在保持参数不变的情况下换个手写效果"))
        self.refresh_icons()
        self.reseed_btn.clicked.connect(self._on_reseed)
        top2.addWidget(self.reseed_btn)
        outer.addLayout(top2)

        seed_row = QHBoxLayout()
        seed_row.setSpacing(6)
        self.seed_label = QLabel(tr("随机种子:"))
        set_role(self.seed_label, "muted")
        self.seed_spin = QSpinBox()
        self.seed_spin.setRange(0, 2147483647)
        self.seed_spin.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.seed_spin.setToolTip(tr("手动指定或直接修改随机数种子（整数）"))
        self.seed_spin.valueChanged.connect(self._on_seed_changed)
        seed_row.addWidget(self.seed_label)
        seed_row.addWidget(self.seed_spin, 1)
        outer.addLayout(seed_row)

        # 总强度（一条滑杆统一放大/缩小所有扰动）——矢量线条也靠它调强弱
        inten_row = QHBoxLayout()
        inten_row.addWidget(QLabel(tr("总强度")))
        self.intensity_slider = QSlider(Qt.Horizontal)
        self.intensity_slider.setRange(0, 300)      # 0.00 ~ 3.00
        self.intensity_slider.setToolTip(
            tr("统一放大/缩小下面所有扰动量的总强度系数（1.0 = 标准）"))
        self.intensity_slider.valueChanged.connect(self._on_intensity_slider)
        self.intensity_spin = QDoubleSpinBox()
        self.intensity_spin.setRange(0.0, 10.0)
        self.intensity_spin.setSingleStep(0.05)
        self.intensity_spin.setDecimals(2)
        self.intensity_spin.setSuffix(" ×")
        self.intensity_spin.setMaximumWidth(104)
        self.intensity_spin.valueChanged.connect(self._on_intensity_spin)
        inten_row.addWidget(self.intensity_slider, 1)
        inten_row.addWidget(self.intensity_spin)
        outer.addLayout(inten_row)

        # 参数区（外层未自带滚动区时用无边框 QScrollArea，消除「框套框」）
        self._body = QWidget()
        self._spin: dict[str, QDoubleSpinBox] = {}

        self._g_char = QGroupBox(tr("字符级扰动"))
        f1 = QFormLayout(self._g_char)
        self._add(f1, "size_sigma", tr("字号抖动"), 0.0, 0.30, 0.005, tr(" 比例"), 3)
        self._add(f1, "char_x_sigma", tr("水平位移"), 0.0, 100.0, 0.1, " mm")
        self._add(f1, "char_y_sigma", tr("垂直位移"), 0.0, 100.0, 0.1, " mm")
        self._add(f1, "char_rot_sigma", tr("字符旋转"), 0.0, 20.0, 0.1, " °")
        self._add(f1, "char_shear_sigma", tr("体态斜切"), 0.0, 15.0, 0.1, " °")
        self._spin["char_shear_sigma"].setToolTip(
            tr("字符整体斜切（x 随 y 线性偏移），让同一字的体态/肩线各不相同；\n"
            "旋转保持正交，产生不了这种形态变化。"))

        self._g_line = QGroupBox(tr("行级扰动"))
        f2 = QFormLayout(self._g_line)
        self._add(f2, "line_y_sigma", tr("行基线抖动"), 0.0, 200.0, 0.1, " mm")
        self._add(f2, "line_start_sigma", tr("每行首字偏移"), 0.0, 200.0, 0.1, " mm")
        self._add(f2, "line_tilt_sigma", tr("行尾落差"), 0.0, 200.0, 0.1, " mm")
        self._spin["line_tilt_sigma"].setToolTip(
            tr("行尾相对行首的高度漂移——人写的每行都不水平，\n"
            "写一行就会往上飘或往下沉一点。"))
        self._add(f2, "char_spacing_sigma", tr("字距抖动"), 0.0, 100.0, 0.05, " mm")
        self._spin["char_spacing_sigma"].setToolTip(
            tr("字距沿行平滑起伏 + 逐字节奏（均值回归，不会越排越散）。\n"
            "逐字独立的小抖动由「字符级 → 水平位移」提供。"))
        self._add(f2, "word_gap_em", tr("词间距"), 0.0, 2.0, 0.02, " em", 2)
        self._spin["word_gap_em"].setToolTip(
            tr("词与词、标点之后额外留出的空隙（字号的倍数），\n"
            "词内字距自动聚拢——词内紧、词间松。0 = 关闭分组。"))

        # 基线起伏：行尺度的随机缓弧 + 中尺度游走（每行形状都不同、
        # 行尾不回到行首高度）。旧的固定周期正弦波一眼就是机器画的。
        self._g_sine = QGroupBox(tr("基线起伏"))
        f3 = QFormLayout(self._g_sine)
        self._add(f3, "sine_amplitude", tr("游走振幅"), 0.0, 100.0, 0.1, " mm")
        self._spin["sine_amplitude"].setToolTip(
            tr("基线游走的幅度：行整体在垂直方向的漂移量。\n"
            "每行独立随机生成，不是固定周期的波浪。"))
        self._add(f3, "sine_wavelength", tr("起伏尺度"), 1.0, 4000.0, 1.0, " mm")
        self._spin["sine_wavelength"].setToolTip(
            tr("行内起伏的空间尺度：越大越接近整行一道缓弧，\n"
            "越小则行内多几个缓和的起伏（仍非周期性波浪）。"))

        self._g_stroke = QGroupBox(tr("笔画级扰动"))
        f4 = QFormLayout(self._g_stroke)
        self._add(f4, "stroke_x_sigma", tr("笔画水平位移"), 0.0, 50.0, 0.01, " mm", 3)
        self._add(f4, "stroke_y_sigma", tr("笔画垂直位移"), 0.0, 50.0, 0.01, " mm", 3)
        self._add(f4, "stroke_theta_sigma", tr("笔画旋转"), 0.0, 30.0, 0.1, " °")
        self._add(f4, "stroke_stretch_sigma", tr("笔画伸缩"), 0.0, 0.50, 0.01, "", 3)
        self._add(f4, "stroke_trim_mm", tr("末端修剪"), 0.0, 10.0, 0.05, " mm")
        self._spin["stroke_stretch_sigma"].setToolTip(
            tr("单笔画沿自身走向随机伸缩，让笔画长短/舒展程度各不相同。"))
        self._spin["stroke_trim_mm"].setToolTip(
            tr("每条笔画两端各随机剪掉 0~该值，起收笔长短参差、更接近手写。"))

        # 线条手绘：只作用于图形线条（表格线/边框/矢量图/签名等），
        # 不作用于文字笔画——在混合对象上提供独立档位，不覆盖文字预设。
        self._g_wobble = QGroupBox(tr("线条手绘（表格 / 图形）"))
        self._g_wobble.setToolTip(tr("只作用于图形线条（表格线/边框/矢量图/签名等），"
                                     "不影响文字笔画。"))
        self._wobble_form = QFormLayout(self._g_wobble)
        self._wobble_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        self._wobble_form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self._line_preset_label = QLabel(tr("线条档位"))
        self.line_preset_combo = QComboBox()
        self.line_preset_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.line_preset_combo.setMinimumContentsLength(5)
        for key, label in _LINE_PRESET_ITEMS:
            self.line_preset_combo.addItem(tr(label), key)
        self.line_preset_combo.setToolTip(
            tr("独立调整表格线、边框与图形线条的手绘程度，不改变文字扰动参数。\n"
               "选「关闭（直尺）」可在保留文字手写感的同时保持表格线笔直。"))
        self.line_preset_combo.currentIndexChanged.connect(
            lambda _i: self._apply_line_preset(self.line_preset_combo.currentData()))
        self._wobble_form.addRow(self._line_preset_label, self.line_preset_combo)
        self._add(self._wobble_form, "line_wobble", tr("起伏振幅"), 0.0, 30.0, 0.01, " mm", 3)
        self._add(self._wobble_form, "line_wobble_wavelength", tr("起伏波长"), 0.5, 2000.0, 0.5, " mm")
        self._add(self._wobble_form, "line_tremor", tr("细微颤抖"), 0.0, 10.0, 0.01, " mm", 3)
        self._spin["line_wobble"].setToolTip(
            tr("整条线偏离理想位置的最大幅度：弓形（整条线微微弯向一侧）、\n"
            "分段换劲（长线一段一段地「瞄—画」）与多尺度噪声的合成；\n"
            "作用于 SVG/TikZ/表格线/边框等图形线条，不影响文字笔画。\n"
            "按绝对毫米给：手画 15mm 直线偏离弦线约 0.2~0.5mm，与字号无关，\n"
            "可在上方「线条档位」中独立切换，不会覆盖文字扰动预设。"))
        self._spin["line_wobble_wavelength"].setToolTip(
            tr("起伏的尺度：大值 = 长而缓的整体弯弧，小值 = 短而密的波纹；\n"
            "同时决定分段「换劲」的长度（约 0.55 倍）。"))
        self._spin["line_tremor"].setToolTip(
            tr("快写时的手部不稳（2~4mm 尺度的小幅波动）：中段运笔快处明显、\n"
            "两端慢处收敛，且成段忽强忽弱；只作用于图形线条。"))

        self._g_misc = QGroupBox(tr("笔锋与平滑"))
        f5 = QFormLayout(self._g_misc)
        self._add(f5, "flare_mm", tr("笔锋长度"), 0.0, 5.0, 0.1, " mm")
        self._add(f5, "smoothing", tr("笔画平滑"), 0.0, 1.0, 0.05, "", 2)
        self._spin["flare_mm"].setToolTip(
            tr("收笔沿出笔方向甩出渐细的尖、起笔斜切入笔，模拟毛笔出锋；\n"
            "0.8~1.5mm 适合 15~20mm 字。只需笔锋也生效（无需启用整体扰动）。"))
        self._spin["smoothing"].setToolTip(
            tr("对扰动后的笔画做邻点平均的轻微平滑，削弱折线毛刺。"))

        self._g_out = QGroupBox(tr("输出质量"))
        f7 = QFormLayout(self._g_out)
        self._add(f7, "simplify_mm", tr("抽稀容差"), 0.0, 2.0, 0.05, " mm")
        self._spin["simplify_mm"].setToolTip(
            tr("对扰动输出做 Douglas–Peucker 抽稀（与导出抽稀同类），\n"
            "减少微小线段让高速书写更顺滑；0=不抽稀。0.1~0.3 一般够用，\n"
            "过大会明显失真。"))

        self._all_groups = (
            self._g_char, self._g_line, self._g_sine, self._g_stroke,
            self._g_wobble, self._g_misc, self._g_out,
        )
        if self._columns == 2:
            cols = QHBoxLayout(self._body)
            cols.setContentsMargins(0, 0, 0, 0)
            cols.setSpacing(8)
            self._left_col = QVBoxLayout()
            self._right_col = QVBoxLayout()
            cols.addLayout(self._left_col, 1)
            cols.addLayout(self._right_col, 1)
            self._single_col = None
        else:
            self._single_col = QVBoxLayout(self._body)
            self._single_col.setContentsMargins(0, 0, 0, 0)
            self._left_col = None
            self._right_col = None

        self._apply_mode_layout()

        if self._scrollable:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setWidget(self._body)
            outer.addWidget(scroll, 1)
        else:
            outer.addWidget(self._body, 1)
        # 与机器控制面板同规格（用户要求各板块观感一致）：
        # 高度取全局 FIELD_HEIGHT、最小宽 80px、按钮最小高 30px
        unify_inputs(self, min_width=80, button_height=30)
        self.preset_combo.setMinimumWidth(60)

    def _clear_layout_items(self, lay: QVBoxLayout) -> None:
        """从列布局中移除所有项（仅解除排布，不销毁子控件）。"""
        while lay.count():
            lay.takeAt(0)

    def _apply_mode_layout(self) -> None:
        """按当前 ``mode`` 动态排布与显隐分组，保留所有控件状态。"""
        if self._mode == "text":
            left_groups = (self._g_char, self._g_stroke, self._g_misc)
            right_groups = (self._g_line, self._g_sine, self._g_out)
            single_groups = (
                self._g_char, self._g_line, self._g_sine,
                self._g_stroke, self._g_misc, self._g_out,
            )
            visible = set(single_groups)
            show_line_preset = False
        elif self._mode in ("vector", "strokes"):
            left_groups = (self._g_wobble, self._g_misc)
            right_groups = (self._g_stroke, self._g_out)
            single_groups = (
                self._g_wobble, self._g_stroke, self._g_misc, self._g_out,
            )
            visible = set(single_groups)
            # 纯矢量模式下顶部「预设」已直接控制线条，隐藏组内重复档位下拉；
            # strokes 混合模式（含字 PDF/公式/TikZ）保留独立「线条档位」以便字线分离调节。
            show_line_preset = self._mode == "strokes"
        else:
            left_groups = (self._g_char, self._g_wobble, self._g_stroke)
            right_groups = (self._g_line, self._g_sine, self._g_misc, self._g_out)
            single_groups = (
                self._g_char, self._g_line, self._g_sine,
                self._g_wobble, self._g_stroke, self._g_misc, self._g_out,
            )
            visible = set(self._all_groups)
            show_line_preset = True

        # 先更新「线条档位」第 0 行显隐并立即刷新表单几何，再把分组放进列布局，
        # 防止从 3 行模式切回 4 行模式时外层仍缓存旧高度导致控件重叠挤压
        if hasattr(self._wobble_form, "setRowVisible"):
            self._wobble_form.setRowVisible(0, show_line_preset)
        else:
            self._line_preset_label.setVisible(show_line_preset)
            self.line_preset_combo.setVisible(show_line_preset)
        self._wobble_form.invalidate()
        self._g_wobble.updateGeometry()

        if self._columns == 2:
            assert self._left_col is not None and self._right_col is not None
            self._clear_layout_items(self._left_col)
            self._clear_layout_items(self._right_col)
            for g in left_groups:
                self._left_col.addWidget(g)
            self._left_col.addStretch(1)
            for g in right_groups:
                self._right_col.addWidget(g)
            self._right_col.addStretch(1)
        else:
            assert self._single_col is not None
            self._clear_layout_items(self._single_col)
            for g in single_groups:
                self._single_col.addWidget(g)
            self._single_col.addStretch(1)

        for g in self._all_groups:
            is_vis = g in visible
            g.setVisible(is_vis)
            if is_vis:
                sp = g.sizePolicy()
                if sp.verticalPolicy() != QSizePolicy.Preferred:
                    sp.setVerticalPolicy(QSizePolicy.Preferred)
                    g.setSizePolicy(sp)
                if g.layout() is not None:
                    g.layout().invalidate()
                g.updateGeometry()

        # 逐级失效并激活布局，确保嵌入 QScrollArea 时高度立刻按新行数重算
        self._wobble_form.activate()
        if self._body.layout() is not None:
            self._body.layout().invalidate()
        self._body.updateGeometry()
        if self.layout() is not None:
            self.layout().invalidate()
        self.updateGeometry()
        parent = self.parentWidget()
        if parent is not None:
            if parent.layout() is not None:
                parent.layout().invalidate()
                parent.layout().activate()
            parent.updateGeometry()

    def _add(self, form: QFormLayout, field: str, label: str,
             lo: float, hi: float, step: float, suffix: str, decimals: int = 2) -> None:
        # 面板变宽时输入框跟着伸展，而不是挤在左侧一小块
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        # 窄停靠区（英文长标签 / 不同平台字体更宽）里整行换行，
        # 不撑出横向滚动条；正常宽度下不触发。
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        sp = QDoubleSpinBox()
        sp.setRange(lo, hi)
        sp.setSingleStep(step)
        sp.setSuffix(suffix)
        sp.setDecimals(decimals)
        sp.valueChanged.connect(self._on_changed)
        form.addRow(label, sp)
        self._spin[field] = sp

    # ------------------------------------------------------------- 数据同步
    def _sync_preset_combos(self, p: PerturbParams) -> None:
        """按当前参数与模式刷新顶部预设与线条档位下拉框显示。"""
        idx = self.preset_combo.findData(self._detect_preset(p))
        if idx >= 0:
            self.preset_combo.setCurrentIndex(idx)
        line_key = p.detect_line_preset() if p.enabled else "关闭"
        lidx = self.line_preset_combo.findData(line_key)
        if lidx >= 0:
            self.line_preset_combo.setCurrentIndex(lidx)

    @contextmanager
    def _suppress_loading(self):
        prev = self._loading
        self._loading = True
        try:
            yield
        finally:
            self._loading = prev

    def _load(self, p: PerturbParams) -> None:
        with self._suppress_loading():
            self.enable_check.setChecked(p.enabled)
            for field, sp in self._spin.items():
                sp.setValue(getattr(p, field))
            self.intensity_spin.setValue(p.intensity)
            self.intensity_slider.setValue(int(round(p.intensity * 100)))
            self.seed_spin.setValue(int(p.seed))
            self._sync_preset_combos(p)
        self._update_seed_label()
        self._update_enabled_state()

    def _on_intensity_slider(self, value: int) -> None:
        if self._loading:
            return
        with self._suppress_loading():
            self.intensity_spin.setValue(value / 100.0)
        self._on_changed()

    def _on_intensity_spin(self, value: float) -> None:
        if self._loading:
            return
        with self._suppress_loading():
            self.intensity_slider.setValue(int(round(value * 100)))
        self._on_changed()

    def _detect_preset(self, p: PerturbParams) -> str:
        """根据当前参数值与面板模式反查匹配的预设名，找不到则返回「自定义」。"""
        if not p.enabled:
            return "关闭"
        size = self._size_hint
        if self._mode == "text":
            check_fields = [f for f in self._spin if f not in _LINE_FIELDS]
        elif self._mode in ("vector", "strokes"):
            check_fields = [f for f in self._spin if f not in _TEXT_ONLY_FIELDS]
        else:
            check_fields = list(self._spin)
        for name in ("轻微", "自然", "强烈"):
            factory = PRESETS.get(name)
            if factory is None:
                continue
            ref = factory(size)
            if all(abs(getattr(p, f) - getattr(ref, f)) < 1e-6
                   for f in check_fields):
                return name
        return "自定义"

    def _collect(self) -> PerturbParams:
        p = self._params.clone()
        p.enabled = self.enable_check.isChecked()
        for field, sp in self._spin.items():
            setattr(p, field, sp.value())
        p.intensity = self.intensity_spin.value()
        p.seed = int(self.seed_spin.value())
        return p

    def _on_seed_changed(self, value: int) -> None:
        if self._loading:
            return
        self._params.seed = int(value)
        self._debounce.start()

    def _on_changed(self, *args) -> None:
        if self._loading:
            return
        self._params = self._collect()
        # 手动改动参数后同步刷新顶部预设与线条档位显示
        with self._suppress_loading():
            self._sync_preset_combos(self._params)
        self._update_enabled_state()
        self._debounce.start()      # 防抖：停顿后统一应用（flush 可立即落盘）

    def _apply_preset(self, name: str) -> None:
        if self._loading or name == "自定义":
            return
        factory = PRESETS.get(name)
        old_seed = self._params.seed
        if factory is None:
            self._params = PerturbParams(seed=old_seed)
            self._params.enabled = False
        else:
            self._params = factory(self._size_hint)
            self._params.seed = old_seed   # 保留当前种子，避免预设切换后效果跳变
        self._load(self._params)
        self.paramsChanged.emit()

    def _apply_line_preset(self, name: str) -> None:
        """仅更新图形/表格线条手绘档位，不改动文字扰动参数。"""
        if self._loading or name == "自定义" or name not in LINE_PRESETS:
            return
        self._params = self._collect()
        self._params.apply_line_preset(name)
        # 未启用扰动时直接选非关闭的线条档位：自动开启总开关，实现「仅线条手绘」
        if name != "关闭" and not self._params.enabled:
            self._params.enabled = True
        self._load(self._params)
        self.paramsChanged.emit()

    def _on_reseed(self) -> None:
        self._params = self._collect()
        self._params.seed = (self._params.seed * 1103515245 + 12345) % (2 ** 31)
        self._load(self._params)
        self._update_seed_label()
        self.reseedRequested.emit()
        self.paramsChanged.emit()

    def _update_enabled_state(self) -> None:
        active = self.enable_check.isChecked()
        for field, sp in self._spin.items():
            # 笔锋是独立修饰，不依赖「启用手写扰动」总开关
            sp.setEnabled(active or field == "flare_mm")
        self.intensity_slider.setEnabled(active)
        self.intensity_spin.setEnabled(active)

    def _update_seed_label(self) -> None:
        with block_signals(self.seed_spin):
            self.seed_spin.setValue(int(self._params.seed))

    # --------------------------------------------------------------- 接口
    def params(self) -> PerturbParams:
        return self._collect()

    def set_size_hint(self, size_mm: float) -> None:
        self._size_hint = size_mm
        # 字号提示更新后重算预设反查显示，避免切换对象时错显为「自定义」
        with self._suppress_loading():
            self._sync_preset_combos(self._params)

    def set_mode(self, mode: str) -> None:
        """动态切换面板展示模式（``'text'`` / ``'vector'`` / ``'all'``）。"""
        target = mode if mode in _VALID_MODES else "all"
        if target == self._mode:
            return
        self._mode = target
        self._vector_only = target == "vector"
        self._apply_mode_layout()
        with self._suppress_loading():
            self._sync_preset_combos(self._params)

    def set_params(self, p: PerturbParams) -> None:
        # 切换对象前先取消未触发的防抖定时回调，避免把上一对象的参数写回新对象
        self.cancel_pending()
        self._params = p.clone()
        self._load(self._params)


class PerturbDialog(QDialog):
    """独立的扰动参数对话框（用于矢量/富内容/静态对象，非纯文本）。"""

    def __init__(self, params: PerturbParams, title: str | None = None,
                 size_hint: float = 10.0, parent: Optional[QWidget] = None,
                 vector_only: bool = False,
                 mode: Optional[str] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr(title) if title else tr("手写扰动"))
        root = QVBoxLayout(self)
        self.panel = PerturbPanel(params=params, size_hint=size_hint,
                                  columns=2, vector_only=vector_only, mode=mode)
        root.addWidget(self.panel, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        localize_dialog_buttons(self)
        fit_dialog_to_screen(self, 680, 560)

    def result_params(self) -> PerturbParams:
        return self.panel.params()
