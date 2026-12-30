"""机器控制面板：连接、Jog、状态、写字起点、G-code 生成与发送。

面板通过信号与主窗口交互（生成/导出由主窗口提供文档访问）。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)


from ..i18n import tr, trf
from ..machine.checkpoint import (
    JobCheckpoint,
    clear_checkpoint,
    load_checkpoint,
    save_checkpoint,
)
from ..machine.config import (
    PEN_LASER,
    PEN_M3M5,
    PEN_SERVO_ANGLE,
    PEN_Z,
    PEN_MODES,
    GCodeConfig,
    page_to_machine,
)
from ..machine.gcode_gen import format_duration
from ..machine.serial_link import GrblLink, LinkEvent, State, list_ports
from ..machine.start_point import MODE_CANVAS, MODE_REGISTERED, StartPoint
from ..settings import PARAM_MODE_FILE, PARAM_MODE_LAST
from .icons import action_icon
from .style import (FIELD_HEIGHT, MarqueeLabel, block_signals, set_role,
                    spin, unify_inputs)

_BAUD_RATES = [115200, 250000, 57600, 38400, 19200, 9600]


def jog_axis_delta(
    screen_dx: float,
    screen_dy: float,
    *,
    swap_xy: bool = False,
    invert_x: bool = False,
    invert_y: bool = False,
) -> tuple[float, float]:
    """把画布视觉方向增量（右=+X，上=+Y）按当前轴设置换算为机器坐标增量。

    复用 ``page_to_machine`` 线性部分（原点差分），保证手动点动方向与画布
    机械原点 X/Y 轴箭头以及实际 G-code 书写方向完全一致。
    """
    x0, y0 = page_to_machine((0.0, 0.0), 0.0, swap_xy, invert_x, invert_y)
    x1, y1 = page_to_machine((screen_dx, screen_dy), 0.0, swap_xy, invert_x, invert_y)
    return (x1 - x0, y1 - y0)


def _format_axis_tag(mdx: float, mdy: float) -> str:
    """把单位机器方向增量格式化为简短轴标签（如 ``X+`` / ``Y−``）。"""
    if abs(mdx) >= abs(mdy):
        return "X+" if mdx >= 0 else "X−"
    return "Y+" if mdy >= 0 else "Y−"


class _AdaptiveStackedWidget(QStackedWidget):
    """按当前激活页计算高度的堆叠容器。

    标准 ``QStackedWidget`` 的 ``sizeHint`` 取所有子页的最大高度，导致切到矮卡片
    （如「坐标轴」）时滚动区下方仍拖出最高卡片（「抬落笔」）的空白区域。
    这里仅以当前可见页的尺寸为准，并在切页时刷新布局几何。
    """

    def sizeHint(self) -> QSize:
        cur = self.currentWidget()
        return cur.sizeHint() if cur is not None else super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        cur = self.currentWidget()
        return cur.minimumSizeHint() if cur is not None else super().minimumSizeHint()

    def setCurrentIndex(self, index: int) -> None:
        super().setCurrentIndex(index)
        self.updateGeometry()


class MachinePanel(QWidget):
    """GRBL 机器控制面板。"""

    generateRequested = Signal()      # 请求生成 G-code 预览
    openGcodeRequested = Signal()     # 请求打开/编辑 .gcode 文件
    sendRequested = Signal()          # 请求发送当前文档
    exportRequested = Signal()        # 请求导出 G-code 文件
    paramLoadModeChanged = Signal(str)    # 参数读取策略变更（last_used / from_file）
    loadFileParamsRequested = Signal()    # 手动点击「从当前文件载入参数」
    statusUpdated = Signal(object)    # 机器状态更新（MachineStatus）
    profileDetected = Signal(object)  # 连接探测到固件能力档案（MachineProfile）
    # -- 写字起点（起点 = 画布标记，三者共享同一位置）--
    readPenAsStartRequested = Signal()     # 读取当前笔位并作为起点
    registerPenRequested = Signal()        # 以当前笔位校准标记（标记不动）
    markStartPickRequested = Signal(bool)  # 手动标记起点（画布拾取开始/取消）
    removeStartMarkerRequested = Signal()  # 移除已设置的手动起点标记
    movePenRequested = Signal()            # 把笔头移动到标记起点
    startPointChanged = Signal()           # 写字起点（标记/校准）发生变化
    startPointEdited = Signal()            # 用户手动输入写字起点
    axisOptionsChanged = Signal()          # 坐标轴对调/反转发生变化
    # 串口读线程 → GUI 线程的事件桥：link 回调发生在后台线程，
    # Qt 控件只能在本信号（自动排队连接）的槽里安全操作
    linkEventReceived = Signal(object)

    #: 「落笔停留」安全超时上限（毫秒）：下压保持至手动点「抬笔」，超限自动抬回防忘抬
    PEN_DWELL_SAFETY_MS = 60_000
    #: 激光预览模式下的安全出光上限（毫秒）：防止定点持续出光造成灼痕或安全风险
    PEN_LASER_SAFETY_MS = 5_000
    #: 向后兼容别名（单测与外部调用可通过覆写此属性缩短默认超时）
    PEN_TEST_HOLD_MS = PEN_DWELL_SAFETY_MS

    def __init__(self, link: Optional[GrblLink] = None,
                 parent: Optional[QWidget] = None,
                 checkpoint_path: Optional[Path] = None,
                 persist_checkpoint: bool = True,
                 settings=None) -> None:
        super().__init__(parent)
        self._settings = settings
        self.linkEventReceived.connect(self._on_event)
        self.link = link or GrblLink(on_event=self._on_link_event_bg)
        self.config = GCodeConfig()
        self.start_point = StartPoint()
        self._machine_pos: Optional[tuple[float, float, float]] = None
        self._job_started: Optional[float] = None
        self._pause_started: Optional[float] = None
        self._paused_total: float = 0.0
        self._pen_test_cfg: Optional[GCodeConfig] = None
        self._pen_dwell_active: bool = False
        self._last_pen_mode: str = self.config.pen_mode
        self._applying_config: bool = False
        self._checkpoint_path: Optional[Path] = checkpoint_path
        self._persist_checkpoint: bool = bool(persist_checkpoint)
        self._saved_checkpoint: Optional[JobCheckpoint] = None
        self._pen_test_timer = QTimer(self)
        self._pen_test_timer.setSingleShot(True)
        self._pen_test_timer.timeout.connect(self._on_pen_test_timeout)
        self._build_ui()
        self._ui_timer = QTimer(self)
        self._ui_timer.timeout.connect(self._tick_progress)
        self._ui_timer.start(150)
        self._refresh_ports()
        self._load_saved_checkpoint()
        self._on_state(State.DISCONNECTED)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        # 三段式布局：
        # 1) 顶部固定「控制 / 参数」分段切换，把高频操作与低频硬件配置分离；
        # 2) 中间唯一滚动区，按激活页自适应高度（避免 1600px+ 长卷）；
        # 3) 底部常驻作业栏（预览/导出/发送/暂停/中止），随时可一键紧急中止。
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        # ---- 顶部分段切换 ----
        seg_wrap = QWidget()
        seg_row = QHBoxLayout(seg_wrap)
        seg_row.setContentsMargins(4, 4, 4, 2)
        seg_row.setSpacing(4)
        self._tab_group = QButtonGroup(self)
        self._tab_group.setExclusive(True)
        self._tab_control_btn = QPushButton(tr("控制"))
        self._tab_config_btn = QPushButton(tr("参数"))
        for idx, b in enumerate((self._tab_control_btn, self._tab_config_btn)):
            b.setCheckable(True)
            b.setProperty("wsSegment", True)
            self._tab_group.addButton(b, idx)
            seg_row.addWidget(b, 1)
        self._tab_control_btn.setChecked(True)
        self._tab_group.idClicked.connect(self._switch_tab)
        outer.addWidget(seg_wrap)

        # ---- 顶部固定二级卡片标签栏（位于 QScrollArea 外，切换卡片不随内容滚走） ----
        def _make_card_bar(labels: list[str], on_click):
            bar = QWidget()
            lay = QHBoxLayout(bar)
            lay.setContentsMargins(4, 0, 4, 2)
            lay.setSpacing(3)
            grp = QButtonGroup(self)
            grp.setExclusive(True)
            btns: list[QPushButton] = []
            for idx, txt in enumerate(labels):
                b = QPushButton(txt)
                b.setCheckable(True)
                b.setProperty("wsSegment", True)
                grp.addButton(b, idx)
                lay.addWidget(b, 1)
                btns.append(b)
            btns[0].setChecked(True)
            grp.idClicked.connect(on_click)
            return bar, grp, btns

        self._ctrl_card_bar, self._ctrl_card_group, self._ctrl_card_btns = (
            _make_card_bar(
                [tr("连接 / 状态"), tr("手动移动"), tr("起点校准")],
                self.switch_control_card,
            )
        )
        self._cfg_card_bar, self._cfg_card_group, self._cfg_card_btns = (
            _make_card_bar(
                [tr("抬落笔"), tr("坐标轴"), tr("书写"), tr("读取"), tr("笔寿命")],
                self.switch_config_card,
            )
        )
        outer.addWidget(self._ctrl_card_bar)
        outer.addWidget(self._cfg_card_bar)

        # ---- 中间单滚动区 ----
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(4, 2, 4, 4)
        body_lay.setSpacing(6)

        self._page_control = QWidget()
        ctrl_root = QVBoxLayout(self._page_control)
        ctrl_root.setContentsMargins(0, 0, 0, 0)
        ctrl_root.setSpacing(6)
        self._ctrl_stack = _AdaptiveStackedWidget()
        ctrl_root.addWidget(self._ctrl_stack)

        self._page_config = QWidget()
        cfg_root = QVBoxLayout(self._page_config)
        cfg_root.setContentsMargins(0, 0, 0, 0)
        cfg_root.setSpacing(6)
        self._cfg_stack = _AdaptiveStackedWidget()
        cfg_root.addWidget(self._cfg_stack)

        body_lay.addWidget(self._page_control)
        body_lay.addWidget(self._page_config)
        body_lay.addStretch(1)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        # ======================== 控制页（高频操作：3 张分页卡片） ========================
        # 卡片 0：连接 + 状态合并一页，方便连接后直接看实时位置与固件参数
        ctrl_card_conn = QWidget()
        ctrl_conn_lay = QVBoxLayout(ctrl_card_conn)
        ctrl_conn_lay.setContentsMargins(0, 0, 0, 0)
        ctrl_conn_lay.setSpacing(6)

        # ---- 连接 ----
        conn = QGroupBox(tr("连接"))
        cf = QFormLayout(conn)
        row = QHBoxLayout()
        row.setSpacing(4)
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(80)
        self.port_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.port_combo.setMinimumContentsLength(6)
        refresh = QPushButton()
        refresh.setToolTip(tr("刷新串口"))
        refresh.clicked.connect(self._refresh_ports)
        self._refresh_btn = refresh
        self._style_refresh_button()
        row.addWidget(self.port_combo, 1)
        row.addWidget(refresh, 0)
        cf.addRow(tr("串口"), row)

        self.baud_combo = QComboBox()
        for b in _BAUD_RATES:
            self.baud_combo.addItem(str(b))
        self.baud_combo.setCurrentText("115200")
        cf.addRow(tr("波特率"), self.baud_combo)

        # DTR/RTS：ESP32 板载串口芯片会把它们接到复位/Boot 脚，
        # 打开串口即复位固件；连不上时试着取消勾选。
        lines_row = QHBoxLayout()
        self.dtr_check = QCheckBox("DTR")
        self.dtr_check.setChecked(True)
        self.rts_check = QCheckBox("RTS")
        self.rts_check.setChecked(True)
        self.dtr_check.setToolTip(tr("连接后保持 DTR 电平；ESP32 板连上即复位时取消勾选"))
        self.rts_check.setToolTip(tr("连接后保持 RTS 电平；ESP32 板连上即复位时取消勾选"))
        lines_row.addWidget(self.dtr_check)
        lines_row.addWidget(self.rts_check)
        lines_row.addStretch(1)
        cf.addRow(tr("串口电平"), lines_row)

        # 连接为主按钮独占一行，回零/解锁两列并排：避免三按钮在英文宽字体下
        # 撑出横向滚动条，同时主操作更醒目。
        self.connect_btn = QPushButton(tr("连接"))
        self.connect_btn.clicked.connect(self._toggle_connect)
        cf.addRow(self.connect_btn)
        btns = QHBoxLayout()
        self.home_btn = QPushButton(tr("回零"))
        self.home_btn.clicked.connect(self._home)
        self.unlock_btn = QPushButton(tr("解锁"))
        self.unlock_btn.clicked.connect(lambda: self._guarded(self.link.unlock))
        btns.addWidget(self.home_btn)
        btns.addWidget(self.unlock_btn)
        cf.addRow(btns)
        ctrl_conn_lay.addWidget(conn)

        # ---- 状态 ----
        st = QGroupBox(tr("状态"))
        sf = QFormLayout(st)
        # 状态卡片全部使用单行跑马灯标签：平时单行省略不换行、不撑宽面板；
        # 鼠标移到该项（左侧标题或右侧数值）时自动横向平滑滚动展示全文。
        self.state_label = MarqueeLabel(tr("未连接"))
        self.pos_label = MarqueeLabel(tr("—"))
        self.feed_label = MarqueeLabel(tr("—"))
        self.fw_label = MarqueeLabel(tr("—"))
        self.fw_label.setToolTip(
            tr("连接后自动读取固件设置（$$）得到的参数快照：\n"
            "加速度/速率上限用于书写耗时估算；只读取，不修改。"))
        for title, field in (
            (tr("状态"), self.state_label),
            (tr("机械坐标"), self.pos_label),
            (tr("进给/转速"), self.feed_label),
            (tr("固件参数"), self.fw_label),
        ):
            lbl = QLabel(title)
            field.attach_buddy(lbl)
            sf.addRow(lbl, field)
        ctrl_conn_lay.addWidget(st)
        self._ctrl_stack.addWidget(ctrl_card_conn)

        # ---- 卡片 1：Jog（手动移动 + 落笔停留/抬笔） ----
        jog = QGroupBox(tr("手动控制 (Jog)"))
        jogv = QVBoxLayout(jog)
        # 步长/速度各占一行（竖排），避免和方向键挤在一行而撑宽整个面板
        jf = QFormLayout()
        jf.setContentsMargins(0, 0, 0, 0)
        self.jog_step = QDoubleSpinBox()
        self.jog_step.setRange(0.1, 100.0)
        self.jog_step.setValue(10.0)
        self.jog_step.setSuffix(" mm")
        self.jog_feed = QSpinBox()
        self.jog_feed.setRange(10, 20000)
        self.jog_feed.setValue(2500)        # 默认 2500 mm/min
        self.jog_feed.setSuffix(" mm/min")
        self.jog_feed.setToolTip(tr("点动速度（mm/min）"))
        jf.addRow(tr("步长"), self.jog_step)
        jf.addRow(tr("速度"), self.jog_feed)
        jog_fields = QWidget(jog)
        jog_fields.setLayout(jf)
        jog_fields.setSizePolicy(QSizePolicy.Policy.Preferred,
                                 QSizePolicy.Policy.Fixed)
        jogv.addWidget(jog_fields)

        pad = QGridLayout()
        pad.setContentsMargins(0, 0, 0, 0)
        self._jog_buttons: list[QPushButton] = []
        self._jog_entries: list[tuple[QPushButton, str, str, float, float]] = []

        def mk(arrow: str, dir_name: str, sdx: float, sdy: float) -> QPushButton:
            b = QPushButton(arrow)
            b.setSizePolicy(QSizePolicy.Policy.Expanding,
                            QSizePolicy.Policy.Fixed)
            b.clicked.connect(lambda _checked=False, x=sdx, y=sdy: self._jog_screen(x, y))
            self._jog_buttons.append(b)
            self._jog_entries.append((b, arrow, dir_name, sdx, sdy))
            return b

        pad.addWidget(mk("↑", tr("上方"), 0.0, 1.0), 0, 1)
        pad.addWidget(mk("←", tr("左侧"), -1.0, 0.0), 1, 0)
        pad.addWidget(mk("→", tr("右侧"), 1.0, 0.0), 1, 2)
        pad.addWidget(mk("↓", tr("下方"), 0.0, -1.0), 2, 1)
        for c in range(3):
            pad.setColumnStretch(c, 1)
        jog_pad = QWidget(jog)
        jog_pad.setLayout(pad)
        jog_pad.setSizePolicy(QSizePolicy.Policy.Expanding,
                              QSizePolicy.Policy.Fixed)
        jog_pad.setFixedHeight(138)
        jogv.addWidget(jog_pad)
        # 落笔停留 / 抬笔按钮：归入手动控制区，下压保持以便标定笔尖高度与墨迹，
        # 手动点「抬笔」结束；内置安全上限防忘抬（点动/回零/断连前也会自动先抬笔）。
        pen_test_row = QHBoxLayout()
        self.pen_test_btn = QPushButton(tr("落笔停留"))
        self.pen_test_btn.setToolTip(
            tr("按当前参数下压笔头并保持停留，方便调整笔夹高度与观察落笔位置；\n"
            "完成后请手动点「抬笔」（60 秒无操作自动抬回；激光预览最长 5 秒）。"))
        self.pen_test_btn.clicked.connect(lambda: self.pen_test())
        self.pen_up_btn = QPushButton(tr("抬笔"))
        self.pen_up_btn.setToolTip(
            tr("按当前抬笔参数立即抬起笔头（并结束落笔停留）。"))
        self.pen_up_btn.clicked.connect(lambda: self.pen_up_now())
        pen_test_row.addWidget(self.pen_test_btn)
        pen_test_row.addWidget(self.pen_up_btn)
        jogv.addLayout(pen_test_row)
        jogv.addStretch(1)
        self._ctrl_stack.addWidget(jog)

        # ---- 卡片 2：写字起点 ----
        sp = QGroupBox(tr("写字起点"))
        spv = QVBoxLayout(sp)

        # 状态与坐标分开显示，坐标可直接修改。
        self.start_summary = MarqueeLabel(tr("未设置"))
        spv.addWidget(self.start_summary)

        start_coords = QHBoxLayout()
        start_coords.setContentsMargins(0, 0, 0, 0)
        start_coords.setSpacing(4)
        self.start_x_spin = QDoubleSpinBox()
        self.start_y_spin = QDoubleSpinBox()
        for label, field in (("X", self.start_x_spin), ("Y", self.start_y_spin)):
            field.setRange(-100000.0, 100000.0)
            field.setDecimals(2)
            field.setSingleStep(1.0)
            field.setSuffix(" mm")
            field.setToolTip(tr("机器坐标（mm）"))
            field.valueChanged.connect(self._on_start_coordinate_changed)
            start_coords.addWidget(QLabel(label))
            start_coords.addWidget(field, 1)
        spv.addLayout(start_coords)

        self.read_pos_start_btn = QPushButton(tr("读取当前笔位作为起点"))
        self.read_pos_start_btn.setMinimumHeight(26)
        self.read_pos_start_btn.setToolTip(
            tr("读取机器笔头当前坐标作为写字起点（需已连接）。\n"
            "会把红色标记移到笔位，并将「内容包围盒左下角」直接对齐到此处；\n"
            "若要把页面上特定参考点（如表格框角）对准笔位，请改用下方「以当前笔位校准标记」。"))
        self.read_pos_start_btn.clicked.connect(self.readPenAsStartRequested.emit)
        spv.addWidget(self.read_pos_start_btn)

        self.register_pen_btn = QPushButton(tr("以当前笔位校准标记"))
        self.register_pen_btn.setMinimumHeight(26)
        self.register_pen_btn.setToolTip(
            tr("标记不动，用笔来标定：先用「手动标记起点」把红色标记放到画布上\n"
            "任意参考点（如表格框角），再把笔移到纸上同一点并点此按钮。\n"
            "整页内容将相对该参考点原样落位，适合套打填表或机器原点与纸角不对齐时。"))
        self.register_pen_btn.clicked.connect(self.registerPenRequested.emit)
        spv.addWidget(self.register_pen_btn)

        self.mark_start_btn = QPushButton(tr("手动标记起点"))
        self.mark_start_btn.setMinimumHeight(26)
        self.mark_start_btn.setToolTip(
            tr("在画布上单击一点作为写字起点；之后也可直接拖动画布上的标记微调。\n"
            "已设置标记后，此按钮变为「移除手动标记点」。"))
        self.mark_start_btn.setCheckable(True)
        self.mark_start_btn.toggled.connect(self._on_mark_start_toggled)
        self.mark_start_btn.clicked.connect(self._on_mark_start_clicked)
        spv.addWidget(self.mark_start_btn)

        self.move_pen_btn = QPushButton(tr("移动到标记起点"))
        self.move_pen_btn.setToolTip(tr("抬笔后把笔头移动到标记的起点位置"))
        self.move_pen_btn.clicked.connect(self.movePenRequested.emit)
        spv.addWidget(self.move_pen_btn)
        self.auto_register_check = QCheckBox(tr("发送前自动校准笔位"))
        self.auto_register_check.setToolTip(
            tr("每次点击发送前自动读取实时笔位并校准到当前起点标记，无需手动点击「以当前笔位校准标记」。"))
        spv.addWidget(self.auto_register_check)
        self._ctrl_stack.addWidget(sp)

        # ======================== 参数页（低频配置：5 张分页卡片） ========================
        # ---- 参数读取模式 ----
        param_box = QGroupBox(tr("参数读取"))
        param_lay = QVBoxLayout(param_box)
        param_lay.setContentsMargins(6, 6, 6, 6)
        param_lay.setSpacing(4)
        self._param_mode_group = QButtonGroup(self)
        self.param_mode_last_radio = QRadioButton(tr("使用上次使用的参数"))
        self.param_mode_last_radio.setToolTip(
            tr("打开 .wsproj 项目文件时保留当前机器参数与写字起点，避免被不同文档的参数意外覆盖。"))
        self.param_mode_file_radio = QRadioButton(tr("从项目文件读取参数"))
        self.param_mode_file_radio.setToolTip(
            tr("打开 .wsproj 项目文件时自动恢复文件中保存的机器参数与写字起点。"))
        self.param_mode_last_radio.setChecked(True)
        self._param_mode_group.addButton(self.param_mode_last_radio, 0)
        self._param_mode_group.addButton(self.param_mode_file_radio, 1)
        self._param_mode_group.idToggled.connect(self._on_param_mode_toggled)
        param_lay.addWidget(self.param_mode_last_radio)
        param_lay.addWidget(self.param_mode_file_radio)
        self.load_file_params_btn = QPushButton(tr("从当前文件载入参数"))
        self.load_file_params_btn.setToolTip(
            tr("立即把当前打开的项目文件里保存的机器参数与起点应用到面板。"))
        self.load_file_params_btn.setEnabled(False)
        self.load_file_params_btn.clicked.connect(
            self.loadFileParamsRequested.emit)
        param_lay.addWidget(self.load_file_params_btn)

        # ---- 抬落笔设置 ----
        pen = QGroupBox(tr("抬落笔"))
        pf = QFormLayout(pen)
        self._pen_form = pf
        self.pen_mode = QComboBox()
        self.pen_mode.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.pen_mode.setMinimumContentsLength(6)
        for key, label in PEN_MODES.items():
            self.pen_mode.addItem(tr(label), key)
        self.pen_mode.currentIndexChanged.connect(self._on_pen_mode)
        pf.addRow(tr("方式"), self.pen_mode)
        # 步进 Z 轴（抬/落笔各走一段受控 Z 进给）。默认按弹簧回位笔架标定：
        # 落笔 Z 6mm、抬笔 Z 0mm（弹簧回位笔架释放位）；支持 0.1mm 精细标定。
        self.pen_down_z = spin(-10.0, 50.0, 6.0, " mm", 0.1)
        self.pen_down_z.setToolTip(tr("落笔 Z 位置：Z 轴笔控写到该高度即下压触纸"))
        self.pen_up_z = spin(-10.0, 50.0, 0.0, " mm", 0.1)
        self.pen_up_z.setToolTip(tr("抬笔 Z 位置：弹簧回位笔架填 0（释放位）"))
        self.pen_z_feed = spin(1.0, 20000.0, 12000.0, " mm/min", 100.0, 0)
        self.pen_z_feed.setToolTip(
            tr("Z 抬落笔速度：抬笔与落笔均以此进给升降。\n"
            "每笔两趟 Z 全行程是手写作业的最大固定开销——在固件 Z 速率上限"
            "（连接后自动探测显示在「固件参数」行）内尽量调高。"))
        pf.addRow(tr("落笔 Z"), self.pen_down_z)
        pf.addRow(tr("抬笔 Z"), self.pen_up_z)
        pf.addRow(tr("Z 速度"), self.pen_z_feed)
        # 收笔斜抬/入笔斜落：笔画两端边走边抬/落（手写的压力渐释动作），
        # 消除末端满压停留的墨点与起点重压墨坨。仅 Z 轴笔控生效。
        self.stroke_taper = spin(0.0, 5.0, 1.5, " mm", 0.25, 2)
        self.stroke_taper.setToolTip(
            tr("收笔斜抬：笔画最后这段长度内边走边抬笔（0=关闭）。\n"
            "消除「笔在笔画末端满压停留」留下的墨点，收笔更自然。\n"
            "建议 1~2mm；仅 Z 轴笔控生效，斜率受「Z 速度/书写速度」约束。"))
        self.entry_taper = spin(0.0, 5.0, 0.5, " mm", 0.25, 2)
        self.entry_taper.setToolTip(
            tr("入笔斜落：笔画开头这段长度内边走边落笔（0=关闭）。\n"
            "消除起笔重压墨坨，起笔更自然；建议 0.5~1mm。仅 Z 轴笔控生效。"))
        pf.addRow(tr("收笔斜抬"), self.stroke_taper)
        pf.addRow(tr("入笔斜落"), self.entry_taper)
        # 动态笔压：仅 Z 轴笔控生效，根据 TTF 单线字逐点粗细调整下压深度
        self.pressure_check = QCheckBox(tr("按笔画粗细调 Z 压"))
        self.pressure_check.setToolTip(
            tr("启用后，携带笔宽信息的单线字体会在落笔 Z 基础上按粗细额外下压。\n"
               "兼容弹簧笔架（正向下压）与传统 CNC（负向下压）；默认关闭。"))
        self.pressure_depth = spin(0.0, 3.0, 0.8, " mm", 0.1, 2)
        self.pressure_depth.setToolTip(
            tr("动态笔压最大额外下压深度（相对落笔 Z，安全上限 3.0 mm）。\n"
               "建议弹簧笔架首次真机测试从 0.3~0.6 mm 起步。"))
        self.pressure_depth.setEnabled(False)
        self.pressure_check.toggled.connect(self.pressure_depth.setEnabled)
        pf.addRow(tr("动态笔压"), self.pressure_check)
        pf.addRow(tr("额外下压"), self.pressure_depth)
        # 舵机角度（抬/落笔均发 M3 S<角度>）
        self.pen_s = QSpinBox()
        self.pen_s.setRange(0, 30000)
        self.pen_s.setValue(0)
        self.pen_s.setToolTip(tr("落笔角度 / M3 模式落笔 S 值"))
        pf.addRow(tr("落笔角度/S"), self.pen_s)
        self.pen_up_s = QSpinBox()
        self.pen_up_s.setRange(0, 30000)
        self.pen_up_s.setValue(50)
        self.pen_up_s.setToolTip(tr("抬笔角度"))
        pf.addRow(tr("抬笔角度"), self.pen_up_s)
        # 激光（M3 S 出光 / M5 关光）
        self.laser_power = QSpinBox()
        self.laser_power.setRange(0, 30000)
        self.laser_power.setValue(1000)
        self.laser_power.setToolTip(tr("出光功率（对应 $30 最大功率的 S 值）"))
        pf.addRow(tr("激光功率"), self.laser_power)
        self.laser_preview = QSpinBox()
        self.laser_preview.setRange(0, 30000)
        self.laser_preview.setValue(50)
        self.laser_preview.setToolTip(tr("预览/对位低功率"))
        pf.addRow(tr("激光预览功率"), self.laser_preview)
        self.pen_on_delay = spin(0.0, 5.0, 0.0, " s", 0.05)
        self.pen_off_delay = spin(0.0, 5.0, 0.0, " s", 0.05)
        self.pen_on_delay.setToolTip(tr("落笔后等待（G4），让笔完全落下再写字"))
        self.pen_off_delay.setToolTip(tr("抬笔前等待（G4），防止拖墨"))
        pf.addRow(tr("落笔后等待"), self.pen_on_delay)
        pf.addRow(tr("抬笔前等待"), self.pen_off_delay)
        self.draw_feed = spin(1.0, 20000.0, 4400.0, " mm/min", 50.0, 0)
        self.travel_feed = spin(1.0, 30000.0, 9000.0, " mm/min", 100.0, 0)
        self.draw_feed.setToolTip(
            tr("书写速度：短笔画受加速度限制，峰速有物理上限（连接后按固件\n"
            "加速度自动估算并在预览中提示）；设得再高只会平白增加每笔加减速。"))
        pf.addRow(tr("书写速度"), self.draw_feed)
        pf.addRow(tr("空程速度"), self.travel_feed)
        self.custom_start_edit = QLineEdit()
        self.custom_start_edit.setPlaceholderText(tr("如：M3 S0;G4 P0.5（分号分隔多条）"))
        self.custom_start_edit.setToolTip(
            tr("作业开始前发送的自定义指令。\n"
            "注意：不要包含 G92/G54 等坐标偏移指令——本软件按绝对机械坐标\n"
            "书写，偏移会让整个作业整体错位（发送前的自动清理也会被它作废）。"))
        self.custom_end_edit = QLineEdit()
        self.custom_end_edit.setPlaceholderText(tr("如：M5"))
        pf.addRow(tr("开始前代码"), self.custom_start_edit)
        pf.addRow(tr("结束后代码"), self.custom_end_edit)
        self.forbidden_cmds_edit = QLineEdit()
        self.forbidden_cmds_edit.setPlaceholderText(
            tr("如：M5, G28（逗号分隔，留空不启用）"))
        self.forbidden_cmds_edit.setToolTip(
            tr("导出与发送 G-code 时自动剔除命中的指令行（不含注释和参数数字）。\n"
               "适合厂商明确禁止输出 M5 / M3 / G28 等指令的机型。"))
        self.forbidden_cmds_edit.textChanged.connect(self._sync_forbidden_commands)
        pf.addRow(tr("禁用指令"), self.forbidden_cmds_edit)

        # ---- 坐标轴（对调/反转：适配机器原点朝向与导轨方向不同的机型）----
        ax = QGroupBox(tr("坐标轴"))
        axv = QVBoxLayout(ax)
        axv.setContentsMargins(6, 6, 6, 6)
        self.swap_xy_check = QCheckBox(tr("对调 X/Y 轴"))
        self.swap_xy_check.setToolTip(
            tr("交换 X 与 Y 轴：适合机器横放在纸左侧、笔沿纸的短边移动的装机方式。\n"
            "机械原点仍在纸张左上角，只是 X 轴改为沿纸边向下、Y 轴沿顶边向右。"))
        self.swap_xy_check.toggled.connect(self._on_axis_changed)
        axv.addWidget(self.swap_xy_check)
        self.invert_x_check = QCheckBox(tr("反转 X 轴"))
        self.invert_x_check.setToolTip(tr("X 轴方向取反：原点在纸的右上角一侧的机型用"))
        self.invert_x_check.toggled.connect(self._on_axis_changed)
        self.invert_y_check = QCheckBox(tr("反转 Y 轴"))
        self.invert_y_check.setToolTip(tr("Y 轴方向取反：原点在纸的左下角一侧的机型用"))
        self.invert_y_check.toggled.connect(self._on_axis_changed)
        axv.addWidget(self.invert_x_check)
        axv.addWidget(self.invert_y_check)

        # ---- 书写选项 ----
        job_opts = QGroupBox(tr("书写选项"))
        jof = QVBoxLayout(job_opts)
        # 勾选项逐行竖排：避免不同平台字体密度下并排把窄停靠区撑出横向滚动条
        self.single_step_check = QCheckBox(tr("单步发送"))
        self.single_step_check.setToolTip(
            tr("一次只发一条命令，等机器回 ok 再发下一条。\n"
            "速度慢但最稳，适合调试机器或长内容。"))
        self.single_step_check.toggled.connect(self._on_single_step)
        self.return_start_check = QCheckBox(tr("完成后回起点"))
        self.return_start_check.setChecked(True)
        self.return_start_check.setToolTip(tr("写完后笔头回到 X0 Y0（写字起点）"))
        self.sleep_check = QCheckBox(tr("完成后休眠"))
        self.sleep_check.setToolTip(tr("写完让机器休眠（$SLP，需固件支持）"))
        jof.addWidget(self.single_step_check)
        jof.addWidget(self.return_start_check)
        jof.addWidget(self.sleep_check)
        job_form = QFormLayout()
        self.order_combo = QComboBox()
        self.order_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.order_combo.setMinimumContentsLength(6)
        self.order_combo.addItem(tr("阅读顺序（逐字/从上到下）"), "reading")
        self.order_combo.addItem(tr("最短空程（图形/签名）"), "shortest")
        self.order_combo.setToolTip(
            tr("阅读顺序：写完一个字/一组再写下一个，文字从左到右、从上到下，\n"
            "读起来自然（常规书写顺序）。\n"
            "最短空程：贪心最近邻，抬笔移动最少，但会打乱顺序，适合矢量图/签名。"))
        job_form.addRow(tr("书写顺序"), self.order_combo)
        self.simplify_spin = QDoubleSpinBox()
        self.simplify_spin.setRange(0.0, 1.0)
        self.simplify_spin.setSingleStep(0.05)
        self.simplify_spin.setValue(0.0)
        self.simplify_spin.setSuffix(" mm")
        self.simplify_spin.setToolTip(
            tr("按此容差合并笔画上的密集采样点（0=关闭）。\n"
            "书写速度快时线条发抖可试 0.1~0.3；0.5 以上会明显失真。"))
        job_form.addRow(tr("笔画抽稀"), self.simplify_spin)
        jof.addLayout(job_form)

        # ---- 笔寿命 ----
        life_box = QGroupBox(tr("笔寿命"))
        lf = QFormLayout(life_box)
        self.penlife_label = QLabel()
        self.penlife_label.setWordWrap(True)
        self.penlife_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.pen_limit = spin(0.0, 10000.0, 0.0, " m", 5.0, 1)
        self.pen_limit.setToolTip(tr("累计书写达到该长度时提醒更换/削笔；0 = 不提醒"))
        self.pen_limit.valueChanged.connect(self._save_penlife)
        self.pen_reset_btn = QPushButton(tr("清零"))
        self.pen_reset_btn.clicked.connect(self._reset_penlife)
        lf.addRow(self.penlife_label)
        lf.addRow(tr("提醒阈值"), self.pen_limit)
        lf.addRow(self.pen_reset_btn)

        # 参数页 5 张卡片按二级卡栏顺序入栈：抬落笔 / 坐标轴 / 书写 / 读取 / 笔寿命
        for card in (pen, ax, job_opts, param_box, life_box):
            self._cfg_stack.addWidget(card)

        # ======================== 底部常驻作业栏 ========================
        footer_sep = QFrame()
        footer_sep.setFrameShape(QFrame.Shape.HLine)
        footer_sep.setFrameShadow(QFrame.Shadow.Sunken)
        outer.addWidget(footer_sep)

        footer = QWidget()
        fl = QVBoxLayout(footer)
        fl.setContentsMargins(6, 4, 6, 6)
        fl.setSpacing(5)

        # 断点续写提示条（仅存在上次未完成作业时显示）
        self._checkpoint_bar = QWidget()
        cp_row = QHBoxLayout(self._checkpoint_bar)
        cp_row.setContentsMargins(0, 0, 0, 0)
        cp_row.setSpacing(4)
        self._resume_cp_btn = QPushButton(tr("继续上次进度"))
        set_role(self._resume_cp_btn, "primary")
        self._resume_cp_btn.setToolTip(
            tr("从上次暂停或意外中断的位置无缝续写（自动先抬笔、清偏移、回位再落笔）。"))
        self._resume_cp_btn.clicked.connect(self.resume_saved_checkpoint)
        self._clear_cp_btn = QPushButton("×")
        self._clear_cp_btn.setToolTip(tr("清除未完成断点记录"))
        self._clear_cp_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._clear_cp_btn.setFixedSize(FIELD_HEIGHT, FIELD_HEIGHT)
        self._clear_cp_btn.clicked.connect(self.discard_saved_checkpoint)
        cp_row.addWidget(self._resume_cp_btn, 1)
        cp_row.addWidget(self._clear_cp_btn, 0)
        self._checkpoint_bar.setVisible(False)
        fl.addWidget(self._checkpoint_bar)

        self.progress_label = QLabel(tr("—"))
        self.progress_label.setWordWrap(True)
        self.progress_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self.progress_label.setMaximumHeight(96)
        self.progress_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.progress_label.setToolTip(tr("—"))
        set_role(self.progress_label, "muted")
        fl.addWidget(self.progress_label)

        gen_row = QHBoxLayout()
        gen_row.setSpacing(4)
        self._gen_btn = QPushButton(tr("生成预览"))
        self._gen_btn.clicked.connect(self.generateRequested.emit)
        self._open_gcode_btn = QPushButton(tr("打开 G-code"))
        self._open_gcode_btn.setToolTip(tr("打开并编辑外部 .gcode / .nc 文件后发送到机器"))
        self._open_gcode_btn.clicked.connect(self.openGcodeRequested.emit)
        self._exp_btn = QPushButton(tr("导出 G-code…"))
        self._exp_btn.clicked.connect(self.exportRequested.emit)
        gen_row.addWidget(self._gen_btn)
        gen_row.addWidget(self._open_gcode_btn)
        gen_row.addWidget(self._exp_btn)
        fl.addLayout(gen_row)

        ctrl = QHBoxLayout()
        ctrl.setSpacing(4)
        self.send_btn = QPushButton(tr("发送"))
        self.send_btn.clicked.connect(self.sendRequested.emit)
        self.pause_btn = QPushButton(tr("暂停"))
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.abort_btn = QPushButton(tr("中止"))
        self.abort_btn.clicked.connect(self._abort)
        set_role(self.abort_btn, "danger")
        ctrl.addWidget(self.send_btn)
        ctrl.addWidget(self.pause_btn)
        ctrl.addWidget(self.abort_btn)
        fl.addLayout(ctrl)
        outer.addWidget(footer)

        # 默认显示控制页，隐藏参数页
        self._switch_tab(0)

        self._load_penlife()
        self._on_pen_mode()
        self._update_marker_button()
        self._update_start_summary()
        self._update_jog_buttons()
        self._normalize_field_sizes()
        # 窄停靠区（英文文案 / 不同平台字体更宽）里让表单行整体换行，
        # 而不是把内容撑出横向滚动条；300px 正常宽度下不会触发换行。
        for form in self.findChildren(QFormLayout):
            form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
            form.setRowWrapPolicy(QFormLayout.WrapLongRows)

    def _switch_tab(self, idx: int) -> None:
        """在「控制」与「参数」两页之间切换，并同步显隐对应二级卡片栏。"""
        is_ctrl = (idx == 0)
        self._page_control.setVisible(is_ctrl)
        self._page_config.setVisible(not is_ctrl)
        self._ctrl_card_bar.setVisible(is_ctrl)
        self._cfg_card_bar.setVisible(not is_ctrl)
        self._tab_control_btn.setChecked(is_ctrl)
        self._tab_config_btn.setChecked(not is_ctrl)

    def switch_control_card(self, idx: int) -> None:
        """切换「控制」页下的二级卡片（0=连接/状态，1=手动移动，2=起点校准）。"""
        n = self._ctrl_stack.count()
        if n <= 0:
            return
        idx = max(0, min(int(idx), n - 1))
        self._ctrl_stack.setCurrentIndex(idx)
        self._ctrl_card_btns[idx].setChecked(True)

    def switch_config_card(self, idx: int) -> None:
        """切换「参数」页下的二级卡片（0=抬落笔，1=坐标轴，2=书写，3=读取，4=笔寿命）。"""
        n = self._cfg_stack.count()
        if n <= 0:
            return
        idx = max(0, min(int(idx), n - 1))
        self._cfg_stack.setCurrentIndex(idx)
        self._cfg_card_btns[idx].setChecked(True)

    def _style_refresh_button(self) -> None:
        """串口刷新按钮：优先用 30×30 紧凑图标，无图标库时回退紧凑固定宽文字。

        绝对不能设为 QSizePolicy.Ignored，否则在 QHBoxLayout 里会被 stretch=1 的
        port_combo 推出父容器右边界裁切。
        """
        btn = self._refresh_btn
        ic = action_icon("rescan")
        btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if ic is not None:
            btn.setText("")
            btn.setIcon(ic)
            btn.setFixedSize(FIELD_HEIGHT, FIELD_HEIGHT)
        else:
            btn.setIcon(QIcon())
            txt = tr("刷新")
            btn.setText(txt)
            w = max(44, self.fontMetrics().horizontalAdvance(txt) + 18)
            btn.setFixedSize(w, FIELD_HEIGHT)

    def refresh_icons(self) -> None:
        """切换主题时按新前景色重建按钮图标（深色白 / 浅色黑）。"""
        if hasattr(self, "_refresh_btn"):
            self._style_refresh_button()

    def _normalize_field_sizes(self) -> None:
        """统一输入框/下拉框的宽高（连接/抬落笔/书写选项各组混排参差）。

        高度取全局 :data:`writerstudio.ui.style.FIELD_HEIGHT`；宽度最小
        88px 并允许横向扩展——表单行里的字段撑满同一列，视觉上等宽对齐。
        """
        unify_inputs(self, min_width=88, button_height=26)
        # 保持刷新按钮的紧凑固定尺寸，不被 unify_inputs 改宽
        self._style_refresh_button()
        # 同行均分并排按钮：macOS Aqua / Windows / Linux 原生样式默认给每个 QPushButton
        # 强加 75~95px 最小宽度地板，多按钮并排会把 300px 停靠区撑出横向滚动条。
        # 仅对「整行所有成员等宽均分」的按钮设 Ignored + 文案最小宽（绝不用于与
        # stretch=1 输入框混排的按钮，避免被推出右缘）。
        fm = self.fontMetrics()
        compact: list[tuple[QPushButton, tuple[str, ...]]] = [
            (self._tab_control_btn, (self._tab_control_btn.text(),)),
            (self._tab_config_btn, (self._tab_config_btn.text(),)),
            *((b, (b.text(),)) for b in self._ctrl_card_btns),
            *((b, (b.text(),)) for b in self._cfg_card_btns),
            (self.home_btn, (self.home_btn.text(),)),
            (self.unlock_btn, (self.unlock_btn.text(),)),
            (self.pen_test_btn, (self.pen_test_btn.text(),)),
            (self.pen_up_btn, (self.pen_up_btn.text(),)),
            (self._gen_btn, (self._gen_btn.text(),)),
            (self._open_gcode_btn, (self._open_gcode_btn.text(),)),
            (self._exp_btn, (self._exp_btn.text(),)),
            (self.send_btn, (self.send_btn.text(),)),
            (self.pause_btn, (tr("暂停"), tr("继续"))),
            (self.abort_btn, (self.abort_btn.text(),)),
            *((b, ("↑ X+", "↑ X−", "← Y−", "→ Y+")) for b in self._jog_buttons),
        ]
        for btn, labels in compact:
            vertical = (QSizePolicy.Policy.Expanding
                        if btn in self._jog_buttons
                        else QSizePolicy.Policy.Fixed)
            btn.setSizePolicy(QSizePolicy.Policy.Ignored,
                              vertical)
            pad = 8 if (btn in self._ctrl_card_btns or btn in self._cfg_card_btns) else 12
            min_w = max(fm.horizontalAdvance(t) for t in labels) + pad
            btn.setMinimumWidth(min_w)
        for btn in self._jog_buttons:
            btn.setFixedHeight(42)
        # 断点续写条的清除按钮保持紧凑正方形（不被 unify_inputs 改宽）
        self._clear_cp_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._clear_cp_btn.setFixedSize(FIELD_HEIGHT, FIELD_HEIGHT)

    # --------------------------------------------------------------- 端口
    def _refresh_ports(self) -> None:
        self.port_combo.clear()
        ports = list_ports()
        real = [(d, s) for d, s in ports if not d.startswith("/dev/ttyS")]
        if not real:
            self.port_combo.addItem(tr("（未发现串口）"), "")
            self.port_combo.setToolTip(tr("未发现串口；点「刷新」重新扫描"))
        else:
            self.port_combo.setToolTip("")
        for dev, desc in real:
            self.port_combo.addItem(trf('{v0} — {v1}', v0=dev, v1=desc), dev)

    # --------------------------------------------------------------- 连接
    def _toggle_connect(self) -> None:
        if self.link.connected:
            # 落笔停留期间断开串口前先自动抬笔，防止物理笔尖压死在纸上或激光常亮
            self.ensure_pen_up_if_dwelling()
            self.link.disconnect()
        else:
            port = self.port_combo.currentData()
            if not port:
                return
            baud = int(self.baud_combo.currentText())
            try:
                self.link.connect(port, baud,
                                  dtr=self.dtr_check.isChecked(),
                                  rts=self.rts_check.isChecked())
            except Exception as exc:
                msg = trf('连接失败：{v0}', v0=exc)
                self.state_label.setText(msg)
                self.set_progress(msg)

    def _on_state(self, st: State) -> None:
        names = {
            State.DISCONNECTED: tr("未连接"),
            State.CONNECTING: tr("连接中…"),
            State.IDLE: tr("空闲"),
            State.RUNNING: tr("运行中"),
            State.PAUSED: tr("已暂停"),
            State.ALARM: tr("报警"),
        }
        self.state_label.setText(names.get(st, st.value))
        self.connect_btn.setText(tr('断开') if st is not State.DISCONNECTED else tr('连接'))
        # 按钮状态与文案随真实状态同步：暂停中按钮高亮显示「继续」，
        # 空闲/断开/报警时禁用暂停按钮防止误触。
        if st is State.PAUSED:
            self.pause_btn.setText(tr("继续"))
            set_role(self.pause_btn, "primary")
            self.pause_btn.setEnabled(True)
            self.pause_btn.setToolTip(tr("从最后暂停的位置继续书写"))
            if self._job_started is not None and self._pause_started is None:
                self._pause_started = time.monotonic()
            self._update_paused_progress()
        elif st is State.RUNNING:
            self.pause_btn.setText(tr("暂停"))
            set_role(self.pause_btn, "")
            self.pause_btn.setEnabled(True)
            self.pause_btn.setToolTip(tr("抬笔暂停，稍后可从暂停位置继续"))
            if self._pause_started is not None:
                self._paused_total += max(0.0, time.monotonic() - self._pause_started)
                self._pause_started = None
            elif self._job_started is None:
                self._job_started = time.monotonic()
                self._paused_total = 0.0
        else:
            self.pause_btn.setText(tr("暂停"))
            set_role(self.pause_btn, "")
            self.pause_btn.setEnabled(False)
            self.pause_btn.setToolTip(tr("作业发送中可随时暂停并从断点继续"))
            if st in (State.DISCONNECTED, State.IDLE, State.ALARM):
                self._job_started = None
                self._pause_started = None
                self._paused_total = 0.0
        # 仅在断开/报警、或确实有作业在运行时才取消落笔停留；
        # 无作业时真机执行手动 G1 Z 落笔动作期间会短暂回报 <Run>，不得误杀安全定时器与防拖笔保护。
        if st in (State.DISCONNECTED, State.ALARM) or (
                st is State.RUNNING and self.link.job_active):
            self.cancel_pen_test()
        if st is State.DISCONNECTED:
            # 断开后旧坐标不再代表笔头位置，留着会让「读取当前笔位」
            # 拿到上一次连接的过期值；固件参数同理，未连接时不显示。
            self._machine_pos = None
            self.pos_label.setText(tr("—"))
            self.feed_label.setText(tr("—"))
            self.fw_label.setText(tr("—"))
        elif st is State.CONNECTING:
            self.fw_label.setText(tr("读取中…"))
        # 运行中禁止手动点动/回零/解锁，避免 send_line 插队冲垮流控；暂停态保留可微调
        manual_motion_ok = (st is not State.RUNNING)
        self.home_btn.setEnabled(manual_motion_ok)
        self.unlock_btn.setEnabled(manual_motion_ok)
        for btn in self._jog_buttons:
            btn.setEnabled(manual_motion_ok)
        self._refresh_checkpoint_bar()

    # ------------------------------------------------- 进度与笔寿命
    def _update_paused_progress(self) -> None:
        """暂停期间在进度栏清晰展示当前进度与最后暂停位置。"""
        acked, total = self.link.progress()
        draining = getattr(self.link, "is_draining_pause", False)
        if total > 0:
            pct = min(100.0, acked / total * 100.0)
            pt = self.link.pause_point
            if draining and pt is not None and pt[1] is not None:
                px, py = pt[1]
                self.set_progress(trf(
                    '已暂停（正在抬笔…）：{v0:.0f}%（{v1}/{v2} 行 · X {v3:.1f}, Y {v4:.1f}）',
                    v0=pct, v1=acked, v2=total, v3=px, v4=py))
            elif draining:
                self.set_progress(trf(
                    '已暂停（正在抬笔…）：{v0:.0f}%（{v1}/{v2} 行）',
                    v0=pct, v1=acked, v2=total))
            elif pt is not None and pt[1] is not None:
                px, py = pt[1]
                self.set_progress(trf(
                    '已暂停：{v0:.0f}%（{v1}/{v2} 行 · X {v3:.1f}, Y {v4:.1f}）',
                    v0=pct, v1=acked, v2=total, v3=px, v4=py))
            else:
                self.set_progress(trf(
                    '已暂停：{v0:.0f}%（{v1}/{v2} 行）',
                    v0=pct, v1=acked, v2=total))
        elif draining:
            self.set_progress(tr("正在抬笔暂停…"))
        else:
            self.set_progress(tr("已暂停（控制器保持中）"))

    def _tick_progress(self) -> None:
        """发送中每 0.5s 刷新：百分比 + 已用时间 + 预计剩余（暂停耗时不计入）。"""
        if self.link.state is State.PAUSED:
            self._update_paused_progress()
            return
        if self.link.state is not State.RUNNING:
            if self.link.state in (State.IDLE, State.DISCONNECTED, State.ALARM):
                self._job_started = None
                self._pause_started = None
                self._paused_total = 0.0
            return
        if self._job_started is None:
            self._job_started = time.monotonic()
            self._paused_total = 0.0
            return
        acked, total = self.link.progress()
        if total <= 0:
            return
        elapsed = max(0.0, time.monotonic() - self._job_started - self._paused_total)
        pct = acked / total * 100.0
        eta = elapsed / pct * (100.0 - pct) if pct > 0.5 else 0.0
        self.set_progress(
            trf('发送中：{v0:.0f}%（{v1}/{v2} 行）  已用 {v3}  预计还需 {v4}', v0=pct, v1=acked, v2=total, v3=format_duration(elapsed), v4=format_duration(eta)))

    # -- 笔寿命（累计落笔书写长度，QSettings 持久化）--
    _PEN_KEY = "machine/pen_draw_mm"
    _PEN_LIMIT_KEY = "machine/pen_limit_mm"

    def _pen_settings(self):
        if self._settings is not None:
            return self._settings
        return QSettings("writerstudio", "machine")

    def _pen_get(self, key: str, default: float = 0.0) -> float:
        s = self._pen_settings()
        if hasattr(s, "get_float"):
            return float(s.get_float(key, default))
        try:
            return float(s.value(key, default) or default)
        except (TypeError, ValueError):
            return default

    def _pen_set(self, key: str, value: float) -> None:
        s = self._pen_settings()
        if hasattr(s, "set"):
            s.set(key, float(value))
        else:
            s.setValue(key, float(value))

    def _load_penlife(self) -> None:
        # 优先读注入的 Settings；若首次为空且存在旧独立 QSettings 则单向迁移
        if self._settings is not None and self._settings.get(self._PEN_KEY, None) is None:
            legacy = QSettings("writerstudio", "machine")
            old_draw = legacy.value(self._PEN_KEY, None)
            old_lim = legacy.value(self._PEN_LIMIT_KEY, None)
            if old_draw is not None:
                try:
                    self._settings.set(self._PEN_KEY, float(old_draw))
                except (TypeError, ValueError):
                    pass
            if old_lim is not None and self._settings.get(self._PEN_LIMIT_KEY, None) is None:
                try:
                    self._settings.set(self._PEN_LIMIT_KEY, float(old_lim))
                except (TypeError, ValueError):
                    pass
        self._pen_draw = self._pen_get(self._PEN_KEY, 0.0)
        self.pen_limit.setValue(self._pen_get(self._PEN_LIMIT_KEY, 0.0))
        self._update_penlife_label()

    def add_draw_length(self, mm: float) -> None:
        """累加一次作业的落笔书写长度（发送作业时由主窗口调用）。"""
        self._pen_draw = getattr(self, "_pen_draw", 0.0) + max(0.0, mm)
        self._pen_set(self._PEN_KEY, self._pen_draw)
        self._update_penlife_label()

    def _save_penlife(self) -> None:
        self._pen_set(self._PEN_LIMIT_KEY, self.pen_limit.value())
        self._update_penlife_label()

    def _reset_penlife(self) -> None:
        self._pen_draw = 0.0
        self._pen_set(self._PEN_KEY, 0.0)
        self._update_penlife_label()

    def _update_penlife_label(self) -> None:
        draw_m = getattr(self, "_pen_draw", 0.0) / 1000.0
        limit = self.pen_limit.value()
        txt = trf('累计书写：{v0:.1f} m', v0=draw_m)
        if limit > 0 and draw_m >= limit:
            self.penlife_label.setText(trf('{v0}，已超过提醒阈值，建议更换/削笔！', v0=txt))
            set_role(self.penlife_label, "danger")
        else:
            self.penlife_label.setText(txt)
            set_role(self.penlife_label, "muted")

    def _on_link_event_bg(self, event: LinkEvent) -> None:
        """后台串口事件转发：拦截面板不消费的高频 sent/ok 事件，防止大作业信号风暴。"""
        if event.kind in ("sent", "ok"):
            return
        self.linkEventReceived.emit(event)

    def _on_event(self, e: LinkEvent) -> None:
        if e.kind == "state":
            try:
                self._on_state(State(e.text))
            except ValueError:
                pass
        elif e.kind == "status" and e.status is not None:
            st = e.status
            self._machine_pos = st.pos
            if st.pos:
                self.pos_label.setText(
                    f"X {st.pos[0]:.2f}  Y {st.pos[1]:.2f}  Z {st.pos[2]:.2f}")
            if st.feed is not None or st.speed is not None:
                self.feed_label.setText(
                    f"F {st.feed or 0:.0f} / S {st.speed or 0:.0f}")
            self.statusUpdated.emit(st)
        elif e.kind == "error":
            self.set_progress(f"{e.text}")
        elif e.kind == "alarm":
            self.set_progress(f"{e.text}")
        elif e.kind == "version":
            self.connect_btn.setToolTip(trf('固件：{v0}', v0=e.text))
        elif e.kind == "profile" and e.profile is not None:
            self._on_profile(e.profile)
        elif e.kind == "stale":
            self.state_label.setText(tr("无响应？"))
            self.set_progress(trf('{v0}（检查 USB/固件）', v0=e.text))
        elif e.kind == "checkpoint" and e.checkpoint is not None:
            self._save_checkpoint(e.checkpoint)
        elif e.kind == "checkpoint_cleared":
            self._clear_saved_checkpoint()
        elif e.kind == "job_done":
            self._clear_saved_checkpoint()
            self._job_started = None
            self._pause_started = None
            self._paused_total = 0.0
            self.pause_btn.setText(tr("暂停"))
            set_role(self.pause_btn, "")
            self.pause_btn.setEnabled(False)
            self.set_progress(tr("作业完成"))
            if self.sleep_check.isChecked():
                try:
                    self.link.sleep_now()
                except Exception:
                    pass
        elif e.kind == "blocked":
            self.set_progress(e.text)
        elif e.kind == "line" and "作业" in e.text:
            self.set_progress(e.text)

    # --------------------------------------------------------------- 断点续写
    def _load_saved_checkpoint(self) -> None:
        if not self._persist_checkpoint and self._checkpoint_path is None:
            self._saved_checkpoint = None
            self._refresh_checkpoint_bar()
            return
        self._saved_checkpoint = load_checkpoint(self._checkpoint_path)
        self._refresh_checkpoint_bar()

    def _save_checkpoint(self, cp: JobCheckpoint) -> None:
        self._saved_checkpoint = cp if cp.has_remaining else None
        if self._saved_checkpoint is not None and (
                self._persist_checkpoint or self._checkpoint_path is not None):
            try:
                save_checkpoint(self._saved_checkpoint, self._checkpoint_path)
            except Exception:
                pass
        self._refresh_checkpoint_bar()

    def _clear_saved_checkpoint(self) -> None:
        self._saved_checkpoint = None
        if self._persist_checkpoint or self._checkpoint_path is not None:
            clear_checkpoint(self._checkpoint_path)
        self._refresh_checkpoint_bar()

    def discard_saved_checkpoint(self) -> None:
        """清除已保存的断点提示条。"""
        self._clear_saved_checkpoint()

    def _refresh_checkpoint_bar(self) -> None:
        cp = self._saved_checkpoint
        show = (
            cp is not None
            and cp.has_remaining
            and self.link.state in (State.IDLE, State.DISCONNECTED)
        )
        self._checkpoint_bar.setVisible(show)
        if not show or cp is None:
            return
        pct = cp.progress_percent
        if self.link.connected and self.link.state is State.IDLE:
            self._resume_cp_btn.setEnabled(True)
            self._resume_cp_btn.setText(trf('继续上次进度 ({v0:.0f}%)', v0=pct))
        else:
            self._resume_cp_btn.setEnabled(False)
            self._resume_cp_btn.setText(
                trf('有断点待续写 ({v0:.0f}% · 请先连接)', v0=pct))

    def resume_saved_checkpoint(self) -> bool:
        """从上次暂停或意外中断保存的断点无缝继续写字。"""
        cp = self._saved_checkpoint
        if cp is None or not cp.has_remaining:
            self._clear_saved_checkpoint()
            return False
        if not self.link.connected:
            self.state_label.setText(tr("未连接"))
            return False
        if self.link.state in (State.RUNNING, State.PAUSED, State.ALARM):
            return False
        self.ensure_pen_up_if_dwelling()
        self.cancel_pen_test()
        try:
            queued = self.link.resume_from_checkpoint(cp, pen_cfg=self.current_config())
        except Exception as exc:
            self.set_progress(trf('命令失败：{v0}', v0=exc))
            return False
        if not queued:
            self._clear_saved_checkpoint()
            self.set_progress(
                tr("断点无剩余可执行指令（可能已被禁用规则拦截），已清除断点"))
            return False
        self._checkpoint_bar.setVisible(False)
        acked, total = self.link.progress()
        pct = min(100.0, acked / total * 100.0) if total > 0 else 0.0
        self.set_progress(
            trf('续写中：{v0:.0f}%（{v1}/{v2} 行）', v0=pct, v1=acked, v2=total))
        return True

    def _guarded(self, fn, *args) -> None:
        """未连接时点命令按钮给界面提示，而不是抛未捕获的 ConnectionError。"""
        if not self.link.connected:
            self.state_label.setText(tr("未连接"))
            return
        if self.link.state is State.RUNNING:
            self.set_progress(tr("作业运行中，禁止手动移动或解锁（请先暂停）"))
            return
        try:
            fn(*args)
        except Exception as exc:
            self.set_progress(trf('命令失败：{v0}', v0=exc))

    def _on_profile(self, prof) -> None:
        """能力探测完成：显示固件参数摘要（只读快照，不给建议）。

        profile 事件只在真正连上机器并完成 $$ 探测后产生，因此这里直接
        显示；启动时回填的旧档案不写标签（见 MainWindow._restore_machine_profile），
        断开时由 _on_state 清掉——未连接就看不到固件参数。
        """
        self.fw_label.setText(prof.summary())
        self.profileDetected.emit(prof)

    # --------------------------------------------------------------- Jog
    def _home(self) -> None:
        """回零前若笔处于落笔停留态，先自动抬笔防止拖断笔尖。"""
        self.ensure_pen_up_if_dwelling()
        self._guarded(self.link.home)

    def _jog(self, dx: float, dy: float) -> None:
        """点动前若笔处于落笔停留态，先自动抬笔防止压纸拖痕。"""
        self.ensure_pen_up_if_dwelling()
        step = self.jog_step.value()
        feed = float(self.jog_feed.value())
        self._guarded(self.link.jog, dx * step, dy * step, feed)

    def _jog_screen(self, sdx: float, sdy: float) -> None:
        """按画布视觉方向（右=+X、上=+Y）结合当前轴设置换算为机器点动。"""
        mdx, mdy = jog_axis_delta(
            sdx,
            sdy,
            swap_xy=self.swap_xy_check.isChecked(),
            invert_x=self.invert_x_check.isChecked(),
            invert_y=self.invert_y_check.isChecked(),
        )
        self._jog(mdx, mdy)

    def _update_jog_buttons(self) -> None:
        """按当前 X/Y 对调与反转设置更新四个手动移动按键的轴标签与提示。"""
        if not hasattr(self, "_jog_entries"):
            return
        swap = self.swap_xy_check.isChecked()
        ix = self.invert_x_check.isChecked()
        iy = self.invert_y_check.isChecked()
        for btn, arrow, dir_name, sdx, sdy in self._jog_entries:
            mdx, mdy = jog_axis_delta(sdx, sdy, swap_xy=swap, invert_x=ix, invert_y=iy)
            tag = _format_axis_tag(mdx, mdy)
            btn.setText(f"{arrow} {tag}")
            btn.setToolTip(trf("向画布{v0}移动（发送 {v1}）", v0=dir_name, v1=tag))

    # --------------------------------------------------------------- 抬落笔
    def _on_pen_mode(self) -> None:
        mode = self.pen_mode.currentData()
        if not getattr(self, "_applying_config", False):
            prev = getattr(self, "_last_pen_mode", None)
            if prev is not None and prev != mode:
                if prev == PEN_M3M5:
                    self.config.pen_down_s = self.pen_s.value()
                elif prev == PEN_SERVO_ANGLE:
                    self.config.pen_down_angle = self.pen_s.value()
                if mode == PEN_M3M5:
                    with block_signals(self.pen_s):
                        self.pen_s.setValue(int(self.config.pen_down_s))
                elif mode == PEN_SERVO_ANGLE:
                    with block_signals(self.pen_s):
                        self.pen_s.setValue(int(self.config.pen_down_angle))
        self._last_pen_mode = mode
        is_z = mode == PEN_Z
        # 只显示当前方式真正可调的项（隐藏而不是标灰）：表单里看不到的
        # 控件不会占位，面板也不会被挤出一排无意义的灰框。
        for w in (self.pen_down_z, self.pen_up_z,
                  self.pen_z_feed, self.stroke_taper, self.entry_taper,
                  self.pressure_check, self.pressure_depth):
            self._set_pen_row_visible(w, is_z)
        self._set_pen_row_visible(
            self.pen_s, mode in (PEN_M3M5, PEN_SERVO_ANGLE))
        self._set_pen_row_visible(self.pen_up_s, mode == PEN_SERVO_ANGLE)
        self._set_pen_row_visible(self.laser_power, mode == PEN_LASER)
        self._set_pen_row_visible(self.laser_preview, mode == PEN_LASER)

    def _set_pen_dwell_visual(self, active: bool) -> None:
        """落笔停留期间高亮「抬笔」按钮，提醒用户笔当前压在纸上。"""
        if hasattr(self, "pen_up_btn"):
            set_role(self.pen_up_btn, "primary" if active else "")

    def cancel_pen_test(self) -> None:
        """取消未到期的落笔停留安全定时器并清除停留状态。"""
        if self._pen_test_timer.isActive():
            self._pen_test_timer.stop()
        self._pen_test_cfg = None
        self._pen_dwell_active = False
        self._set_pen_dwell_visual(False)

    def ensure_pen_up_if_dwelling(self) -> list[str]:
        """若当前处于落笔停留态且串口空闲/软件暂停，立即先发抬笔指令。

        用于点动、回零、发送作业、断开连接、关闭窗口前的安全保护，避免笔尖压纸
        拖行或激光持续点亮。返回实际发出的抬笔指令行（未处于停留态时返回空列表）。
        """
        if not self._pen_dwell_active:
            return []
        cfg = self._pen_test_cfg or self.current_config()
        self.cancel_pen_test()
        if not self.link.connected:
            return []
        if self.link.state not in (State.IDLE, State.PAUSED):
            return []
        if self.link.state is State.PAUSED and self.link.status is not None:
            st_name = (self.link.status.state or "").strip().lower().split(":")[0]
            if st_name in ("hold", "door"):
                return []
        try:
            return self.link.pen_up(cfg)
        except Exception:
            return []

    def _can_manual_pen(self) -> bool:
        """检查当前是否允许执行手动抬/落笔测试，不允许则给出界面提示。"""
        if not self.link.connected:
            self.state_label.setText(tr("未连接"))
            return False
        if self.link.state is State.RUNNING:
            self.set_progress(tr("作业进行中，无法测试抬落笔"))
            return False
        if self.link.state is State.PAUSED:
            # 软件已抬笔暂停（非控制器硬件 Hold）时允许手动调深并即时测试落笔/抬笔
            st_name = ""
            if self.link.status is not None:
                st_name = (self.link.status.state or "").strip().lower().split(":")[0]
            if st_name in ("hold", "door"):
                self.set_progress(tr("控制器处于保持状态，请先恢复或中止"))
                return False
            return True
        if self.link.state is State.ALARM:
            self.set_progress(tr("机器处于报警状态，请先回零或解锁"))
            return False
        return True

    def pen_test(self, *, to_z: Optional[float] = None,
                 hold_ms: Optional[int] = None) -> list[str]:
        """落笔停留：按当前配置下压并保持停留，直到手动点「抬笔」或超过安全上限。

        * ``hold_ms=None``：默认启用安全上限（机械笔 60s，激光预览模式 5s）；
        * ``hold_ms=0``：保持落笔不启定时器（供外部工具或手动配对抬笔）；
        * ``hold_ms>0``：按指定毫秒数自动抬回。
        返回实际发出的 G-code 指令行；被拦截或失败时返回空列表。
        """
        if not self._can_manual_pen():
            return []
        self.cancel_pen_test()
        cfg = self.current_config()
        try:
            cmds = self.link.pen_down(cfg, to_z=to_z)
        except Exception as exc:
            self.set_progress(trf('命令失败：{v0}', v0=exc))
            return []
        if not cmds:
            if not cfg.pen_test_down_lines(to_z=to_z):
                self.set_progress(tr("未配置落笔指令，未发送"))
            else:
                self.set_progress(tr("落笔指令已被禁用规则拦截，未发送"))
            return []
        if hold_ms is None:
            if cfg.pen_mode == PEN_LASER:
                ms = min(int(self.PEN_TEST_HOLD_MS), int(self.PEN_LASER_SAFETY_MS))
            else:
                ms = int(self.PEN_TEST_HOLD_MS)
        else:
            ms = int(hold_ms)
        self._pen_dwell_active = True
        self._pen_test_cfg = cfg
        self._set_pen_dwell_visual(True)
        if ms > 0:
            self._pen_test_timer.start(ms)
            if cfg.pen_mode == PEN_LASER:
                self.set_progress(
                    tr("激光预览出光中，请手动点「抬笔」关闭（5 秒后自动关闭）"))
            else:
                self.set_progress(
                    tr("笔已落笔停留，请手动点「抬笔」结束（60 秒后自动抬笔）"))
        else:
            self.set_progress(tr("已发送落笔指令"))
        return cmds

    def pen_up_now(self) -> list[str]:
        """立即执行单次抬笔（同时结束落笔停留并取消安全定时器）。"""
        self.cancel_pen_test()
        if not self._can_manual_pen():
            return []
        cfg = self.current_config()
        try:
            cmds = self.link.pen_up(cfg)
        except Exception as exc:
            self.set_progress(trf('命令失败：{v0}', v0=exc))
            return []
        if not cmds:
            if not cfg.pen_test_up_lines():
                self.set_progress(tr("未配置抬笔指令，未发送"))
            else:
                self.set_progress(tr("抬笔指令已被禁用规则拦截，未发送"))
            return []
        self.set_progress(tr("已发送抬笔指令"))
        return cmds

    def _on_pen_test_timeout(self) -> None:
        """落笔停留安全上限到期：若仍处于连接空闲/软件暂停态则自动抬笔。"""
        cfg = self._pen_test_cfg
        self._pen_test_cfg = None
        self._pen_dwell_active = False
        self._set_pen_dwell_visual(False)
        if not self.link.connected:
            return
        if self.link.state not in (State.IDLE, State.PAUSED):
            return
        if self.link.state is State.PAUSED and self.link.status is not None:
            st_name = (self.link.status.state or "").strip().lower().split(":")[0]
            if st_name in ("hold", "door"):
                return
        try:
            cmds = self.link.pen_up(cfg or self.current_config())
            if cmds:
                self.set_progress(tr("停留超时，已自动抬笔"))
            else:
                self.set_progress(
                    tr("停留超时，但抬笔指令未配置或被禁用规则拦截，请手动确认笔位"))
        except Exception as exc:
            self.set_progress(trf('命令失败：{v0}', v0=exc))

    def _set_pen_row_visible(self, widget, visible: bool) -> None:
        """同时隐藏/显示表单行里的控件与它的标签。"""
        widget.setVisible(visible)
        label = self._pen_form.labelForField(widget)
        if label is not None:
            label.setVisible(visible)

    def _on_single_step(self, on: bool) -> None:
        self.link.single_step = on

    # --------------------------------------------------------------- 参数读取模式
    def _on_param_mode_toggled(self, btn_id: int, checked: bool) -> None:
        if not checked:
            return
        mode = PARAM_MODE_FILE if btn_id == 1 else PARAM_MODE_LAST
        self.paramLoadModeChanged.emit(mode)

    def param_load_mode(self) -> str:
        """返回当前选中的参数读取模式（``last_used`` 或 ``from_file``）。"""
        if self.param_mode_file_radio.isChecked():
            return PARAM_MODE_FILE
        return PARAM_MODE_LAST

    def set_param_load_mode(self, mode: str) -> None:
        """程序化设置参数读取模式（恢复设置时不发变更信号）。"""
        use_file = (mode == PARAM_MODE_FILE)
        with block_signals(self._param_mode_group):
            self.param_mode_file_radio.setChecked(use_file)
            self.param_mode_last_radio.setChecked(not use_file)

    def set_has_file_params(self, has: bool) -> None:
        """标记当前是否已打开项目文件并可从文件载入参数。"""
        self.load_file_params_btn.setEnabled(bool(has))

    # --------------------------------------------------------------- 坐标轴
    def _on_axis_changed(self) -> None:
        # 同步写回底层配置对象，防止 self.config 滞留在启动/加载项目时的旧快照
        self.config.swap_xy = self.swap_xy_check.isChecked()
        self.config.invert_x = self.invert_x_check.isChecked()
        self.config.invert_y = self.invert_y_check.isChecked()
        self._update_jog_buttons()
        self.axisOptionsChanged.emit()

    # --------------------------------------------------------------- 起点
    def _on_mark_start_toggled(self, checked: bool) -> None:
        """按钮勾选 = 进入画布拾取（仅在尚未设置标记时可能）。"""
        if self.start_point.pen_marker is not None:
            with block_signals(self.mark_start_btn):
                self.mark_start_btn.setChecked(False)
            return
        self.markStartPickRequested.emit(checked)

    def _on_mark_start_clicked(self) -> None:
        """按钮双态：已设置标记 → 请求移除；未设置 → 上面的 toggled 进入拾取。"""
        if self.start_point.pen_marker is not None:
            self.removeStartMarkerRequested.emit()

    def _update_marker_button(self) -> None:
        """按是否已有标记切换按钮形态（手动标记起点 ⇄ 移除手动标记点）。"""
        has = self.start_point.pen_marker is not None
        with block_signals(self.mark_start_btn):
            self.mark_start_btn.setCheckable(not has)
            self.mark_start_btn.setText(tr('移除手动标记点') if has else tr('手动标记起点'))
            self.mark_start_btn.setChecked(False)

    def reset_mark_start(self) -> None:
        """画布拾取完成/取消后复位「手动标记起点」按钮（不触发取消逻辑）。"""
        self._update_marker_button()

    def remove_start_marker(self) -> None:
        """移除起点标记（同时退出笔位校准），并广播起点变化。"""
        self.start_point.pen_marker = None
        if self.start_point.mode == MODE_REGISTERED:
            self.start_point.mode = MODE_CANVAS
            self.start_point.point = (0.0, 0.0)
        self._update_marker_button()
        self._update_start_summary()
        self.startPointChanged.emit()

    def normalize_start_point(self) -> None:
        """兼容旧数据：画布模式记了起点坐标但没落标记 → 补上标记。"""
        sp = self.start_point
        if (sp.mode == MODE_CANVAS and sp.pen_marker is None
                and any(abs(v) > 1e-9 for v in sp.point)):
            sp.pen_marker = (float(sp.point[0]), float(sp.point[1]))
        self._update_marker_button()
        self._update_start_summary()

    def _update_start_summary(self, *, sync_coordinates: bool = True) -> None:
        """刷新起点状态和可编辑坐标。"""
        if sync_coordinates:
            self._sync_start_coordinate_fields()
        marker = self.start_point.pen_marker
        if marker is None:
            self.start_summary.setText(tr("未设置"))
            self.start_summary.setToolTip(tr("尚未设置写字起点"))
        elif self.start_point.mode == MODE_REGISTERED:
            self.start_summary.setText(tr("已校准"))
            self.start_summary.setToolTip(
                tr("画布红点标记已对准该机器笔位，整页内容相对标记原样落位"))
        else:
            self.start_summary.setText(tr("已标记"))
            self.start_summary.setToolTip(
                tr("内容左下角将对齐到该机器坐标起笔"))
        set_role(self.start_summary, "")

    def _sync_start_coordinate_fields(self) -> None:
        """把起点坐标更新到输入框，不触发编辑信号。"""
        for field, value in zip(
                (self.start_x_spin, self.start_y_spin), self.start_point.point):
            previous = field.blockSignals(True)
            field.setValue(value)
            field.blockSignals(previous)

    def _on_start_coordinate_changed(self) -> None:
        """输入框变化后立即更新写字起点。"""
        mode = (self.start_point.mode
                if self.start_point.pen_marker is not None
                and self.start_point.mode == MODE_REGISTERED
                else MODE_CANVAS)
        self.set_start_point(
            mode, self.start_x_spin.value(), self.start_y_spin.value(),
            sync_coordinates=False)
        self.startPointEdited.emit()

    def _toggle_pause(self) -> None:
        if not self.link.connected:
            self.state_label.setText(tr("未连接"))
            return
        try:
            if self.link.is_paused:
                # 传入最新笔控配置：支持暂停期间微调压笔深度并从最后暂停处继续
                self.link.resume(pen_cfg=self.current_config())
                self._on_state(self.link.state)
            elif self.link.state is State.RUNNING or self.link.job_active:
                # 抬笔暂停：笔尖离纸并记录精确断点，稍后可自由继续
                self.link.pause(pen_cfg=self.current_config())
                self._on_state(self.link.state)
        except Exception as exc:
            # 槽里抛未捕获异常会让应用直接退出（PySide6 行为）
            self.progress_label.setText(trf('命令失败：{v0}', v0=exc))

    def _abort(self) -> None:
        self.cancel_pen_test()
        if not self.link.connected:
            self.state_label.setText(tr("未连接"))
            return
        self.link.abort(pen_cfg=self.current_config(),
                        return_start=self.return_start_check.isChecked())

    # --------------------------------------------------------------- 取值
    def current_config(self) -> GCodeConfig:
        c = self.config.clone()
        c.pen_mode = self.pen_mode.currentData()
        c.pen_up_z = self.pen_up_z.value()
        c.pen_down_z = self.pen_down_z.value()
        c.pen_z_feed = self.pen_z_feed.value()
        # 舵机角度模式的落笔角度与 M3/M5 的落笔 S 值共用同一控件 self.pen_s：
        # 仅在对应模式下写回该字段，避免切模式时原 M3 S 值污染 pen_down_angle（或反之）
        if c.pen_mode == PEN_SERVO_ANGLE:
            c.pen_down_angle = self.pen_s.value()
        elif c.pen_mode == PEN_M3M5:
            c.pen_down_s = self.pen_s.value()
        c.pen_up_s = self.pen_up_s.value()
        c.laser_power = self.laser_power.value()
        c.laser_preview_power = self.laser_preview.value()
        c.pen_on_delay = self.pen_on_delay.value()
        c.pen_off_delay = self.pen_off_delay.value()
        c.draw_feed = self.draw_feed.value()
        c.travel_feed = self.travel_feed.value()
        c.custom_start_gcode = self.custom_start_edit.text().strip()
        c.custom_end_gcode = self.custom_end_edit.text().strip()
        c.forbidden_commands = self.forbidden_cmds_edit.text().strip()
        c.return_to_start = self.return_start_check.isChecked()
        c.simplify_mm = self.simplify_spin.value()
        c.stroke_taper_mm = self.stroke_taper.value()
        c.entry_taper_mm = self.entry_taper.value()
        c.pressure_enabled = self.pressure_check.isChecked()
        c.pressure_depth_mm = self.pressure_depth.value()
        c.order_mode = self.order_combo.currentData() or "reading"
        c.swap_xy = self.swap_xy_check.isChecked()
        c.invert_x = self.invert_x_check.isChecked()
        c.invert_y = self.invert_y_check.isChecked()
        # 能力探测到的加速度只进估算/建议，不写进面板控件（探测一次，
        # 断线后档案仍在 link 上；未探测 = 0 = 估算退化为旧模型）
        prof = getattr(self.link, "profile", None)
        if prof is not None:
            c.accel_xy = float(getattr(prof, "accel_xy", 0.0) or 0.0)
        return c

    def current_start_point(self) -> StartPoint:
        """当前写字起点（内部 StartPoint 即真相，不再经模式/坐标控件）。"""
        return self.start_point.clone()

    def set_start_point(self, mode: str, x: float, y: float, *,
                        sync_coordinates: bool = True) -> None:
        """程序化设置写字起点（模式 + 机器坐标）。

        画布模式：坐标即起点标记（尚未落标记时补落到该坐标）。最后统一发
        一次 startPointChanged，避免拖动标记时以中间状态连续刷新。正在编辑坐标
        时传入 ``sync_coordinates=False``，避免重置当前输入框的光标位置。
        """
        self.start_point.mode = mode
        self.start_point.point = (float(x), float(y))
        if mode == MODE_CANVAS:
            # 画布模式下起点即标记：坐标与标记始终一致
            self.start_point.pen_marker = (float(x), float(y))
        self._update_marker_button()
        self._update_start_summary(sync_coordinates=sync_coordinates)
        self.startPointChanged.emit()

    def _apply_config_to_ui(self) -> None:
        """把 ``self.config`` / ``self.start_point`` 的值同步到界面控件。"""
        c = self.config
        self._applying_config = True
        try:
            idx = self.pen_mode.findData(c.pen_mode)
            if idx >= 0:
                self.pen_mode.setCurrentIndex(idx)
            self.pen_up_z.setValue(c.pen_up_z)
            self.pen_down_z.setValue(c.pen_down_z)
            self.pen_z_feed.setValue(c.pen_z_feed)
            # 舵机角度模式下该控件即「落笔角度」
            self.pen_s.setValue(int(c.pen_down_angle if c.pen_mode == PEN_SERVO_ANGLE
                                    else c.pen_down_s))
            self.pen_up_s.setValue(int(c.pen_up_s))
            self.laser_power.setValue(int(c.laser_power))
            self.laser_preview.setValue(int(c.laser_preview_power))
            self.pen_on_delay.setValue(c.pen_on_delay)
            self.pen_off_delay.setValue(c.pen_off_delay)
            self.draw_feed.setValue(c.draw_feed)
            self.travel_feed.setValue(c.travel_feed)
            self.custom_start_edit.setText(c.custom_start_gcode)
            self.custom_end_edit.setText(c.custom_end_gcode)
            self.forbidden_cmds_edit.setText(str(getattr(c, "forbidden_commands", "") or ""))
            self._sync_forbidden_commands(self.forbidden_cmds_edit.text())
            self.return_start_check.setChecked(c.return_to_start)
            self.simplify_spin.setValue(float(getattr(c, "simplify_mm", 0.0) or 0.0))
            self.stroke_taper.setValue(float(getattr(c, "stroke_taper_mm", 0.0) or 0.0))
            self.entry_taper.setValue(float(getattr(c, "entry_taper_mm", 0.0) or 0.0))
            p_on = bool(getattr(c, "pressure_enabled", False))
            self.pressure_check.setChecked(p_on)
            self.pressure_depth.setValue(float(getattr(c, "pressure_depth_mm", 0.8) or 0.8))
            self.pressure_depth.setEnabled(p_on)
            idx = self.order_combo.findData(getattr(c, "order_mode", "reading"))
            self.order_combo.setCurrentIndex(max(0, idx))
            self.single_step_check.setChecked(bool(getattr(self.link, "single_step", False)))
            # 坐标轴对调/反转（赋值期间屏蔽信号，避免把「回填」当用户改动）
            with block_signals(self.swap_xy_check, self.invert_x_check, self.invert_y_check):
                for chk, val in ((self.swap_xy_check, c.swap_xy),
                                 (self.invert_x_check, c.invert_x),
                                 (self.invert_y_check, c.invert_y)):
                    chk.setChecked(bool(val))
            # 刷新起点按钮、状态、坐标输入框与手动移动按键方向标签。
            self._update_marker_button()
            self._update_start_summary()
            self._update_jog_buttons()
        finally:
            self._applying_config = False
            self._last_pen_mode = c.pen_mode

    def set_baud(self, baud: int) -> None:
        i = self.baud_combo.findText(str(baud))
        if i >= 0:
            self.baud_combo.setCurrentIndex(i)

    def baud(self) -> int:
        try:
            return int(self.baud_combo.currentText())
        except ValueError:
            return 115200

    def panel_state(self) -> dict:
        """面板散项快照（点动/连接等，供主窗口持久化）。"""
        return {
            "jog_step": float(self.jog_step.value()),
            "jog_feed": int(self.jog_feed.value()),
            "single_step": self.single_step_check.isChecked(),
            "sleep_after": self.sleep_check.isChecked(),
            "auto_register_on_send": self.auto_register_check.isChecked(),
            "dtr": self.dtr_check.isChecked(),
            "rts": self.rts_check.isChecked(),
        }

    def apply_panel_state(self, state: dict) -> None:
        """恢复面板散项；赋值期间屏蔽信号，避免把「恢复」当成用户改动。"""
        with block_signals(self.jog_step, self.jog_feed):
            self.jog_step.setValue(float(state.get("jog_step", 10.0)))
            self.jog_feed.setValue(int(state.get("jog_feed", 2500)))
        self.single_step_check.setChecked(bool(state.get("single_step", False)))
        self.sleep_check.setChecked(bool(state.get("sleep_after", False)))
        with block_signals(self.auto_register_check):
            self.auto_register_check.setChecked(
                bool(state.get("auto_register_on_send", False)))
        with block_signals(self.dtr_check, self.rts_check):
            for chk, key in ((self.dtr_check, "dtr"), (self.rts_check, "rts")):
                chk.setChecked(bool(state.get(key, True)))

    def card_indices(self) -> tuple[int, int]:
        """返回「控制页 / 参数页」当前激活卡片下标（供 Settings 独立持久化）。"""
        return (
            int(self._ctrl_stack.currentIndex()),
            int(self._cfg_stack.currentIndex()),
        )

    def set_card_indices(self, control_card: int, config_card: int) -> None:
        """恢复「控制页 / 参数页」的当前激活卡片下标。"""
        self.switch_control_card(control_card)
        self.switch_config_card(config_card)

    def machine_pos(self) -> Optional[tuple[float, float, float]]:
        return self._machine_pos

    def _sync_forbidden_commands(self, text: str = "") -> None:
        """将界面禁用指令黑名单实时同步到串口链接守门层。"""
        fn = getattr(self.link, "set_forbidden_commands", None)
        if callable(fn):
            fn(str(text or "").strip())

    def set_progress(self, text: str) -> None:
        self.progress_label.setText(text)
        self.progress_label.setToolTip(text)
