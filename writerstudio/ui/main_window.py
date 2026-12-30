"""主窗口：菜单、工具栏、状态栏、对象/字体面板，整合画布与撤销栈。"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from PySide6.QtCore import QByteArray, QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QFont, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDockWidget,
    QFileDialog,
    QFrame,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QScrollArea,
    QSizePolicy,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


from ..i18n import tr, trf
from ..core.document import (
    DUPLEX_EVEN,
    DUPLEX_NONE,
    DUPLEX_ODD,
    ROTATE_180,
    ROTATE_CCW,
    ROTATE_CW,
    ROTATE_LABELS,
    Document,
    PageSpec,
    page_rotation,
)
from ..core.geometry import AffineTransform, BBox
from ..core.reference import (
    KIND_IMAGE,
    KIND_PDF as REF_KIND_PDF,
    KIND_SVG as REF_KIND_SVG,
    fit_reference_to_box,
)
from ..content.builder import (
    SOURCE_DXF,
    SOURCE_EQUATION,
    SOURCE_LATEX,
    SOURCE_MARKDOWN,
    SOURCE_PDF,
    SOURCE_SVG,
    SOURCE_TIKZ,
    make_dxf_object,
    make_equation_object,
    make_markdown_object,
    make_pdf_object,
    make_svg_object,
    regenerate_content_object,
)
from ..content.markdown import MarkdownStyle
from ..fonts.builder import (
    TextSpec,
    make_text_object,
    regenerate_text_object,
    update_text_object,
)
from ..fonts.flow import (
    apply_flow_text_edit,
    collect_all_flow_ids,
    collect_flow_chain,
    detach_flow_clone,
    find_empty_tail_flow_pages,
    prepare_flow_head_removal,
    reflow_flow_chain,
    sync_flow_style,
)
from .. import filelock, recovery
from ..fonts.manager import FontManager
from ..machine.config import (
    filter_forbidden_lines,
    machine_to_page,
    merge_forbidden_commands,
    page_to_machine,
)
from ..machine.gcode_gen import generate_from_document
from ..machine.start_point import (
    MODE_CANVAS,
    MODE_ORIGIN,
    MODE_REGISTERED,
)
from ..page_presets import PagePresetStore
from ..content.stroke_edits import (
    record_delete as _record_stroke_delete,
    record_modify as _record_stroke_modify,
)
from ..perturb.apply import (
    BASE_STROKES_KEY,
    _strokes_to_data,
    apply_perturb,
    object_perturb_size_hint,
    perturb_mode_for_object,
    resolve_perturb,
    supports_perturb,
)
from ..perturb.params import PerturbParams
from ..project import (
    FILE_SUFFIX,
    ExternalChangeError,
    FileStamp,
    ProjectData,
    load_project,
    regenerate_all,
    save_project,
)
from ..settings import PARAM_MODE_FILE, Settings, _MemoryBackend
from .canvas import CanvasView
from .items import object_world_top_left
from .style import (
    ask_save_discard_cancel,
    ask_yes_no,
    block_signals,
    fit_dialog_to_screen,
    guard_wheel_until_focused,
)
from .theme import THEMES, apply_theme, stroke_bar_qss
from .theme import available as theme_available
from .content_dialog import (
    KIND_DXF,
    KIND_EQUATION,
    KIND_LATEX,
    KIND_MARKDOWN,
    KIND_PDF,
    KIND_SVG,
    KIND_TIKZ,
    ContentDialog,
)
from .controller import DocumentController, snapshot_object
from . import filedialog
from .font_panel import FontPanel
from .gcode_preview import GCodeEditorDialog, GCodePreviewDialog
from .machine_panel import MachinePanel
from ..machine.gcode_parser import (
    is_gcode_path,
    load_gcode_file,
    parse_gcode,
)
from ..machine.serial_link import State as LinkState
from .page_dialog import PageSetupDialog
from .perturb_panel import PerturbPanel
from .reference_panel import ReferencePanel, make_reference_from_file
from .text_dialog import TextEditDialog
from .text_props_panel import TextPropsPanel
from .undo_panel import UndoPanel


def _box_corners(box: BBox):
    """包围盒四角（用于对变换后的对象求新包围盒）。"""
    return [(box.x0, box.y0), (box.x1, box.y0), (box.x1, box.y1), (box.x0, box.y1)]


class MainWindow(QMainWindow):
    def __init__(self, settings: Settings | None = None) -> None:
        super().__init__()
        self.setWindowTitle(tr("WriterStudio — ESP32 GRBL 写字机软件"))
        from .icons import app_icon
        _ic = app_icon()
        if not _ic.isNull():
            self.setWindowIcon(_ic)
        self.resize(1280, 840)

        self.settings = settings if settings is not None else Settings()
        self.project_path: str | None = None
        # 文件对话框起始目录的统一 context（见 ui/filedialog.py）：
        # 其它面板（字体库/内容对话框）借此拿到同一套解析，无需各自持有设置
        filedialog.install(
            get_last_dir=self.settings.last_dir,
            get_project_path=lambda: self.project_path,
            set_last_dir=self.settings.set_last_dir,
        )
        self._dirty = False
        self._loaded_ready = False   # 初始化完成前不标记脏
        self.confirm_on_close = True  # 关闭前是否询问未保存修改（测试/自动化可关）
        self._loaded_file_machine_params = None
        self._gcode_editors: list[GCodeEditorDialog] = []
        self._pen_read_pending = False   # 「读取当前笔位」等待状态回报
        self._pen_register_pending = False   # 「以当前笔位校准标记」等待状态回报
        self._origin_job_pending = False  # 「以机械原点为起点」等待状态回报后再现场生成作业
        self._auto_register_send_pending = False  # 「发送前自动校准笔位」等待实时坐标回报
        # 未保存内容的定期快照（意外终止后可恢复；_mark_clean 会清掉）
        self._recovery_armed = False      # 本次会话是否已建立过快照
        # 当前项目文件在打开/上次保存时的磁盘指纹：保存前比对，被别的
        # 程序或实例改过就提醒（整份覆盖是静默丢数据的头号来源）
        self._file_stamp: FileStamp | None = None
        self._recovery_timer = QTimer(self)
        self._recovery_timer.setInterval(60_000)
        self._recovery_timer.setSingleShot(False)
        self._recovery_timer.timeout.connect(self._autosave_recovery)
        # 启动即为空白文档（不再预置演示图形），纸张尺寸/边距由设置恢复
        self.controller = DocumentController(self._initial_document())
        self.font_manager = FontManager()
        self.page_presets = PagePresetStore(self.settings)
        self.controller.on_object_activated = self._on_object_activated
        self.controller.on_reference_activated = self._on_reference_activated
        self.controller.text_frame_resizing = self._on_text_frame_resizing
        self.controller.text_frame_height_resizing = self._on_text_frame_height_resizing
        self.controller.table_frame_resizing = self._on_table_frame_resizing
        self.controller.frame_resize_begin = self._on_frame_resize_begin
        self.controller.frame_resize_finish = self._flush_frame_resize
        self.controller.overflow_continue = self._continue_overflow_text
        self.controller.on_snapshot_restored = self._on_snapshot_restored
        # 显式初始化运行期状态属性，避免全文件用 hasattr/getattr 盲猜
        self.stroke_editor = None
        self._stroke_bar = None
        self._applying_global_perturb = False
        self._axis_state = None
        self._dock_widths_applied = False
        self._restored_dock_state = False
        self._saved_open_docks = None
        self._session_only_overrides = None
        # 宽度/高度手柄拖动中的实时重排按帧限流（见 _queue_frame_reflow）
        self._frame_ref = None
        self._frame_timer = None
        self._frame_last_apply = 0.0
        self._frame_last_cost = 0.0   # 上次重排耗时(ms)，自适应限流用
        self._frame_dirty = False
        self._frame_chain_snaps = None
        self._last_export_fmt = "gcode"
        self._last_stroke_width_mm = 0.35

        self.canvas = CanvasView(self.controller)
        self._center_wrap = QWidget()
        self._center_lay = QVBoxLayout(self._center_wrap)
        self._center_lay.setContentsMargins(0, 0, 0, 0)
        self._center_lay.setSpacing(0)
        self._center_lay.addWidget(self.canvas, 1)
        self.setCentralWidget(self._center_wrap)

        # 回车/F2（画布聚焦时）→ 打开选中文字的编辑对话框
        from PySide6.QtGui import QShortcut
        for key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_F2):
            sc = QShortcut(QKeySequence(int(key)), self.canvas)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(self._edit_selected_text_dialog)

        self._build_actions()
        self._page_bar = self._build_page_bar()
        self._center_lay.addWidget(self._page_bar)
        self._build_menus()
        self._build_toolbar()
        # 历史面板先于其它右侧面板加入：右侧停靠区按加入顺序竖排，
        # 这样历史落在最上方（右上角一小块），对象/机器控制在其下方。
        self._build_undo_panel()
        self._build_object_panel()
        self._build_font_panel()
        self._build_perturb_panel()
        self._build_machine_panel()
        self._build_reference_panel()
        self._bind_panel_actions()
        self._restore_settings()
        self._restore_machine_profile()
        # AI 排版服务（MCP 桥的连接目标；仅监听本机回环，见 ai/server.py）
        self.ai_server = None
        self._start_ai_server_from_settings()

        # 状态栏：三段永久信息（纸张 / 坐标 / 缩放）加细分隔线并固定数字宽防抖动
        mono_status = QFont("monospace")
        mono_status.setStyleHint(QFont.Monospace)
        self._status_coord = QLabel(tr("—"))
        self._status_coord.setFont(mono_status)
        self._status_coord.setMinimumWidth(104)
        self._status_coord.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._status_zoom = QLabel(tr("—"))
        self._status_zoom.setFont(mono_status)
        self._status_zoom.setMinimumWidth(46)
        self._status_zoom.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        # 纸张尺寸常驻状态栏，并且可点击 → 直接打开页面设置（悬停高亮提示可点击）
        self._status_page = QLabel(tr("—"))
        self._status_page.setProperty("wsClickable", True)
        self._status_page.setToolTip(tr("点击修改纸张大小/方向/页边距"))
        self._status_page.setCursor(Qt.PointingHandCursor)
        self._status_page.mousePressEvent = lambda _e: self._page_setup()

        def _status_sep() -> QFrame:
            sep = QFrame()
            sep.setFrameShape(QFrame.VLine)
            sep.setProperty("wsStatusSep", True)
            return sep

        self.statusBar().addPermanentWidget(QLabel(tr("纸张:")))
        self.statusBar().addPermanentWidget(self._status_page)
        self.statusBar().addPermanentWidget(_status_sep())
        self.statusBar().addPermanentWidget(QLabel(tr("坐标(mm):")))
        self.statusBar().addPermanentWidget(self._status_coord)
        self.statusBar().addPermanentWidget(_status_sep())
        self.statusBar().addPermanentWidget(QLabel(tr("缩放:")))
        self.statusBar().addPermanentWidget(self._status_zoom)
        self.statusBar().messageChanged.connect(
            lambda msg: self.statusBar().setToolTip(msg or ""))
        self._update_page_status()

        self.canvas.mouseMoved.connect(self._on_mouse_moved)
        self.canvas.zoomChanged.connect(self._on_zoom_changed)
        self.canvas.penMarkerMoved.connect(self._on_pen_marker_moved)
        # 画布交互期间让字体后台解析暂停（GIL 争抢会让拖动/缩放掉帧）
        self.canvas.interactionStarted.connect(self._suspend_font_loading)
        self.controller.documentChanged.connect(self._refresh_object_panel)
        self.controller.documentChanged.connect(self._on_document_changed)
        self.controller.documentChanged.connect(self._on_doc_geometry_changed)
        self.controller.documentChanged.connect(self._update_page_status)
        self.controller.documentChanged.connect(self._refresh_page_bar)
        self.controller.documentReplaced.connect(self._refresh_object_panel)
        self.controller.documentReplaced.connect(self._on_doc_geometry_changed)
        self.controller.documentReplaced.connect(self._update_page_status)
        self.controller.documentReplaced.connect(self._refresh_page_bar)
        self.controller.pageChanged.connect(self._on_page_changed)
        self._refresh_page_bar()
        self.controller.selectionChanged.connect(self._refresh_selection)
        self.controller.selectionChanged.connect(self._sync_global_perturb_to_selection)
        self.controller.selectionChanged.connect(self._sync_text_props)
        self.controller.undo_stack.indexChanged.connect(self._sync_global_perturb_on_history)
        self.controller.undo_stack.cleanChanged.connect(self._on_clean_changed)

        self._refresh_object_panel()
        self.canvas.fit_page()
        self._on_zoom_changed(self.canvas.current_zoom())
        self.controller.undo_stack.clear()
        self._loaded_ready = True
        self._mark_clean()
        # 1280×840 在 1366×768 笔记本屏上会顶出屏幕下沿（含标题栏与任务栏）；
        # 按屏幕可用区域收敛，窄屏上画布仍保留完整操作区。
        fit_dialog_to_screen(self, 1280, 840, margin_h=56, margin_v=64)
        # 全主窗口输入控件兜底启用「仅聚焦时响应滚轮」，防止滚屏误调参数
        guard_wheel_until_focused(self)

    # --------------------------------------------------------------- actions
    def _build_actions(self) -> None:
        st = self.controller.undo_stack

        # -- 文件 --
        self.act_new = QAction(tr("新建"), self)
        self.act_new.setShortcut(QKeySequence.New)
        self.act_new.triggered.connect(self._new_project)

        self.act_open = QAction(tr("打开…"), self)
        self.act_open.setShortcut(QKeySequence.Open)
        self.act_open.triggered.connect(self._open_project)

        self.act_save = QAction(tr("保存"), self)
        self.act_save.setShortcut(QKeySequence.Save)
        self.act_save.triggered.connect(self._save_project)

        self.act_save_as = QAction(tr("另存为…"), self)
        self.act_save_as.setShortcut(QKeySequence.SaveAs)
        self.act_save_as.triggered.connect(self._save_project_as)

        self.act_page_setup = QAction(tr("页面设置…"), self)
        self.act_page_setup.setShortcut("Ctrl+Shift+N")
        self.act_page_setup.setToolTip(tr("设置纸张大小、方向、页边距（快捷键 Ctrl+Shift+N）"))
        self.act_page_setup.triggered.connect(self._page_setup)

        self.act_toggle_guide = QAction(tr("显示页边距参考线"), self)
        self.act_toggle_guide.setCheckable(True)
        self.act_toggle_guide.setChecked(True)
        self.act_toggle_guide.triggered.connect(self._toggle_page_guide)

        self.act_toggle_rulers = QAction(tr("显示标尺"), self)
        self.act_toggle_rulers.setCheckable(True)
        self.act_toggle_rulers.setChecked(True)
        self.act_toggle_rulers.triggered.connect(self._toggle_rulers)

        # -- 旋转纸张（连同内容一起转，避免内容转出纸外） --
        self.act_rotate_cw = QAction(tr("顺时针旋转 90°"), self)
        self.act_rotate_cw.setShortcut("Ctrl+R")
        self.act_rotate_cw.setToolTip(tr("顺时针旋转纸张 90°"))
        self.act_rotate_cw.triggered.connect(lambda: self._rotate_page(ROTATE_CW))

        self.act_rotate_ccw = QAction(tr("逆时针旋转 90°"), self)
        self.act_rotate_ccw.setShortcut("Ctrl+Shift+R")
        self.act_rotate_ccw.setToolTip(tr("逆时针旋转纸张 90°"))
        self.act_rotate_ccw.triggered.connect(lambda: self._rotate_page(ROTATE_CCW))

        self.act_rotate_180 = QAction(tr("旋转 180°"), self)
        self.act_rotate_180.setToolTip(tr("旋转纸张 180°"))
        self.act_rotate_180.triggered.connect(lambda: self._rotate_page(ROTATE_180))

        self.act_undo = st.createUndoAction(self, tr("撤销"))
        self.act_undo.setShortcut(QKeySequence.Undo)
        self.act_redo = st.createRedoAction(self, tr("重做"))
        self.act_redo.setShortcut(QKeySequence.Redo)

        self.act_delete = QAction(tr("删除"), self)
        self.act_delete.setShortcut(QKeySequence.Delete)
        self.act_delete.setToolTip(tr("删除选中对象；笔画编辑模式下删除选中的笔画"))
        self.act_delete.triggered.connect(self._delete_selected)

        self.act_duplicate = QAction(tr("复制对象"), self)
        self.act_duplicate.setShortcut("Ctrl+D")
        self.act_duplicate.triggered.connect(self._duplicate_selected)

        self.act_stroke_edit = QAction(tr("笔画编辑"), self)
        self.act_stroke_edit.setCheckable(True)
        self.act_stroke_edit.setShortcut("E")
        self.act_stroke_edit.setToolTip(
            tr("编辑单条笔画（E 进入，Esc 退出）"))
        self.act_stroke_edit.toggled.connect(self._toggle_stroke_edit)

        self.act_select_all = QAction(tr("全选"), self)
        self.act_select_all.setShortcut(QKeySequence.SelectAll)
        self.act_select_all.triggered.connect(self._select_all)

        self.act_raise = QAction(tr("上移图层"), self)
        self.act_raise.setShortcut("Ctrl+]")
        self.act_raise.triggered.connect(lambda: self._move_z(1))

        self.act_lower = QAction(tr("下移图层"), self)
        self.act_lower.setShortcut("Ctrl+[")
        self.act_lower.triggered.connect(lambda: self._move_z(-1))

        self.act_toggle_visible = QAction(tr("显示/隐藏"), self)
        self.act_toggle_visible.setShortcut("Ctrl+H")
        self.act_toggle_visible.triggered.connect(self._toggle_visible_selected)

        self.act_toggle_lock = QAction(tr("锁定/解锁"), self)
        self.act_toggle_lock.setShortcut("Ctrl+L")
        self.act_toggle_lock.triggered.connect(self._toggle_lock_selected)

        # 对齐 / 分布
        self.act_align_left = self._mk_align(tr("左对齐"), "left")
        self.act_align_hcenter = self._mk_align(tr("水平居中"), "hcenter")
        self.act_align_right = self._mk_align(tr("右对齐"), "right")
        self.act_align_top = self._mk_align(tr("顶对齐"), "top")
        self.act_align_vcenter = self._mk_align(tr("垂直居中"), "vcenter")
        self.act_align_bottom = self._mk_align(tr("底对齐"), "bottom")
        self.act_distribute_h = QAction(tr("水平等距分布"), self)
        self.act_distribute_h.triggered.connect(lambda: self._distribute("h"))
        self.act_distribute_v = QAction(tr("垂直等距分布"), self)
        self.act_distribute_v.triggered.connect(lambda: self._distribute("v"))

        self.act_zoom_in = QAction(tr("放大"), self)
        self.act_zoom_in.setShortcut(QKeySequence.ZoomIn)
        self.act_zoom_in.triggered.connect(self.canvas.zoom_in)

        self.act_zoom_out = QAction(tr("缩小"), self)
        self.act_zoom_out.setShortcut(QKeySequence.ZoomOut)
        self.act_zoom_out.triggered.connect(self.canvas.zoom_out)

        self.act_fit = QAction(tr("适应页面"), self)
        self.act_fit.setShortcut("Ctrl+0")
        self.act_fit.triggered.connect(self.canvas.fit_page)

        self.act_zoom_100 = QAction(tr("实际尺寸"), self)
        self.act_zoom_100.setShortcut("Ctrl+1")
        self.act_zoom_100.triggered.connect(self.canvas.zoom_100)

        self.act_zoom_selection = QAction(tr("缩放到选中"), self)
        self.act_zoom_selection.setShortcut("Ctrl+Shift+F")
        self.act_zoom_selection.triggered.connect(self._zoom_selection)

        self.act_about = QAction(tr("关于"), self)
        self.act_about.triggered.connect(self._about)

        self.act_quit = QAction(tr("退出"), self)
        self.act_quit.setShortcut(QKeySequence.Quit)
        self.act_quit.triggered.connect(self.close)

        # -- 文本 / 字体 --
        self.act_new_text = QAction(tr("插入文本…"), self)
        self.act_new_text.setShortcut("Ctrl+T")
        self.act_new_text.triggered.connect(self._new_text)

        self.act_edit_text = QAction(tr("编辑文本…"), self)
        self.act_edit_text.setShortcut("Ctrl+Shift+T")
        self.act_edit_text.triggered.connect(self._edit_text)

        self.act_import_font = QAction(tr("导入字体…"), self)
        self.act_import_font.triggered.connect(self._import_font)

        self.act_show_fonts = QAction(tr("显示字体库"), self)
        self.act_show_fonts.setCheckable(True)
        self.act_show_fonts.setChecked(True)
        self.act_show_fonts.triggered.connect(self._toggle_font_panel)

        # -- 手写扰动（文本与矢量图形通用） --
        self.act_perturb_selected = QAction(tr("手写扰动…"), self)
        self.act_perturb_selected.setShortcut("Ctrl+P")
        self.act_perturb_selected.setToolTip(tr("调整选中对象的手写扰动（文本逐字扰动，矢量线条手抖）"))
        self.act_perturb_selected.triggered.connect(self._perturb_selected)

        self.act_reseed_selected = QAction(tr("重新随机（换种子）"), self)
        self.act_reseed_selected.setShortcut("Ctrl+Shift+P")
        self.act_reseed_selected.triggered.connect(self._reseed_selected)

        self.act_clear_perturb = QAction(tr("清除扰动"), self)
        self.act_clear_perturb.triggered.connect(self._clear_perturb)

        self.act_show_perturb_panel = QAction(tr("显示扰动面板"), self)
        self.act_show_perturb_panel.setCheckable(True)
        self.act_show_perturb_panel.setChecked(True)
        self.act_show_perturb_panel.triggered.connect(self._toggle_perturb_panel)

        # -- 富内容 --
        self.act_insert_md = QAction(tr("插入 Markdown / 表格"), self)
        self.act_insert_md.setShortcut("Ctrl+M")
        self.act_insert_md.triggered.connect(lambda: self._insert_content(KIND_MARKDOWN))

        self.act_insert_eq = QAction(tr("插入公式"), self)
        self.act_insert_eq.setShortcut("Ctrl+E")
        self.act_insert_eq.triggered.connect(lambda: self._insert_content(KIND_EQUATION))

        self.act_insert_tex = QAction(tr("插入 LaTeX 文档"), self)
        self.act_insert_tex.triggered.connect(lambda: self._insert_content(KIND_LATEX))

        self.act_insert_tikz = QAction(tr("插入 TikZ 图形"), self)
        self.act_insert_tikz.setToolTip(tr("用 TikZ 画几何图形/流程图/坐标图（需 TeX 工具链）"))
        self.act_insert_tikz.triggered.connect(lambda: self._insert_content(KIND_TIKZ))

        self.act_import_svg = QAction(tr("导入 SVG 矢量图"), self)
        self.act_import_svg.setShortcut("Ctrl+Shift+I")
        self.act_import_svg.triggered.connect(lambda: self._insert_content(KIND_SVG))

        self.act_import_pdf = QAction(tr("导入 PDF 矢量图"), self)
        self.act_import_pdf.triggered.connect(lambda: self._insert_content(KIND_PDF))

        self.act_import_dxf = QAction(tr("导入 CAD DXF"), self)
        self.act_import_dxf.triggered.connect(lambda: self._insert_content(KIND_DXF))

        # -- 参考层（只对齐，不书写） --
        self.act_add_ref_image = QAction(tr("添加参考图片"), self)
        self.act_add_ref_image.triggered.connect(self._add_reference_image)

        self.act_add_ref_svg = QAction(tr("添加参考 SVG"), self)
        self.act_add_ref_svg.triggered.connect(self._add_reference_svg)

        self.act_add_ref_pdf = QAction(tr("添加参考 PDF"), self)
        self.act_add_ref_pdf.triggered.connect(self._add_reference_pdf)

        self.act_show_reference = QAction(tr("显示参考层面板"), self)
        self.act_show_reference.setCheckable(True)
        self.act_show_reference.setChecked(True)
        self.act_show_reference.triggered.connect(
            lambda c: self.reference_dock.setVisible(c))
        # -- 机器 --
        self.act_gen_gcode = QAction(tr("生成 G-code 预览"), self)
        self.act_gen_gcode.setShortcut("Ctrl+G")
        self.act_gen_gcode.triggered.connect(self._generate_preview)

        self.act_export_gcode = QAction(tr("导出 G-code…"), self)
        self.act_export_gcode.triggered.connect(self._export_gcode)

        self.act_export_as = QAction(tr("导出为…"), self)
        self.act_export_as.setShortcut("Ctrl+Shift+E")
        self.act_export_as.triggered.connect(lambda: self._export_as())

        self.act_new_page = QAction(tr("新建页面"), self)
        self.act_new_page.triggered.connect(self._new_page)
        self.act_dup_page = QAction(tr("复制当前页"), self)
        self.act_dup_page.triggered.connect(self._duplicate_page)
        self.act_del_page = QAction(tr("删除当前页"), self)
        self.act_del_page.triggered.connect(self._delete_page)
        self.act_prev_page = QAction(tr("上一页"), self)
        self.act_prev_page.setShortcut("Ctrl+PgUp")
        self.act_prev_page.triggered.connect(self._prev_page)
        self.act_next_page = QAction(tr("下一页"), self)
        self.act_next_page.setShortcut("Ctrl+PgDown")
        self.act_next_page.triggered.connect(self._next_page)

        self.act_export_png = QAction(tr("导出为 PNG…"), self)
        self.act_export_png.triggered.connect(lambda: self._export_image("png"))

        self.act_export_svg = QAction(tr("导出为 SVG…"), self)
        self.act_export_svg.triggered.connect(lambda: self._export_image("svg"))

        self.act_export_pdf = QAction(tr("导出为 PDF…"), self)
        self.act_export_pdf.triggered.connect(lambda: self._export_image("pdf"))

        self.act_export_dxf = QAction(tr("导出为 DXF…"), self)
        self.act_export_dxf.triggered.connect(lambda: self._export_image("dxf"))

        self.act_send_job = QAction(tr("发送到机器"), self)
        self.act_send_job.triggered.connect(self._send_job)

        self.act_show_machine = QAction(tr("显示机器面板"), self)
        self.act_show_machine.setCheckable(True)
        self.act_show_machine.setChecked(True)
        self.act_show_machine.triggered.connect(self._toggle_machine_panel)

        self.act_show_undo = QAction(tr("显示历史面板"), self)
        self.act_show_undo.setCheckable(True)
        self.act_show_undo.setChecked(True)
        self.act_show_undo.triggered.connect(
            lambda c: self.undo_panel.setVisible(c))

        self.act_show_objects = QAction(tr("显示对象面板"), self)
        self.act_show_objects.setCheckable(True)
        self.act_show_objects.setChecked(True)
        self.act_show_objects.triggered.connect(
            lambda c: self.dock.setVisible(c))

        self.act_toggle_sidebars = QAction(tr("收起/展开侧边栏"), self)
        self.act_toggle_sidebars.setShortcut("F9")
        self.act_toggle_sidebars.setToolTip(tr("一键隐藏或恢复所有左右停靠面板，留出最大画布空间（F9）"))
        self.act_toggle_sidebars.triggered.connect(self._toggle_sidebars)

        self.act_ai_settings = QAction(tr("AI 服务设置…"), self)
        self.act_ai_settings.triggered.connect(self._show_ai_settings)

        self._apply_action_icons()

    # ------------------------------------------------------------- AI 服务
    def _start_ai_server_from_settings(self) -> None:
        if self.settings.ai_service_enabled():
            self.start_ai_server(self.settings.ai_service_port())

    def start_ai_server(self, port: int) -> bool:
        """在指定端口启动 AI 排版服务（先停掉旧实例）。失败返回 False。"""
        from ..ai.server import AiTcpServer
        from ..ai.tools import AiTools
        self.stop_ai_server()
        server = AiTcpServer(AiTools(self), port, parent=self)
        if not server.start():
            # 端口被占（常见：已开了一个 WriterStudio）不致命，仅提示。
            # 底层异常文字是英文，这里把最常见的一种换成完整中文提示，
            # 免得中文界面里出现「失败：The bound address is already in use」。
            error = str(getattr(server, "error", "") or "")
            if "already in use" in error.lower() or "address in use" in error.lower():
                message = trf('AI 排版服务启动失败：端口 {v0} 已被占用'
                              '（可能已有一个 WriterStudio 正在运行）', v0=port)
            else:
                message = trf('AI 排版服务启动失败：{v0}（端口 {v1}）',
                              v0=error, v1=port)
            self.statusBar().showMessage(message, 8000)
            server.deleteLater()
            return False
        self.ai_server = server
        self.statusBar().showMessage(
            trf('AI 排版服务已启动：127.0.0.1:{v0}', v0=server.port), 5000)
        return True

    def stop_ai_server(self) -> None:
        if getattr(self, "ai_server", None) is not None:
            self.ai_server.stop()
            self.ai_server.deleteLater()
            self.ai_server = None

    def restart_ai_server(self) -> None:
        self.stop_ai_server()
        if self.settings.ai_service_enabled():
            self.start_ai_server(self.settings.ai_service_port())

    def _show_ai_settings(self) -> None:
        from ..ai.dialog import AiServiceDialog
        AiServiceDialog(self).exec()

    def _apply_action_icons(self) -> None:
        """给工具栏/菜单动作配图标：统一 fa6 单一家族（见 :mod:`.icons`）。

        图标库缺失或名字无效时 setIcon 被跳过，动作保持纯文字，不影响功能。
        """
        from .icons import action_icon
        pairs = (
            (self.act_undo, "undo"), (self.act_redo, "redo"),
            (self.act_new, "new"), (self.act_open, "open"),
            (self.act_save, "save"), (self.act_export_as, "export"),
            (self.act_new_text, "new_text"),
            (self.act_edit_text, "edit_text"),
            (self.act_import_font, "import_font"),
            (self.act_insert_md, "insert_md"),
            (self.act_insert_eq, "insert_eq"),
            (self.act_insert_tex, "insert_tex"),
            (self.act_insert_tikz, "insert_tikz"),
            (self.act_import_svg, "import_svg"),
            (self.act_import_pdf, "import_pdf"),
            (self.act_import_dxf, "import_dxf"),
            (self.act_add_ref_image, "add_ref_image"),
            (self.act_add_ref_svg, "add_ref_svg"),
            (self.act_add_ref_pdf, "add_ref_pdf"),
            (self.act_duplicate, "duplicate"), (self.act_delete, "delete"),
            (self.act_stroke_edit, "stroke_edit"),
            (self.act_raise, "raise"), (self.act_lower, "lower"),
            (self.act_page_setup, "page_setup"),
            (self.act_new_page, "add_page"),
            (self.act_dup_page, "duplicate_page"),
            (self.act_del_page, "delete"),
            (self.act_prev_page, "prev_page"),
            (self.act_next_page, "next_page"),
            (self.act_rotate_cw, "rotate_cw"),
            (self.act_rotate_ccw, "rotate_ccw"),
            (self.act_zoom_out, "zoom_out"), (self.act_zoom_in, "zoom_in"),
            (self.act_fit, "fit"), (self.act_zoom_100, "zoom_100"),
        )
        for act, key in pairs:
            ic = action_icon(key)
            if ic is not None:
                act.setIcon(ic)

    def _build_menus(self) -> None:
        mb = self.menuBar()

        m_file = mb.addMenu(tr("文件(&F)"))
        m_file.addAction(self.act_new)
        m_file.addAction(self.act_open)
        m_file.addAction(self.act_save)
        m_file.addAction(self.act_save_as)
        self.recent_menu = QMenu(tr("最近打开"), self)
        m_file.addMenu(self.recent_menu)
        m_file.addSeparator()
        m_file.addAction(self.act_page_setup)
        m_file.addAction(self.act_toggle_guide)
        m_page = m_file.addMenu(tr("页面管理"))
        m_page.addAction(self.act_new_page)
        m_page.addAction(self.act_dup_page)
        m_page.addAction(self.act_del_page)
        m_page.addSeparator()
        m_page.addAction(self.act_prev_page)
        m_page.addAction(self.act_next_page)
        m_rotate = m_file.addMenu(tr("旋转纸张"))
        m_rotate.addAction(self.act_rotate_cw)
        m_rotate.addAction(self.act_rotate_ccw)
        m_rotate.addAction(self.act_rotate_180)
        m_file.addSeparator()
        m_file.addAction(self.act_export_as)
        m_file.addSeparator()
        m_file.addAction(self.act_quit)

        m_edit = mb.addMenu(tr("编辑(&E)"))
        m_edit.addAction(self.act_undo)
        m_edit.addAction(self.act_redo)
        m_edit.addSeparator()
        m_edit.addAction(self.act_duplicate)
        m_edit.addAction(self.act_delete)
        m_edit.addAction(self.act_stroke_edit)
        m_edit.addSeparator()
        m_edit.addAction(self.act_select_all)

        # 将原「文本 / 内容 / 参考层」整合进标准的「插入」菜单，精简顶层项
        m_insert = mb.addMenu(tr("插入(&I)"))
        m_insert.addAction(self.act_new_text)
        m_insert.addAction(self.act_edit_text)
        m_insert.addAction(self.act_import_font)
        m_insert.addSeparator()
        m_insert.addAction(self.act_insert_md)
        m_insert.addAction(self.act_insert_eq)
        m_insert.addAction(self.act_insert_tex)
        m_insert.addAction(self.act_insert_tikz)
        m_insert.addAction(self.act_import_svg)
        m_insert.addAction(self.act_import_pdf)
        m_insert.addAction(self.act_import_dxf)
        m_insert.addSeparator()
        m_insert.addAction(self.act_add_ref_image)
        m_insert.addAction(self.act_add_ref_svg)
        m_insert.addAction(self.act_add_ref_pdf)

        m_obj = mb.addMenu(tr("对象(&O)"))
        m_obj.addAction(self.act_raise)
        m_obj.addAction(self.act_lower)
        m_obj.addSeparator()
        m_obj.addAction(self.act_toggle_visible)
        m_obj.addAction(self.act_toggle_lock)
        m_obj.addSeparator()
        m_align = m_obj.addMenu(tr("对齐"))
        for a in (self.act_align_left, self.act_align_hcenter, self.act_align_right,
                  self.act_align_top, self.act_align_vcenter, self.act_align_bottom):
            m_align.addAction(a)
        m_obj.addAction(self.act_distribute_h)
        m_obj.addAction(self.act_distribute_v)
        m_obj.addSeparator()
        m_obj.addAction(self.act_perturb_selected)
        m_obj.addAction(self.act_reseed_selected)
        m_obj.addAction(self.act_clear_perturb)

        m_view = mb.addMenu(tr("视图(&V)"))
        m_view.addAction(self.act_zoom_in)
        m_view.addAction(self.act_zoom_out)
        m_view.addAction(self.act_fit)
        m_view.addAction(self.act_zoom_100)
        m_view.addAction(self.act_zoom_selection)
        m_view.addSeparator()
        m_view.addAction(self.act_toggle_rulers)
        m_view.addSeparator()
        m_view.addAction(self.act_toggle_sidebars)
        m_view.addSeparator()
        m_view.addAction(self.act_show_fonts)
        m_view.addAction(self.act_show_perturb_panel)
        m_view.addAction(self.act_show_objects)
        m_view.addAction(self.act_show_machine)
        m_view.addAction(self.act_show_reference)
        m_view.addAction(self.act_show_undo)
        m_view.addSeparator()
        m_view.addMenu(self._build_theme_menu())
        m_view.addMenu(self._build_language_menu())

        m_machine = mb.addMenu(tr("机器(&M)"))
        m_machine.addAction(self.act_gen_gcode)
        m_machine.addAction(self.act_export_gcode)
        m_machine.addSeparator()
        m_machine.addAction(self.act_send_job)
        m_machine.addSeparator()
        m_machine.addAction(self.act_show_machine)

        m_ai = mb.addMenu(tr("AI 排版(&A)"))
        m_ai.addAction(self.act_ai_settings)

        # 「帮助」固定位于菜单栏最右侧，符合全平台桌面软件规范
        m_help = mb.addMenu(tr("帮助(&H)"))
        m_help.addAction(self.act_about)

    def _build_page_bar(self) -> QFrame:
        """画布底部的紧凑多页管理栏：翻页、增删复制页及当前页 180° 导出提示。"""
        bar = QFrame()
        bar.setFrameShape(QFrame.StyledPanel)
        bar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(4)

        def _btn(act: QAction) -> QToolButton:
            b = QToolButton()
            b.setDefaultAction(act)
            b.setAutoRaise(True)
            b.setFixedSize(26, 26)
            return b

        lay.addWidget(_btn(self.act_prev_page))
        self._page_combo = QComboBox()
        self._page_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._page_combo.setMinimumContentsLength(4)
        self._page_combo.setToolTip(tr("切换当前编辑的页面"))
        self._page_combo.currentIndexChanged.connect(self._on_page_combo_changed)
        lay.addWidget(self._page_combo)
        lay.addWidget(_btn(self.act_next_page))

        sep1 = QFrame()
        sep1.setFrameShape(QFrame.VLine)
        lay.addWidget(sep1)

        lay.addWidget(_btn(self.act_new_page))
        lay.addWidget(_btn(self.act_dup_page))
        lay.addWidget(_btn(self.act_del_page))
        lay.addStretch(1)

        self._duplex_badge = QLabel("↻ 180°")
        self._duplex_badge.setProperty("wsDuplexBadge", True)
        self._duplex_badge.setCursor(Qt.PointingHandCursor)
        self._duplex_badge.mousePressEvent = lambda _e: self._page_setup()
        self._duplex_badge.setVisible(False)
        lay.addWidget(self._duplex_badge)
        bar.setVisible(False)
        return bar

    def _refresh_page_bar(self) -> None:
        bar = getattr(self, "_page_bar", None)
        if bar is None:
            return
        doc = self.controller.doc
        total = doc.page_count
        idx = doc.current_page_index
        bar.setVisible(total > 1)

        with block_signals(self._page_combo):
            self._page_combo.clear()
            for i in range(total):
                self._page_combo.addItem(f"{i + 1}/{total}", i)
            self._page_combo.setCurrentIndex(idx)

        self.act_prev_page.setEnabled(idx > 0)
        self.act_next_page.setEnabled(idx < total - 1)
        self.act_del_page.setEnabled(total > 1)

        rotated = doc.should_rotate_page_180()
        badge = getattr(self, "_duplex_badge", None)
        if badge is not None:
            badge.setVisible(rotated)
            if rotated:
                if doc.duplex_rotate_mode == DUPLEX_EVEN:
                    tip = tr("此页面已被设为导出旋转 180°（双面书写 · 偶数页），画布保持正向编辑。点击可修改页面设置。")
                elif doc.duplex_rotate_mode == DUPLEX_ODD:
                    tip = tr("此页面已被设为导出旋转 180°（双面书写 · 奇数页），画布保持正向编辑。点击可修改页面设置。")
                else:
                    tip = tr("此页面已被设为导出旋转 180°，画布保持正向编辑。点击可修改页面设置。")
                badge.setToolTip(tip)
            else:
                badge.setToolTip("")

    def _on_page_changed(self, _idx: int) -> None:
        self._auto_register_send_pending = False
        self._origin_job_pending = False
        self.canvas.sync_scene()
        self._refresh_object_panel()
        self._refresh_selection()
        self._update_page_status()
        self._on_doc_geometry_changed()
        self._refresh_page_bar()

    def _on_page_combo_changed(self, idx: int) -> None:
        if idx >= 0:
            self.controller.switch_page(idx)

    def _new_page(self) -> None:
        self.controller.add_page()

    def _duplicate_page(self) -> None:
        self.controller.duplicate_page()

    def _delete_page(self) -> None:
        doc = self.controller.doc
        if doc.page_count <= 1:
            return
        removed_objs = list(doc.objects)
        flow_ids = []
        for o in removed_objs:
            if o.source.kind == "text":
                fid = str(o.source.data.get("flow_id", "") or "").strip()
                if fid and fid not in flow_ids:
                    flow_ids.append(fid)
        if not flow_ids:
            self.controller.remove_page()
            return
        # 预保存所有受影响且将存活的节点快照，确保删掉链首页后 Ctrl+Z 能完整还原全文与索引
        removed_ids = {id(o) for o in removed_objs}
        surviving = [o for o in self._chain_objs_for(*flow_ids) if id(o) not in removed_ids]
        pre = {id(o): snapshot_object(o) for o in surviving}
        stack = self.controller.undo_stack
        stack.beginMacro(tr("删除页面"))
        try:
            prepare_flow_head_removal(doc, removed_objs)
            self.controller.remove_page()
            for fid in flow_ids:
                reflow_flow_chain(doc, fid, self.font_manager)
            entries = [(o, pre[id(o)], snapshot_object(o)) for o in surviving]
            if entries:
                self.controller.replace_objects(entries, tr("串联重排"))
        finally:
            stack.endMacro()
        self.canvas.sync_scene()
        self._refresh_page_bar()

    def _prev_page(self) -> None:
        idx = self.controller.doc.current_page_index
        if idx > 0:
            self.controller.switch_page(idx - 1)

    def _next_page(self) -> None:
        idx = self.controller.doc.current_page_index
        if idx + 1 < self.controller.doc.page_count:
            self.controller.switch_page(idx + 1)

    def _build_language_menu(self) -> QMenu:
        """「语言」子菜单：自动（跟随系统）/ 中文 / English。

        界面文案在控件构造时翻译，运行中重建整个主窗口会丢当前文档状态，
        所以切换写入设置、下次启动生效；菜单里勾选当前偏好。
        """
        from ..i18n import LANG_AUTO, LANG_EN, LANG_ZH, LANGUAGE_NAMES
        menu = QMenu(tr("语言"), self)
        self._language_group = QActionGroup(self)
        cur = self.settings.ui_language()
        for key in (LANG_AUTO, LANG_ZH, LANG_EN):
            act = QAction(tr(LANGUAGE_NAMES[key]), self)
            act.setCheckable(True)
            act.setChecked(key == cur)
            act.setData(key)
            act.triggered.connect(
                lambda checked=False, k=key: self._apply_language_setting(k))
            self._language_group.addAction(act)
            menu.addAction(act)
        return menu

    def _apply_language_setting(self, preference: str) -> None:
        """保存语言偏好；实际文案在下次启动时套用。"""
        from ..i18n import current_language, resolve
        before = current_language()
        self.settings.set_ui_language(preference)
        self.settings.sync()
        if resolve(preference) != before:
            QMessageBox.information(
                self, tr("语言已更换"),
                tr("界面语言将在下次启动 WriterStudio 时生效。"))

    def _build_theme_menu(self) -> QMenu:
        """「主题」子菜单：深色/浅色互斥切换（qdarktheme 热切换）。"""
        from .theme import theme_label
        menu = QMenu(tr("主题"), self)
        self._theme_group = QActionGroup(self)
        cur = self.settings.ui_theme()
        for key in THEMES:
            act = QAction(tr(theme_label(key)), self)
            act.setCheckable(True)
            act.setChecked(key == cur)
            act.setData(key)
            act.triggered.connect(
                lambda checked=False, k=key: self._apply_theme_setting(k))
            self._theme_group.addAction(act)
            menu.addAction(act)
        if not theme_available():
            for act in menu.actions():
                act.setEnabled(False)
            menu.setToolTip(tr("主题库未安装，主题不可用"))
        return menu

    def _apply_theme_setting(self, key: str) -> None:
        """切换主题：重设全局样式表并持久化（视图菜单 → 主题）。"""
        if not apply_theme(QApplication.instance(), key):
            self.statusBar().showMessage(tr("主题切换失败（主题库不可用）"), 5000)
            return
        self.settings.set_ui_theme(key)
        self.settings.sync()
        # 图标颜色随主题反转（深色白、浅色黑）：先清位图缓存，再重建
        # 工具栏动作与面板按钮的 QIcon，否则旧图标仍是上一套配色。
        from . import icons as icons_mod
        icons_mod.clear_cache()
        self._apply_action_icons()
        for panel in (getattr(self, "font_panel", None),
                      getattr(self, "global_perturb", None),
                      getattr(self, "machine_panel", None)):
            refresh = getattr(panel, "refresh_icons", None)
            if refresh is not None:
                try:
                    refresh()
                except Exception:
                    pass
        try:
            self.canvas.refresh_theme()
        except Exception:
            pass
        self._restyle_stroke_bar()
        # 历史面板的文字颜色是逐项写进 QListWidgetItem 的，QSS 重建不会
        # 自动刷新；重画一次，浅色主题下已完成步骤才不会白字白底。
        try:
            self.undo_panel._refresh()
        except Exception:
            pass

    def _restyle_stroke_bar(self) -> None:
        """笔画编辑浮条跟随主题配色（深/浅色下都不突兀，可热切换）。"""
        if self._stroke_bar is None:
            return
        self._stroke_bar.setStyleSheet(stroke_bar_qss())

    def _build_toolbar(self) -> None:
        tb = QToolBar(tr("主工具栏"), self)
        tb.setObjectName("toolbar_main")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonIconOnly)   # 图标化（文字进工具提示）
        tb.setToolTip(tr("主工具栏"))
        self.addToolBar(tb)
        tb.addAction(self.act_undo)
        tb.addAction(self.act_redo)
        tb.addSeparator()
        tb.addAction(self.act_new)
        tb.addAction(self.act_open)
        tb.addAction(self.act_save)
        tb.addSeparator()
        tb.addAction(self.act_new_text)
        tb.addAction(self.act_edit_text)
        tb.addAction(self.act_insert_md)
        tb.addAction(self.act_insert_eq)
        tb.addSeparator()
        tb.addAction(self.act_add_ref_image)
        tb.addSeparator()
        tb.addAction(self.act_duplicate)
        tb.addAction(self.act_delete)
        tb.addAction(self.act_stroke_edit)
        tb.addSeparator()
        tb.addAction(self.act_raise)
        tb.addAction(self.act_lower)
        tb.addSeparator()
        tb.addAction(self.act_page_setup)
        tb.addAction(self.act_new_page)
        tb.addAction(self.act_rotate_cw)
        tb.addAction(self.act_rotate_ccw)
        tb.addSeparator()
        tb.addAction(self.act_zoom_out)
        tb.addAction(self.act_zoom_in)
        tb.addAction(self.act_fit)
        tb.addAction(self.act_zoom_100)

    def _initial_document(self) -> Document:
        """新建空白文档，纸张尺寸/边距/预设沿用上次保存的设置。"""
        w, h = self.settings.page_size((297.0, 210.0))
        return Document(page=PageSpec(
            width=w, height=h,
            margin=self.settings.page_margin(10.0),
            preset_name=self.settings.page_preset_name("")))

    def _build_object_panel(self) -> None:
        self.dock = QDockWidget(tr("对象"), self)
        self.dock.setObjectName("dock_objects")
        self.dock.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        self.obj_list = QListWidget()
        self.obj_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.obj_list.setTextElideMode(Qt.ElideRight)
        self.obj_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.obj_list.customContextMenuRequested.connect(self._object_panel_menu)
        self.obj_list.itemChanged.connect(self._on_object_item_changed)
        self.obj_list.itemSelectionChanged.connect(self._on_panel_selection)
        # 双击列表项 = 双击画布对象：打开对应的编辑界面
        self.obj_list.itemDoubleClicked.connect(self._on_object_list_double_clicked)
        self.dock.setWidget(self.obj_list)
        self.addDockWidget(Qt.RightDockWidgetArea, self.dock)

    def _on_object_list_double_clicked(self, item) -> None:
        obj = self.controller.doc.find(item.data(Qt.UserRole))
        if obj is not None:
            self._on_object_activated(obj)

    def _object_panel_menu(self, pos) -> None:
        item = self.obj_list.itemAt(pos)
        if item is not None and not item.isSelected():
            self.obj_list.clearSelection()
            item.setSelected(True)
        objs = self._selected()
        if not objs:
            return
        menu = QMenu(self)
        if objs[0].source.kind == "text":
            menu.addAction(self.act_edit_text)
            menu.addSeparator()
        menu.addAction(self.act_toggle_visible)
        menu.addAction(self.act_toggle_lock)
        menu.addSeparator()
        menu.addAction(self.act_raise)
        menu.addAction(self.act_lower)
        menu.addSeparator()
        menu.addAction(self.act_delete)
        menu.exec(self.obj_list.mapToGlobal(pos))

    def _build_font_panel(self) -> None:
        self.font_panel = FontPanel(self.font_manager, self)
        self.font_panel.searchDirAdded.connect(self._on_font_dir_added)
        self.font_panel.pinHideChanged.connect(self._persist_font_pin_hide)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.font_panel)

    def _on_font_dir_added(self, directory: str) -> None:
        self.settings.add_font_search_dir(directory)
        self.settings.sync()

    def _persist_font_pin_hide(self) -> None:
        self.settings.set_font_pinned(self.font_manager.pinned_names())
        self.settings.set_font_hidden(self.font_manager.hidden_names())
        self.settings.sync()

    def _build_perturb_panel(self) -> None:
        self.perturb_dock = QDockWidget(tr("手写扰动"), self)
        self.perturb_dock.setObjectName("dock_perturb")
        self.perturb_dock.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        # 顶部：选中单个文本对象时出现的「文字属性」区（即改即得）；
        # 下面：手写扰动参数区。两者放进同一个无边框滚动区共滚，
        # 避免 720p 下文字属性把下方扰动滚动区压成极窄缝隙。
        self.text_props = TextPropsPanel(self.font_manager)
        self.text_props.propsChanged.connect(self._on_text_props_changed)
        self.text_props.setVisible(False)
        self.global_perturb = PerturbPanel(parent=self, scrollable=False)
        self.global_perturb.paramsChanged.connect(self._on_global_perturb_changed)
        wrap = QWidget()
        v = QVBoxLayout(wrap)
        # 左右 4px：英文参数面板在 280px 停靠区内不挤出横向滚动条
        v.setContentsMargins(4, 6, 4, 6)
        v.setSpacing(6)
        v.addWidget(self.text_props)
        v.addWidget(self.global_perturb)
        v.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(wrap)
        self.perturb_dock.setWidget(scroll)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.perturb_dock)
        self.tabifyDockWidget(self.font_panel, self.perturb_dock)
        self.font_panel.raise_()

    def _toggle_font_panel(self, checked: bool) -> None:
        self.font_panel.setVisible(checked)

    def _toggle_perturb_panel(self, checked: bool) -> None:
        self.perturb_dock.setVisible(checked)

    def _build_machine_panel(self) -> None:
        self.machine_dock = QDockWidget(tr("机器控制"), self)
        self.machine_dock.setObjectName("dock_machine")
        self.machine_dock.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        persist_cp = not isinstance(getattr(self.settings, "_b", None), _MemoryBackend)
        self.machine_panel = MachinePanel(
            parent=self, persist_checkpoint=persist_cp, settings=self.settings
        )
        self.machine_panel.generateRequested.connect(self._generate_preview)
        self.machine_panel.openGcodeRequested.connect(self._open_gcode_dialog)
        self.machine_panel.exportRequested.connect(self._export_gcode)
        self.machine_panel.sendRequested.connect(self._send_job)
        self.machine_panel.paramLoadModeChanged.connect(self._on_param_load_mode_changed)
        self.machine_panel.loadFileParamsRequested.connect(
            self._apply_loaded_file_machine_params)
        self.machine_panel.readPenAsStartRequested.connect(self._on_read_pen_as_start)
        self.machine_panel.registerPenRequested.connect(self._on_register_pen)
        self.machine_panel.markStartPickRequested.connect(self._on_mark_start_toggled)
        self.machine_panel.removeStartMarkerRequested.connect(self._on_remove_start_marker)
        self.machine_panel.movePenRequested.connect(self._on_move_pen_to_marker)
        self.machine_panel.statusUpdated.connect(self._on_machine_status_for_marker)
        self.machine_panel.statusUpdated.connect(self._on_machine_status_for_send)
        self.machine_panel.linkEventReceived.connect(self._on_machine_link_event)
        self.machine_panel.axisOptionsChanged.connect(self._on_machine_config_changed)
        # 能力探测结果：持久化 + 回填到 link（下次启动未重连前，
        # 耗时估算/进给建议仍可用上一台的档案）
        self.machine_panel.profileDetected.connect(self._on_machine_profile)
        # 起点模式/坐标/轴映射变化会改变「机器→页面」映射，
        # 需重画画布上的起点标记与机械原点
        self.machine_panel.startPointChanged.connect(self._on_machine_config_changed)
        self.machine_panel.startPointEdited.connect(self._mark_dirty)
        # MachinePanel 内部已自带三段式单滚动区（顶部分段+中间滚动+底部常驻作业栏），
        # 外层不再重复包 QScrollArea，彻底消除双层嵌套滚动。
        self.machine_dock.setWidget(self.machine_panel)
        self.addDockWidget(Qt.RightDockWidgetArea, self.machine_dock)
        self.tabifyDockWidget(self.dock, self.machine_dock)
        self.dock.raise_()

    def _build_reference_panel(self) -> None:
        # ReferencePanel 本身就是 QDockWidget，直接作为停靠面板加入：
        # 若再套一层 QDockWidget 会出现两层标题栏（「参考层」重复）。
        self.reference_panel = ReferencePanel(self.controller, self)
        self.reference_dock = self.reference_panel
        self.reference_panel.addImageRequested.connect(self._add_reference_image)
        self.reference_panel.addSvgRequested.connect(self._add_reference_svg)
        self.reference_panel.addPdfRequested.connect(self._add_reference_pdf)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.reference_dock)
        self.tabifyDockWidget(self.font_panel, self.reference_dock)
        self.controller.documentChanged.connect(self.reference_panel.refresh_if_changed)
        self.controller.documentReplaced.connect(self.reference_panel.refresh)

    def _build_undo_panel(self) -> None:
        self.undo_panel = UndoPanel(self.controller, self)
        # 历史面板是最先加入右侧停靠区的面板 → 停在右上角，只占一小块；
        # 对象/机器控制随后加入、tabify 成一个标签组停在其下方。
        self.addDockWidget(Qt.RightDockWidgetArea, self.undo_panel)
        self.undo_panel.setMinimumHeight(110)
        self.undo_panel.setMaximumHeight(260)
        self.resizeDocks([self.undo_panel], [190], Qt.Vertical)

    def _bind_panel_actions(self) -> None:
        """让「视图」菜单的勾选状态与面板实际显隐**双向同步**。

        之前勾选框只在菜单里被点击时才更新：用户用面板标题栏的关闭按钮、
        或切到同一标签组的另一个面板后，菜单勾选会和实际状态脱节。

        判定「显示中」用 ``isHidden()`` 而非 ``isVisible()``：tabify 的 dock
        在非当前标签时 ``isVisible()`` 为 False，但那并不代表用户关掉了它。
        """
        pairs = [
            (self.font_panel, self.act_show_fonts),
            (self.perturb_dock, self.act_show_perturb_panel),
            (self.machine_dock, self.act_show_machine),
            (self.reference_dock, self.act_show_reference),
            (self.undo_panel, self.act_show_undo),
            (self.dock, self.act_show_objects),
        ]
        for panel, action in pairs:
            if panel is None or action is None:
                continue
            with block_signals(action):
                action.setChecked(not panel.isHidden())
            panel.visibilityChanged.connect(
                lambda _visible, a=action, p=panel: self._sync_panel_action(a, p))

    @staticmethod
    def _sync_panel_action(action, panel) -> None:
        with block_signals(action):
            action.setChecked(not panel.isHidden())

    def _toggle_machine_panel(self, checked: bool) -> None:
        self.machine_dock.setVisible(checked)

    def _toggle_sidebars(self) -> None:
        """一键收起/恢复左右两侧所有停靠面板，留出全宽画布（快捷键 F9）。"""
        docks = (
            self.font_panel,
            self.perturb_dock,
            self.reference_dock,
            self.undo_panel,
            self.dock,
            self.machine_dock,
        )
        open_docks = [d for d in docks if d is not None and not d.isHidden()]
        if open_docks:
            self._saved_open_docks = open_docks
            for d in open_docks:
                d.setVisible(False)
        else:
            restore = self._saved_open_docks or list(docks)
            for d in restore:
                if d is not None:
                    d.setVisible(True)

    def _on_global_perturb_changed(self) -> None:
        """全局面板改动时，实时应用到选中的对象（可撤销，连续拖动合并为一步）。"""
        objs = self._perturbable_objects()
        if not objs:
            self.statusBar().showMessage(
                tr("请先选择一个对象，再调整手写扰动参数。"), 4000)
            return
        params = self.global_perturb.params()
        # 参数与对象当前值完全一致时跳过（防抖后的重复触发、程序化回填）
        if all(resolve_perturb(o) == params for o in objs):
            return
        flow_ids = []
        for o in objs:
            if o.source.kind == "text":
                fid = str(o.source.data.get("flow_id", "") or "").strip()
                if fid and fid not in flow_ids:
                    flow_ids.append(fid)
        target_objs = list(objs)
        seen = {id(o) for o in target_objs}
        for fid in flow_ids:
            for co in collect_flow_chain(self.controller.doc, fid):
                if id(co) not in seen:
                    seen.add(id(co))
                    target_objs.append(co)
        pre = {id(o): snapshot_object(o) for o in target_objs}
        for o in target_objs:
            apply_perturb(o, params, self.font_manager)
        for fid in flow_ids:
            reflow_flow_chain(self.controller.doc, fid, self.font_manager)
        entries = [(o, pre[id(o)], snapshot_object(o)) for o in target_objs]
        key = "global-perturb:" + ",".join(sorted(o.id for o in target_objs))
        self._applying_global_perturb = True
        try:
            self._commit_chain_changes(
                entries, flow_ids, tr("调整手写扰动"), merge_key=key)
        finally:
            self._applying_global_perturb = False
        self.canvas.sync_scene()

    def _sync_global_perturb_on_history(self, _idx: int) -> None:
        """撤销/重做或外部命令改动对象后同步全局面板，防止陈旧面板状态反写对象。"""
        if self._applying_global_perturb:
            return
        try:
            self.global_perturb.cancel_pending()
            self._sync_global_perturb_to_selection()
        except RuntimeError:
            # 窗口析构期间残余信号可能触及已销毁控件，安全忽略
            pass

    def _sync_global_perturb_to_selection(self) -> None:
        """选择变化时，把选中对象的扰动参数与展示模式同步到全局面板。"""
        objs = self._perturbable_objects()
        try:
            if not objs:
                self.global_perturb.set_mode("all")
                return
            modes = {perturb_mode_for_object(o) for o in objs}
            if len(modes) == 1:
                mode = next(iter(modes))
            elif modes <= {"vector", "strokes"}:
                mode = "strokes"
            else:
                mode = "all"
            self._load_global_perturb_from(objs[0], mode=mode)
        except RuntimeError:
            pass

    # ----------------------------------------------------------------- slots
    def _on_mouse_moved(self, p) -> None:
        self._status_coord.setText(f"{p.x():.1f}, {p.y():.1f}")

    def _suspend_font_loading(self) -> None:
        # 面板可能在关闭流程中已销毁而画布信号还连着（关窗时的事件排队）
        panel = getattr(self, "font_panel", None)
        if panel is not None:
            panel.suspend_loading(800)

    def _on_document_changed(self) -> None:
        # 笔画编辑所附着的对象被删除/撤销掉了 → 立即退出该模式，
        # 避免继续在游离对象上编辑（改了也不在文档里）
        se = getattr(self, "stroke_editor", None)
        if se is not None and se.active and se.obj is not None:
            if not any(o is se.obj for o in self.controller.doc.objects):
                self._exit_stroke_edit()
        # 文档内容变化即视为有未保存修改（撤销栈也会触发 cleanChanged）
        if self._loaded_ready:
            self._mark_dirty()

    def _update_page_status(self) -> None:
        page = self.controller.doc.page
        orient = tr('横向') if page.width > page.height else tr('纵向')
        name = f"{tr(page.preset_name)} " if page.preset_name else ""
        self._status_page.setText(
            trf('{v0}{v1:.0f}×{v2:.0f} mm（{v3}）', v0=name, v1=page.width, v2=page.height, v3=orient))

    def _on_doc_geometry_changed(self) -> None:
        # 撤销/重做「页面设置」等会改变场景范围，需同步
        self.canvas._update_scene_rect()
        # 机械原点标注钉在纸张左上角，页面尺寸变化（含撤销旋转）后按
        # 新页面重算；构造期 machine_panel 尚未创建，恢复设置时统一初始化
        if getattr(self, "machine_panel", None) is not None:
            self._update_canvas_origin_marker()
            self._refresh_pen_marker_canvas()
        if getattr(self, "text_props", None) is not None and not getattr(self, "_applying_text_props", False):
            self._sync_text_props()

    def _on_clean_changed(self, clean: bool) -> None:
        if clean:
            self._mark_clean()
        elif self._loaded_ready:
            self._dirty = True
            self._update_title()

    def _on_zoom_changed(self, z: float) -> None:
        self._status_zoom.setText(f"{z * 100:.0f}%")

    def _refresh_object_panel(self) -> None:
        with block_signals(self.obj_list):
            self.obj_list.clear()
            for obj in self.controller.doc.objects:
                label = self._object_item_label(obj)
                item = QListWidgetItem(label)
                item.setToolTip(label)
                item.setData(Qt.UserRole, obj.id)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked if obj.visible else Qt.Unchecked)
                self.obj_list.addItem(item)
        self._refresh_selection()

    @staticmethod
    def _object_item_label(obj) -> str:
        from ..fonts.builder import clean_object_name
        flags = []
        if not obj.visible:
            flags.append(tr("隐藏"))
        if obj.locked:
            flags.append(tr("锁定"))
        suffix = ("  [" + "/".join(flags) + "]") if flags else ""
        disp_name = clean_object_name(obj.name or "")
        return trf('{v0}  ({v1} 笔){v2}', v0=disp_name, v1=len(obj.local_strokes), v2=suffix)

    def _on_object_item_changed(self, item) -> None:
        obj = self.controller.doc.find(item.data(Qt.UserRole))
        if obj is None:
            return
        want = item.checkState() == Qt.Checked
        if want != obj.visible:
            self.controller.set_object_flags(
                obj, tr('显示对象') if want else tr('隐藏对象'), {"visible": want})
            self.canvas.sync_scene()

    def _refresh_selection(self) -> None:
        selected = {o.id for o in self.canvas.selected_objects()}
        with block_signals(self.obj_list):
            for i in range(self.obj_list.count()):
                it = self.obj_list.item(i)
                it.setSelected(it.data(Qt.UserRole) in selected)

    def _on_panel_selection(self) -> None:
        ids = [it.data(Qt.UserRole) for it in self.obj_list.selectedItems()]
        scene = self.canvas.scene()
        with block_signals(scene):
            scene.clearSelection()
            for oid in ids:
                item = self.canvas._items.get(oid)
                if item is not None:
                    item.setSelected(True)
        self.controller.notify_selection()

    # ---------------------------------------------------------------- commands
    def _selected(self):
        return self.canvas.selected_objects()

    def _on_snapshot_restored(self) -> None:
        """快照历史重建/恢复后，补建串联切片与定高文本框溢出状态并刷新页面栏。"""
        doc = self.controller.doc
        for fid in collect_all_flow_ids(doc):
            reflow_flow_chain(doc, fid, self.font_manager)
        for _, obj in doc.iter_all_objects():
            if obj.source.kind == "text":
                fid = str(obj.source.data.get("flow_id", "") or "").strip()
                fh = float(obj.source.data.get("frame_height", 0.0) or 0.0)
                if not fid and fh > 0.0:
                    regenerate_text_object(obj, self.font_manager)
        self._refresh_page_bar()

    def _reflow_affected_flows_in_macro(self, flow_ids) -> None:
        """在当前撤销宏内重排给定 flow_id 的剩余串联链并记录状态变化。"""
        doc = self.controller.doc
        rem_objs = self._chain_objs_for(*flow_ids)
        if not rem_objs:
            return
        pre = {id(o): snapshot_object(o) for o in rem_objs}
        for fid in flow_ids:
            if fid:
                reflow_flow_chain(doc, fid, self.font_manager)
        entries = [(o, pre[id(o)], snapshot_object(o)) for o in rem_objs]
        if entries:
            self.controller.replace_objects(entries, tr("串联重排"))

    def _delete_selected(self) -> None:
        # 笔画编辑模式下 Delete 只删选中的笔画，不删整个对象
        # （想删整个对象先 Esc 退出笔画编辑）
        se = getattr(self, "stroke_editor", None)
        if se is not None and se.active:
            if not se.delete_selected():
                self.statusBar().showMessage(tr("请先点选笔画再删除。"), 3000)
            return
        objs = self._selected()
        refs = self.canvas.selected_references()
        flow_ids = []
        for o in objs:
            if o.source.kind == "text":
                fid = str(o.source.data.get("flow_id", "") or "").strip()
                if fid and fid not in flow_ids:
                    flow_ids.append(fid)
        if flow_ids and objs:
            doc = self.controller.doc
            removed_ids = {id(o) for o in objs}
            surviving = [o for o in self._chain_objs_for(*flow_ids) if id(o) not in removed_ids]
            pre = {id(o): snapshot_object(o) for o in surviving}
            stack = self.controller.undo_stack
            stack.beginMacro(tr("删除"))
            try:
                prepare_flow_head_removal(doc, objs)
                self.controller.remove_objects(objs)
                if refs:
                    self.controller.remove_references(refs)
                for fid in flow_ids:
                    reflow_flow_chain(doc, fid, self.font_manager)
                entries = [(o, pre[id(o)], snapshot_object(o)) for o in surviving]
                if entries:
                    self.controller.replace_objects(entries, tr("串联重排"))
            finally:
                stack.endMacro()
            self.canvas.sync_scene()
            return
        if objs:
            self.controller.remove_objects(objs)
        if refs:
            self.controller.remove_references(refs)

    def _duplicate_selected(self) -> None:
        from ..core.geometry import AffineTransform
        objs = self._selected()
        for o in objs:
            clone = o.clone()
            detach_flow_clone(clone, source_obj=o)
            clone.transform = AffineTransform.translate(5.0, -5.0) @ o.transform
            self.controller.add_object(clone)
        for r in self.canvas.selected_references():
            clone = r.clone()
            clone.transform = AffineTransform.translate(5.0, -5.0) @ r.transform
            self.controller.add_reference(clone)
        if objs:
            self.canvas.sync_scene()

    def _select_all(self) -> None:
        for item in self.canvas._items.values():
            item.setSelected(True)
        for item in self.canvas._ref_items.values():
            item.setSelected(True)

    def _move_z(self, delta: int) -> None:
        for o in self._selected():
            self.controller.move_z(o, delta)
        self.canvas.sync_scene()

    # ------------------------------------------------- 显示/锁定 & 对齐分布
    def _mk_align(self, label: str, mode: str) -> QAction:
        act = QAction(label, self)
        act.triggered.connect(lambda: self._align(mode))
        return act

    def _toggle_visible_selected(self) -> None:
        objs = self._selected()
        if not objs:
            return
        # 以第一个对象的目标状态为准应用到全部
        target = not objs[0].visible
        self.controller.undo_stack.beginMacro(
            tr('显示对象') if target else tr('隐藏对象'))
        for o in objs:
            self.controller.set_object_flags(
                o, tr('显示对象') if target else tr('隐藏对象'), {"visible": target})
        self.controller.undo_stack.endMacro()
        self.canvas.sync_scene()

    def _toggle_lock_selected(self) -> None:
        objs = self._selected()
        if not objs:
            return
        target = not objs[0].locked
        self.controller.undo_stack.beginMacro(
            tr('锁定对象') if target else tr('解锁对象'))
        for o in objs:
            self.controller.set_object_flags(
                o, tr('锁定对象') if target else tr('解锁对象'), {"locked": target})
        self.controller.undo_stack.endMacro()
        self.canvas.sync_scene()

    def _targets(self):
        """对齐/分布的作用对象：书写对象 + 参考图（要求至少两个才对齐）。"""
        objs = self.canvas.selected_models()
        if len(objs) >= 2:
            return objs
        return self._selected() or objs

    def _align(self, mode: str) -> None:
        targets = [m for m in self._targets() if m.visible]
        if len(targets) < 2:
            self.statusBar().showMessage(tr("请先选择至少两个对象再对齐。"), 4000)
            return
        boxes = {id(m): m.world_bbox() for m in targets}
        boxes = {k: b for k, b in boxes.items() if not b.is_empty}
        if len(boxes) < 2:
            return
        if mode in ("left", "hcenter", "right"):
            if mode == "left":
                ref = min(b.x0 for b in boxes.values())
            elif mode == "right":
                ref = max(b.x1 for b in boxes.values())
            else:
                ref = (min(b.x0 for b in boxes.values())
                       + max(b.x1 for b in boxes.values())) / 2.0
        else:
            if mode == "bottom":
                ref = min(b.y0 for b in boxes.values())
            elif mode == "top":
                ref = max(b.y1 for b in boxes.values())
            else:
                ref = (min(b.y0 for b in boxes.values())
                       + max(b.y1 for b in boxes.values())) / 2.0
        from ..core.geometry import AffineTransform
        self.controller.undo_stack.beginMacro(trf('对齐（{v0}）', v0=mode))
        for m in targets:
            b = m.world_bbox()
            if b.is_empty:
                continue
            if mode == "left":
                dx, dy = ref - b.x0, 0.0
            elif mode == "right":
                dx, dy = ref - b.x1, 0.0
            elif mode == "hcenter":
                dx, dy = ref - b.center[0], 0.0
            elif mode == "bottom":
                dx, dy = 0.0, ref - b.y0
            elif mode == "top":
                dx, dy = 0.0, ref - b.y1
            else:  # vcenter
                dx, dy = 0.0, ref - b.center[1]
            if dx == 0.0 and dy == 0.0:
                continue
            self.controller.set_model_transform(
                m, AffineTransform.translate(dx, dy) @ m.transform, tr("对齐"))
        self.controller.undo_stack.endMacro()
        self.canvas.sync_scene()

    def _distribute(self, axis: str) -> None:
        targets = [m for m in self._targets() if m.visible]
        if len(targets) < 3:
            self.statusBar().showMessage(tr("请先选择至少三个对象再分布。"), 4000)
            return
        from ..core.geometry import AffineTransform
        key = (lambda m: m.world_bbox().center[0]) if axis == "h" \
            else (lambda m: m.world_bbox().center[1])
        ordered = sorted(targets, key=key)
        centers = [key(m) for m in ordered]
        lo, hi = centers[0], centers[-1]
        step = (hi - lo) / (len(ordered) - 1)
        self.controller.undo_stack.beginMacro(
            tr('水平分布') if axis == "h" else tr('垂直分布'))
        for i, m in enumerate(ordered):
            want = lo + step * i
            cur = key(m)
            d = want - cur
            if abs(d) < 1e-9:
                continue
            delta = (d, 0.0) if axis == "h" else (0.0, d)
            self.controller.set_model_transform(
                m, AffineTransform.translate(*delta) @ m.transform, tr("分布"))
        self.controller.undo_stack.endMacro()
        self.canvas.sync_scene()

    def _zoom_selection(self) -> None:
        if not self.canvas.zoom_to_selection():
            self.statusBar().showMessage(tr("请先选择对象再缩放到选中。"), 3000)

    # --------------------------------------------------------- 缺字 / 超界
    def _report_missing(self, obj) -> None:
        """若对象排版时跳过了缺字，在状态栏提示（避免用户以为已完整画出）。"""
        lay = obj.meta.get("layout")
        missing = list(getattr(lay, "missing", []) or [])
        # TikZ 文字重排的缺字记在 meta["missing"]（无 layout 对象）
        missing += [c for c in (obj.meta.get("missing") or [])
                    if c not in missing]
        if not missing:
            return
        shown = "".join(missing[:12])
        more = trf(' 等 {v0} 个', v0=len(missing)) if len(missing) > 12 else ""
        self.statusBar().showMessage(
            trf('缺字未绘制：{v0}{v1}（请添加含该字符的字体）', v0=shown, v1=more), 8000)

    def _check_bounds(self, page_indices=None):
        """检查书写对象是否超出页面（默认当前页），返回越界对象列表。"""
        doc = self.controller.doc
        if page_indices is None:
            idxs = [doc.current_page_index]
        else:
            idxs = [int(i) for i in page_indices if 0 <= int(i) < doc.page_count]
        out = []
        for idx in idxs:
            pg = doc.pages[idx]
            pb = pg.page.bbox()
            for o in pg.objects:
                if not o.visible:
                    continue
                b = o.world_bbox()
                if b.is_empty:
                    continue
                if (b.x0 < pb.x0 - 1e-6 or b.y0 < pb.y0 - 1e-6
                        or b.x1 > pb.x1 + 1e-6 or b.y1 > pb.y1 + 1e-6):
                    out.append(o)
        return out

    def _check_bounds_report(self, page_indices=None) -> tuple[list[tuple[int, object]], list[tuple[int, object, str]]]:
        """检查所选页（默认当前页）的页面越界与机器物理行程越界。

        返回 ``(page_oob, travel_oob)``：
        * ``page_oob``: ``[(page_index, obj), ...]``
        * ``travel_oob``: ``[(page_index, obj, detail), ...]``
        """
        doc = self.controller.doc
        if page_indices is None:
            idxs = [doc.current_page_index]
        else:
            idxs = [int(i) for i in page_indices if 0 <= int(i) < doc.page_count]

        page_oob: list[tuple[int, object]] = []
        travel_oob: list[tuple[int, object, str]] = []

        prof = getattr(self.machine_panel.link, "profile", None)
        max_travel = list(getattr(prof, "max_travel", ()) or ()) if prof is not None else []
        max_x = float(max_travel[0]) if len(max_travel) >= 1 and float(max_travel[0]) > 0 else 0.0
        max_y = float(max_travel[1]) if len(max_travel) >= 2 and float(max_travel[1]) > 0 else 0.0
        swap, ix, iy = self._axis_opts()
        lo_x, hi_x = (-max_x, 0.0) if ix else (0.0, max_x)
        lo_y, hi_y = (-max_y, 0.0) if iy else (0.0, max_y)
        tol_p = 1e-6
        tol_m = 1e-3

        for idx in idxs:
            pg = doc.pages[idx]
            page = pg.page
            pb = page.bbox()
            do_rot = doc.should_rotate_page_180(idx)
            anchor = self._start_anchor(page_index=idx, rotate_180=do_rot)
            off_x, off_y = anchor[1] if anchor is not None else (0.0, 0.0)

            for o in pg.objects:
                if not o.visible:
                    continue
                b = o.world_bbox()
                if b.is_empty:
                    continue
                if (b.x0 < pb.x0 - tol_p or b.y0 < pb.y0 - tol_p
                        or b.x1 > pb.x1 + tol_p or b.y1 > pb.y1 + tol_p):
                    page_oob.append((idx, o))

                if max_x > 0 or max_y > 0:
                    corners = [(b.x0, b.y0), (b.x1, b.y0), (b.x0, b.y1), (b.x1, b.y1)]
                    if do_rot:
                        corners = [(page.width - cx, page.height - cy) for cx, cy in corners]
                    mpts = []
                    for cx, cy in corners:
                        mx, my = page_to_machine((cx, cy), page.height, swap, ix, iy)
                        mpts.append((mx + off_x, my + off_y))
                    xs = [p[0] for p in mpts]
                    ys = [p[1] for p in mpts]
                    bad_axes = []
                    if max_x > 0 and (min(xs) < lo_x - tol_m or max(xs) > hi_x + tol_m):
                        bad_axes.append(f"X[{min(xs):.1f}..{max(xs):.1f}]∉[{lo_x:.0f},{hi_x:.0f}]")
                    if max_y > 0 and (min(ys) < lo_y - tol_m or max(ys) > hi_y + tol_m):
                        bad_axes.append(f"Y[{min(ys):.1f}..{max(ys):.1f}]∉[{lo_y:.0f},{hi_y:.0f}]")
                    if bad_axes:
                        travel_oob.append((idx, o, ", ".join(bad_axes)))
        return page_oob, travel_oob

    def _warn_bounds(self, page_indices=None) -> bool:
        """生成/导出前提示页面或机器物理行程越界内容，返回是否应继续。"""
        page_oob, travel_oob = self._check_bounds_report(page_indices=page_indices)
        if not page_oob and not travel_oob:
            return True
        multi = page_indices is not None and len(list(page_indices)) > 1
        lines: list[str] = []
        if page_oob:
            fmt_p = [
                (f"P{idx + 1} {o.name}" if multi else o.name)
                for idx, o in page_oob[:5]
            ]
            more_p = trf(' 等 {v0} 个', v0=len(page_oob)) if len(page_oob) > 5 else ""
            lines.append(trf("超出页面范围：{v0}{v1}", v0="、".join(fmt_p), v1=more_p))
        if travel_oob:
            fmt_t = [
                (f"P{idx + 1} {o.name} ({detail})" if multi else f"{o.name} ({detail})")
                for idx, o, detail in travel_oob[:5]
            ]
            more_t = trf(' 等 {v0} 个', v0=len(travel_oob)) if len(travel_oob) > 5 else ""
            lines.append(trf("超出机器物理行程：{v0}{v1}", v0="、".join(fmt_t), v1=more_t))
        summary = "\n".join(lines)
        if not self.isVisible():
            # 无人值守（测试/批处理）时只记状态栏，不弹模态框
            self.statusBar().showMessage(summary.replace("\n", "；"), 8000)
            return True
        title = tr("内容超出机器行程") if travel_oob and not page_oob else tr("内容超出页面")
        return ask_yes_no(
            self, title,
            trf('{v0}\n\n仍要继续吗？', v0=summary),
            default_yes=True, warning=True)

    # ------------------------------------------------------------ 文本命令
    def _default_font_chain(self) -> list[str]:
        """新建内容的默认字体链：优先上次使用的，其次内置启发式。"""
        saved = [n for n in self.settings.last_font_chain()
                 if self.font_manager.get_entry(n)]
        if saved:
            return saved
        return self._builtin_font_chain()

    def _builtin_font_chain(self) -> list[str]:
        """内置回退链：中文单线字体 + 英文 Hershey。"""
        names: list[str] = []
        for entry in self.font_manager.entries():
            if entry.kind == "stroke-json":
                names.append(entry.name)
                break
        for cand in ("futural", "futuram", "scripts", "cursive"):
            if self.font_manager.get_entry(cand):
                names.append(cand)
                break
        if not names:
            entries = self.font_manager.entries()
            if entries:
                names.append(entries[0].name)
        return names

    def _remember_font_chain(self, names) -> None:
        """记住本次使用的字体链，供下次新建时自动恢复。"""
        names = [n for n in (names or []) if n]
        if names:
            self.settings.set_last_font_chain(names)
            self.settings.sync()

    def _default_text_spec(self) -> TextSpec:
        """为新建文本挑默认回退链：上次使用的字体，或内置启发式。"""
        return TextSpec(text="", font_names=self._default_font_chain(), size=10.0)

    def _new_text(self) -> None:
        spec = self._default_text_spec()
        dlg = TextEditDialog(spec, self.font_manager, self)
        if dlg.exec() != TextEditDialog.Accepted:
            return
        spec = dlg.result_spec()
        fid = str(spec.flow_id or "").strip()
        if not spec.text.strip() and not fid:
            return
        self._remember_font_chain(spec.font_names)
        obj = make_text_object(spec, self.font_manager)
        if not obj.local_strokes and not fid:
            QMessageBox.warning(self, tr("无法生成"), tr("所选字体无法绘制该文本（缺字）。"))
            return
        self._place_object(obj)
        if fid:
            stack = self.controller.undo_stack
            stack.beginMacro(tr("新建文本"))
            try:
                existing = self._chain_objs_for(fid)
                pre = {id(o): snapshot_object(o) for o in existing}
                self.controller.add_object(obj)
                reflow_flow_chain(self.controller.doc, fid, self.font_manager)
                entries = [(o, pre[id(o)], snapshot_object(o)) for o in existing]
                if entries:
                    self.controller.replace_objects(entries, tr("串联重排"))
            finally:
                stack.endMacro()
        else:
            self.controller.add_object(obj)
        self.canvas.sync_scene()
        self.canvas.select_object(obj)
        self._report_missing(obj)

    def _continue_overflow_text(self, src, same_page: bool = False) -> None:
        """点击溢出红 '+' 或菜单时，在下一页或当前页创建接力框并自动续写。"""
        if src is None or src.source.kind != "text":
            return
        doc = self.controller.doc
        src_spec = TextSpec.from_data(src.source.data)
        fid = str(src_spec.flow_id or "").strip()
        need_update_src = False
        src_old = snapshot_object(src)
        if not fid:
            existing_fids = {
                str(o.source.data.get("flow_id", "") or "").strip()
                for _, o in doc.iter_all_objects()
                if o.source.kind == "text"
            }
            n = 1
            while f"flow{n}" in existing_fids:
                n += 1
            fid = f"flow{n}"
            src_spec.flow_id = fid
            src_spec.flow_index = 0
            if src_spec.frame_width <= 0 or src_spec.frame_height <= 0:
                box = src.local_bbox()
                if src_spec.frame_width <= 0:
                    src_spec.frame_width = max(40.0, float(box.width) if not box.is_empty else 80.0)
                if src_spec.frame_height <= 0:
                    src_spec.frame_height = max(30.0, float(box.height) if not box.is_empty else 60.0)
            need_update_src = True

        chain = collect_flow_chain(doc, fid)
        max_idx = max([int(o.source.data.get("flow_index", 0) or 0) for o in chain] + [src_spec.flow_index])
        next_spec = src_spec.clone()
        next_spec.text = ""
        next_spec.flow_id = fid
        next_spec.flow_index = max_idx + 1
        if next_spec.frame_width <= 0:
            next_spec.frame_width = 80.0
        if next_spec.frame_height <= 0:
            next_spec.frame_height = 60.0
        next_obj = make_text_object(next_spec, self.font_manager)

        cur_page_idx = doc.current_page_index
        next_page_idx = cur_page_idx + 1
        need_new_page = (not same_page) and (next_page_idx >= doc.page_count)

        stack = self.controller.undo_stack
        label = tr("在当前页续写") if same_page else tr("续写到下一页")
        stack.beginMacro(label)
        try:
            if need_update_src:
                update_text_object(src, src_spec, self.font_manager, preserve_position=True)
                self.controller.replace_object(src, src_old, snapshot_object(src), "串联主框")
            # 在 src 位置补偿之后再计算接力框位置，避免两页或分栏水平错位
            if same_page:
                sb = src.world_bbox()
                margin = doc.page.margin
                cand_x = sb.x1 + 8.0
                if not sb.is_empty and cand_x + next_spec.frame_width <= doc.page.width - margin + 1.0:
                    next_obj.transform = AffineTransform.translate(cand_x, sb.y1 - next_spec.size * 0.8)
                else:
                    self._place_object(next_obj)
            else:
                # 跨页续写默认对齐源框同一纸面位置，便于连续对齐横线
                next_obj.transform = src.transform
            if not same_page:
                if need_new_page:
                    self.controller.add_page(doc.page.clone(), index=next_page_idx)
                else:
                    self.controller.switch_page(next_page_idx)
            self.controller.add_object(next_obj)
            pre_chain = {id(o): snapshot_object(o) for o in collect_flow_chain(doc, fid)}
            reflowed = reflow_flow_chain(doc, fid, self.font_manager)
            changed = [(o, pre_chain[id(o)], snapshot_object(o)) for o in reflowed if id(o) in pre_chain]
            if changed:
                self.controller.replace_objects(changed, tr("串联重排"))
        finally:
            stack.endMacro()

        self.canvas.sync_scene()
        self.canvas.select_object(next_obj)
        self._refresh_page_bar()

    def _commit_chain_changes(
        self,
        entries: list,
        flow_ids: list[str],
        label: str,
        *,
        merge_key: str = "",
    ) -> None:
        """提交串联链修改，并在链尾接力页全空时自动清理空白末页（整步合并撤销）。"""
        doc = self.controller.doc
        empty_pages = sorted(
            {p for fid in flow_ids if fid for p in find_empty_tail_flow_pages(doc, fid)},
            reverse=True,
        )
        if not empty_pages:
            self.controller.replace_objects(entries, label, merge_key=merge_key or None)
            return
        stack = self.controller.undo_stack
        stack.beginMacro(label)
        try:
            self.controller.replace_objects(entries, label)
            for p_idx in empty_pages:
                if doc.page_count > 1 and 0 < p_idx < doc.page_count:
                    self.controller.remove_page(p_idx)
        finally:
            stack.endMacro()
        self._refresh_page_bar()
        self.statusBar().showMessage(
            trf("已自动清理 {v0} 页尾部空白页", v0=len(empty_pages)), 4000)

    def _new_linked_text(self) -> None:
        """为选中文本框（或当前页已有串联链）创建下一个串联接力文本框。"""
        doc = self.controller.doc
        sel_texts = [o for o in self._selected() if o.source.kind == "text"]
        src = sel_texts[0] if sel_texts else None
        if src is None:
            for o in doc.objects:
                if o.source.kind == "text" and str(o.source.data.get("flow_id", "") or "").strip():
                    src = o
                    break
        if src is not None:
            self._continue_overflow_text(src, same_page=True)
            return
        spec = self._default_text_spec()
        spec.frame_width = min(120.0, max(40.0, doc.page.width - 2 * doc.page.margin))
        spec.frame_height = min(80.0, max(30.0, doc.page.height - 2 * doc.page.margin))
        spec.flow_id = "flow1"
        spec.flow_index = 0
        obj = make_text_object(spec, self.font_manager)
        self._place_object(obj)
        self.controller.add_object(obj)
        self.canvas.sync_scene()
        self.canvas.select_object(obj)

    def _edit_text(self) -> None:
        """编辑当前选中对象的源内容（文本/公式/Markdown/LaTeX/TikZ/SVG 通用）。

        此前只对纯文本对象生效，选了 Markdown/公式等点「编辑文本」毫无
        反应。现按来源类型分派到对应编辑器（等价于双击对象）；静态图形
        无可编辑源内容时给出说明。
        """
        objs = self._selected()
        if not objs or len(objs) > 1:
            msg = (tr('请先选择一个对象（文本/公式/Markdown/SVG 等）。')
                   if not objs else tr('请只选择一个对象再编辑。'))
            if self.isVisible():
                QMessageBox.information(self, tr("编辑内容"), msg)
            else:
                self.statusBar().showMessage(msg, 5000)
            return
        self._edit_object(objs[0])

    def _edit_object(self, obj) -> None:
        """按对象来源类型打开对应编辑器（供菜单与双击复用）。"""
        kind = obj.source.kind
        if kind == "text":
            spec = TextSpec.from_data(obj.source.data)
            dlg = TextEditDialog(spec, self.font_manager, self)
            if dlg.exec() != TextEditDialog.Accepted:
                return
            new_spec = dlg.result_spec()
            self._remember_font_chain(new_spec.font_names)
            old_fid = str(spec.flow_id or "").strip()
            new_fid = str(new_spec.flow_id or "").strip()
            rel_objs = self._chain_objs_for(old_fid, new_fid)
            if obj not in rel_objs:
                rel_objs.append(obj)
            pre = {id(o): snapshot_object(o) for o in rel_objs}

            # 先更新自身并补偿位置，再把样式同步给同链其它框，避免 old_align 被提前覆写
            if new_fid and old_fid == new_fid and new_spec.text != spec.text:
                styled = new_spec.clone()
                styled.text = spec.text
                update_text_object(obj, styled, self.font_manager, preserve_position=True)
                sync_flow_style(self.controller.doc, new_fid, new_spec)
                apply_flow_text_edit(self.controller.doc, obj, new_spec.text, self.font_manager)
            else:
                update_text_object(obj, new_spec, self.font_manager, preserve_position=True)
                if new_fid:
                    sync_flow_style(self.controller.doc, new_fid, new_spec)
                    reflow_flow_chain(self.controller.doc, new_fid, self.font_manager)
                if old_fid and old_fid != new_fid:
                    reflow_flow_chain(self.controller.doc, old_fid, self.font_manager)
            entries = [(o, pre[id(o)], snapshot_object(o)) for o in rel_objs]
            self._commit_chain_changes(
                entries,
                [f for f in (old_fid, new_fid) if f],
                tr("编辑文本"),
            )
            self.canvas.sync_scene()
            self._report_missing(obj)
        elif kind in (SOURCE_MARKDOWN, SOURCE_EQUATION, SOURCE_SVG,
                      SOURCE_LATEX, SOURCE_TIKZ, SOURCE_PDF, SOURCE_DXF):
            self._edit_content(obj)
        elif supports_perturb(obj):
            # 静态/矢量图形：直接打开扰动面板（手绘线条效果）
            self._perturb_selected()
        else:
            QMessageBox.information(
                self, tr("编辑对象"),
                trf('「{v0}」是静态图形，无可编辑的源内容。\n可拖动/缩放/旋转，或使用扰动菜单。', v0=obj.name))

    def _edit_content(self, obj) -> None:
        """重新打开富内容对话框编辑（Markdown/公式/SVG/PDF/DXF）。"""
        kind = obj.source.kind
        ui_kind = {SOURCE_MARKDOWN: KIND_MARKDOWN, SOURCE_EQUATION: KIND_EQUATION,
                   SOURCE_SVG: KIND_SVG, SOURCE_LATEX: KIND_LATEX,
                   SOURCE_TIKZ: KIND_TIKZ, SOURCE_PDF: KIND_PDF,
                   SOURCE_DXF: KIND_DXF}.get(kind, KIND_MARKDOWN)
        dlg = ContentDialog(self.font_manager, initial_kind=ui_kind, parent=self)
        dlg.load_from_object(obj)
        if dlg.exec() != ContentDialog.Accepted:
            return
        payload = dlg.payload()
        if kind == SOURCE_MARKDOWN:
            self._remember_font_chain(payload.data.get("font_names"))
        new_obj = self._build_content_object(
            payload, imported=self._dialog_cached_import(dlg, payload),
        )
        if new_obj is None or not new_obj.local_strokes:
            return
        before = snapshot_object(obj)
        obj.source = new_obj.source
        obj.local_strokes = new_obj.local_strokes
        obj.name = new_obj.name
        # 继承新源的渲染缓存与缺字提示（否则首次调扰动要重新编译）
        from ..content.builder import transfer_render_cache
        transfer_render_cache(new_obj, obj)
        self.controller.replace_object(obj, before, snapshot_object(obj),
                                       "编辑内容")
        self.canvas.sync_scene()
        self._report_missing(obj)

    def _on_object_activated(self, obj) -> None:
        """双击对象 → 打开属性/内容编辑器（文本=文本编辑对话框）。"""
        self.canvas.select_object(obj)
        self._edit_object(obj)

    def _edit_selected_text_dialog(self) -> None:
        """回车/F2：把唯一选中的文本对象交给文本编辑对话框。"""
        objs = [o for o in self._selected() if o.source.kind == "text"]
        if len(objs) == 1:
            self._edit_object(objs[0])

    #: 宽度手柄拖动中重排的最小间隔(ms)。大表格一次重排可达数十毫秒，
    #: 每个鼠标移动事件都重排会明显卡顿；限流后最多 ~25 次/秒，且松手时
    #: 一定套用最后一次宽度（_flush_frame_resize），不会提交到陈旧宽度。
    _FRAME_REFLOW_MS = 40

    def _chain_objs_for(self, *flow_ids: str):
        """收集给定一个或多个 ``flow_id`` 涉及的全文档去重对象列表。"""
        seen: set[int] = set()
        out = []
        for fid in flow_ids:
            fid = str(fid or "").strip()
            if not fid:
                continue
            for o in collect_flow_chain(self.controller.doc, fid):
                if id(o) not in seen:
                    seen.add(id(o))
                    out.append(o)
        return out

    def _on_text_frame_resizing(self, obj, width: float) -> None:
        """文本框宽度手柄拖动中：按新宽度重排（限流，松手统一入撤销栈）。"""
        self._queue_frame_reflow(obj, "text", width)

    def _on_text_frame_height_resizing(self, obj, height: float) -> None:
        """文本框底缘高度手柄拖动中：按新高度上限重排（限流，松手统一入撤销栈）。"""
        self._queue_frame_reflow(obj, "text_h", height)

    def _on_table_frame_resizing(self, obj, width: float) -> None:
        """表格宽度手柄拖动中：改 Markdown 表格宽并重排单元格（限流）。

        与文本框宽度同一手感；宽度写进 ``style.table_width``（0=内容自适应）。
        """
        if obj.source.kind != SOURCE_MARKDOWN:
            return
        self._queue_frame_reflow(obj, "table", width)

    def _on_frame_resize_begin(self, obj) -> None:
        """拖动文本框边缘手柄前：若该框属于串联链，快照整链以便松手整步撤销。"""
        self._frame_dirty = False
        if obj.source.kind == "text":
            fid = str(obj.source.data.get("flow_id", "") or "").strip()
            if fid:
                chain = self._chain_objs_for(fid)
                self._frame_chain_snaps = [(o, snapshot_object(o)) for o in chain]
                return
        self._frame_chain_snaps = None

    def _queue_frame_reflow(self, obj, kind: str, size_val: float) -> None:
        """把「按新宽高重排」限流到与重排耗时匹配的节奏。

        鼠标拖动产生的移动事件远多于屏幕刷新帧：每次都同步重排（表格可达
        数十毫秒）会堆积成卡顿。这里只在距上次应用足够久时立即重排，否则
        记下最新值、用单次定时器延后合并——期间多次拖动只重排一次。间隔
        下限 40ms（~25 次/秒）；上次重排更慢时按其 1.25 倍顺延，避免大表
        格连续重排把事件循环打满（松手时 _flush_frame_resize 一定套用最后
        一次尺寸，不会提交到陈旧值）。
        """
        self._frame_ref = (obj, kind, float(size_val))
        now = time.monotonic()
        elapsed = (now - self._frame_last_apply) * 1000.0
        required = max(self._FRAME_REFLOW_MS, self._frame_last_cost * 1.25)
        if elapsed >= required:
            self._apply_frame_reflow()
            return
        if self._frame_timer is None:
            self._frame_timer = QTimer(self)
            self._frame_timer.setSingleShot(True)
            self._frame_timer.timeout.connect(self._apply_frame_reflow)
        self._frame_timer.start(max(1, int(required - elapsed)))

    def _apply_frame_reflow(self) -> None:
        ref = self._frame_ref
        if ref is None:
            return
        obj, kind, val = ref
        t0 = time.monotonic()
        self._frame_last_apply = t0
        if kind == "table":
            self._reflow_table(obj, val)
        elif kind == "text_h":
            self._reflow_text_height(obj, val)
        else:
            self._reflow_text(obj, val)
        self._frame_dirty = True
        self._frame_last_cost = (time.monotonic() - t0) * 1000.0

    def _flush_frame_resize(self, model=None, pending=None) -> bool:
        """松手：立刻套用最后一次尺寸并重排串联链，保证撤销快照拿到最终全链状态。"""
        if self._frame_timer is not None:
            self._frame_timer.stop()
        self._apply_frame_reflow()
        self._frame_ref = None
        dirty = self._frame_dirty
        self._frame_dirty = False
        snaps = self._frame_chain_snaps
        self._frame_chain_snaps = None
        if model is not None and model.source.kind == "text":
            fid = str(model.source.data.get("flow_id", "") or "").strip()
            if fid and snaps:
                has_t = (pending is not None and pending != model.transform)
                if not dirty and not has_t:
                    return True
                reflow_flow_chain(self.controller.doc, fid, self.font_manager)
                label = tr("调整串联文本框")
                stack = self.controller.undo_stack
                stack.beginMacro(label)
                try:
                    if has_t:
                        self.controller.set_model_transform(model, pending, label)
                    entries = [(o, pre, snapshot_object(o)) for o, pre in snaps]
                    self.controller.replace_objects(entries, label)
                    for p_idx in find_empty_tail_flow_pages(self.controller.doc, fid):
                        if self.controller.doc.page_count > 1:
                            self.controller.remove_page(p_idx)
                finally:
                    stack.endMacro()
                self._refresh_page_bar()
                self.canvas.sync_scene()
                return True
        self.canvas.sync_scene()
        return False

    def _reflow_text(self, obj, width: float) -> None:
        spec = TextSpec.from_data(obj.source.data)
        spec.frame_width = max(0.0, float(width))
        update_text_object(obj, spec, self.font_manager)
        fid = str(spec.flow_id or "").strip()
        if fid:
            chain = collect_flow_chain(self.controller.doc, fid)
            if len(chain) <= 6:
                reflow_flow_chain(self.controller.doc, fid, self.font_manager)
                for co in chain:
                    self.canvas.sync_object(co)
                return
        # 拖动中只同步这一个对象：全场景 sync 会把参考图等无关 item 也
        # update() 一遍，触发整视口重绘——每次重排多付一帧大图 blit，
        # 拖宽手柄时表现为可感的卡顿。松手时 flush 里补全量同步。
        self.canvas.sync_object(obj)

    def _reflow_text_height(self, obj, height: float) -> None:
        spec = TextSpec.from_data(obj.source.data)
        spec.frame_height = max(0.0, float(height))
        update_text_object(obj, spec, self.font_manager)
        fid = str(spec.flow_id or "").strip()
        if fid:
            chain = collect_flow_chain(self.controller.doc, fid)
            if len(chain) <= 6:
                reflow_flow_chain(self.controller.doc, fid, self.font_manager)
                for co in chain:
                    self.canvas.sync_object(co)
                return
        self.canvas.sync_object(obj)

    def _reflow_table(self, obj, width: float) -> None:
        if obj.source.kind != SOURCE_MARKDOWN:
            return
        data = obj.source.data
        style = dict(data.get("style") or {})
        style["table_width"] = max(0.0, float(width))
        data["style"] = style
        regenerate_content_object(obj, self.font_manager)
        self.canvas.sync_object(obj)

    # ------------------------------------------------------- 文字属性面板
    def _text_object_top_left(self, obj) -> tuple[float, float]:
        """获取文本对象左上角页面坐标 (min_x, max_y)，与画布拖动垂线同口径；空对象回退平移。"""
        pt = object_world_top_left(obj)
        if pt is not None:
            return pt
        return (float(obj.transform.e), float(obj.transform.f))

    def _sync_text_props(self) -> None:
        """选中单个文本对象时显示属性区并回填其参数与左上角坐标；否则隐藏。"""
        objs = [o for o in self._selected() if o.source.kind == "text"]
        if len(objs) != 1:
            self.text_props.setVisible(False)
            return
        try:
            spec = TextSpec.from_data(objs[0].source.data)
        except Exception:
            self.text_props.setVisible(False)
            return
        self.text_props.setVisible(True)
        self.text_props.set_from_spec(
            spec,
            pos_xy=self._text_object_top_left(objs[0]),
            locked=bool(objs[0].locked),
        )

    # --------------------------------------------------------- 笔画编辑工具
    def _build_stroke_editor(self) -> None:
        """构造笔画编辑会话与画布浮动操作条（进入模式时显示）。"""
        from .stroke_editor import StrokeEditor
        se = StrokeEditor(self.canvas)
        se.commit_stroke = self._commit_stroke_edit
        se.delete_stroke = self._delete_stroke
        se.commit_strokes = self._commit_strokes_edit
        se.delete_strokes = self._delete_strokes
        se.requestExit.connect(self._exit_stroke_edit)
        self.canvas.stroke_editor = se
        self.stroke_editor = se

        from PySide6.QtWidgets import QToolButton
        bar = QWidget(self.canvas.viewport())
        h = QHBoxLayout(bar)
        h.setContentsMargins(6, 4, 6, 4)
        h.setSpacing(4)
        # 浮动条不接收焦点：点按钮后键盘焦点仍留在画布上，Esc 才能退出
        bar.setFocusPolicy(Qt.NoFocus)
        self._bend_btn = QToolButton(bar)
        self._bend_btn.setFocusPolicy(Qt.NoFocus)
        self._bend_btn.setText(tr("弯折"))
        self._bend_btn.setCheckable(True)
        self._bend_btn.setToolTip(
            tr("弯折模式：拖动笔画上的点做局部扭曲（衰减半径≈字号的 1/3）"))
        self._bend_btn.toggled.connect(
            lambda on: se.set_bend_mode(on))
        h.addWidget(self._bend_btn)
        dl = QToolButton(bar)
        dl.setFocusPolicy(Qt.NoFocus)
        dl.setText(tr("删除笔画"))
        dl.clicked.connect(self._delete_selected_stroke)
        h.addWidget(dl)
        done = QToolButton(bar)
        done.setFocusPolicy(Qt.NoFocus)
        done.setText(tr("完成"))
        done.setToolTip(tr("退出笔画编辑（Esc）"))
        done.clicked.connect(self._exit_stroke_edit)
        h.addWidget(done)
        tip_btn = QToolButton(bar)
        tip_btn.setFocusPolicy(Qt.NoFocus)
        tip_btn.setText("?")
        tip_btn.setToolTip(
            tr("笔画编辑：鼠标下的笔画自动高亮，点击选中；拖动笔画请按在"
            "笔画线上（空白处拖动=框选，Shift 追加）；拖动即移动，"
            "按在笔画旁空白处的角点上缩放、上方手柄旋转（单选）；"
            "Delete 删除选中；勾选「弯折」后拖点扭曲。Esc 退出。"))
        h.addWidget(tip_btn)
        self._stroke_bar = bar
        # 配色取自主题语义色（深/浅色主题及热切换都跟随，不再硬编码浅色）
        self._restyle_stroke_bar()
        bar.hide()
        # 浮条是视口浮动控件：QAbstractScrollArea 滚动的 blit 会把它挪出
        # 视口（平移/缩放后飘到画布外）——注册锚定位置，滚动后自动复位
        self.canvas.register_overlay(bar, QPoint(10, 10))

    def _toggle_stroke_edit(self, checked: bool) -> None:
        if checked:
            objs = self._selected()
            if not objs:
                self.act_stroke_edit.setChecked(False)
                self.statusBar().showMessage(
                    tr("请先选择一个对象，再进入笔画编辑。"), 4000)
                return
            if self.stroke_editor is None:
                self._build_stroke_editor()
            se = self.stroke_editor
            se.attach(objs[0])
            self.canvas.setDragMode(QGraphicsView.NoDrag)
            self.canvas.viewport().setCursor(Qt.CrossCursor)
            self._stroke_bar.adjustSize()
            self._stroke_bar.move(10, 10)
            self._stroke_bar.show()
            self.statusBar().showMessage(
                tr("笔画编辑：点击/框选笔画，拖拽移动/缩放/旋转，Delete 删除，Esc 退出（悬停浮条 ? 查看详解）"),
                6000)
        else:
            self._exit_stroke_edit()

    def _exit_stroke_edit(self) -> None:
        if self.stroke_editor is not None and self.stroke_editor.active:
            self.stroke_editor.detach()
            self.canvas.setDragMode(QGraphicsView.RubberBandDrag)
            self.canvas.viewport().unsetCursor()
            self._stroke_bar.hide()
            self.canvas.viewport().update()
        if self.act_stroke_edit.isChecked():
            with block_signals(self.act_stroke_edit):
                self.act_stroke_edit.setChecked(False)

    # 这些来源的笔画由源内容重新生成（调扰动/换种子/打开项目都会重渲染），
    # 手工编辑必须记进编辑层，否则会被重生成冲刷掉
    _REGENERATED_KINDS = ("text", "markdown", "equation", "latex", "svg", "tikz", "pdf", "dxf")

    def _record_stroke_edit(self, obj, index, *, local_stroke=None,
                            delete: bool = False, display_len: int = 0) -> None:
        """记录一次手工笔画编辑（删除或改动），供对象重生成后重新施加。

        由源内容重新生成的对象（文本/富内容）走 :mod:`content.stroke_edits`
        编辑层；静态/自由矢量对象沿用 ``base_strokes`` 缓存。
        """
        if obj.source.kind in self._REGENERATED_KINDS:
            if delete:
                _record_stroke_delete(obj.source.data, index, display_len)
            elif local_stroke is not None:
                _record_stroke_modify(obj.source.data, index, local_stroke,
                                      display_len)
            return
        self._sync_stroke_edit_base(obj, index, local_stroke=local_stroke,
                                    delete=delete)

    def _commit_stroke_edit(self, obj, index, local_stroke) -> None:
        """把一次笔画手势写回对象（撤销入栈，一次手势=一步）。"""
        old = snapshot_object(obj)
        strokes = [s.clone() for s in obj.local_strokes]
        if 0 <= index < len(strokes):
            self._record_stroke_edit(obj, index, local_stroke=local_stroke,
                                     display_len=len(strokes))
            strokes[index] = local_stroke
        obj.local_strokes = strokes
        self.controller.replace_objects(
            [(obj, old, snapshot_object(obj))], tr("编辑笔画"),
            merge_key=f"stroke-edit:{obj.id}:{index}")
        self.canvas.sync_scene()

    def _delete_stroke(self, obj, index) -> None:
        old = snapshot_object(obj)
        strokes = [s.clone() for s in obj.local_strokes]
        if 0 <= index < len(strokes):
            self._record_stroke_edit(obj, index, delete=True,
                                     display_len=len(strokes))
            strokes.pop(index)
        obj.local_strokes = strokes
        self.controller.replace_objects(
            [(obj, old, snapshot_object(obj))], tr("删除笔画"))
        self.canvas.sync_scene()

    def _commit_strokes_edit(self, obj, indices, locals_) -> None:
        """批量改动选中笔画（框选后拖动）：一次手势=一步撤销。"""
        old = snapshot_object(obj)
        strokes = [s.clone() for s in obj.local_strokes]
        n = len(strokes)
        pairs = [(i, lc) for i, lc in zip(indices, locals_) if 0 <= i < n]
        if not pairs:
            return
        for i, lc in pairs:
            self._record_stroke_edit(obj, i, local_stroke=lc, display_len=n)
            strokes[i] = lc
        obj.local_strokes = strokes
        self.controller.replace_objects(
            [(obj, old, snapshot_object(obj))], tr("编辑笔画"),
            merge_key=f"stroke-edit:{obj.id}:{','.join(str(i) for i, _ in pairs)}")
        self.canvas.sync_scene()

    def _delete_strokes(self, obj, indices) -> None:
        """批量删除选中笔画（框选后 Delete）：一次=一步撤销。

        按下标**从大到小**删除，前列下标不受影响；编辑层记录同理。
        """
        old = snapshot_object(obj)
        strokes = [s.clone() for s in obj.local_strokes]
        changed = False
        for i in sorted(set(int(x) for x in indices), reverse=True):
            if 0 <= i < len(strokes):
                self._record_stroke_edit(obj, i, delete=True,
                                         display_len=len(strokes))
                strokes.pop(i)
                changed = True
        if not changed:
            return
        obj.local_strokes = strokes
        self.controller.replace_objects(
            [(obj, old, snapshot_object(obj))], tr("删除笔画"))
        self.canvas.sync_scene()

    @staticmethod
    def _sync_stroke_edit_base(obj, index, local_stroke=None,
                               delete: bool = False) -> None:
        """静态/自由矢量对象：笔画编辑要同步写回「原始笔画」缓存。

        扰动重算一律从 ``base_strokes`` 出发——不同步的话，用户编辑完
        笔画后一调扰动参数，编辑就被静默回退（数据丢失感）。
        """
        base = obj.source.data.get(BASE_STROKES_KEY)
        if base is None or not (0 <= index < len(base)):
            return
        if delete:
            base.pop(index)
        elif local_stroke is not None:
            base[index] = _strokes_to_data([local_stroke])[0]

    def _delete_selected_stroke(self) -> None:
        se = self.stroke_editor
        if se is not None and se.active:
            if not se.delete_selected():
                self.statusBar().showMessage(tr("请先点选一条笔画。"), 3000)

    def _on_text_props_changed(self) -> None:
        """属性面板改动 → 覆盖写回选中文本对象（即改即得，可撤销）。"""
        objs = [o for o in self._selected() if o.source.kind == "text"]
        if not objs:
            return
        obj = objs[0]
        vals = self.text_props.values()
        field = self.text_props.last_field
        # 位置微调：仅平移变换，不重排文本也不改变手写随机扰动；
        # 锁定对象禁止移动，且只按当前改动的单轴计算位移以避免未动轴被小数位截断挪歪
        if field in ("pos_x", "pos_y"):
            if obj.locked:
                self._sync_text_props()
                return
            cur_x, cur_y = self._text_object_top_left(obj)
            dx = (float(vals["pos_x"]) - cur_x) if field == "pos_x" else 0.0
            dy = (float(vals["pos_y"]) - cur_y) if field == "pos_y" else 0.0
            if abs(dx) < 1e-6 and abs(dy) < 1e-6:
                return
            from ..core.geometry import AffineTransform
            new_t = AffineTransform.translate(dx, dy) @ obj.transform
            self._applying_text_props = True
            try:
                self.controller.set_transform(
                    obj,
                    new_t,
                    tr("移动文本"),
                    merge_key=f"text-pos:{obj.id}",
                )
                self.canvas.sync_scene()
            finally:
                self._applying_text_props = False
            return
        spec = TextSpec.from_data(obj.source.data)
        # 覆盖语义：新值直接覆盖旧值（字体=重写回退链首位，其余顺延）
        if vals["font"]:
            spec.font_names = ([vals["font"]]
                               + [n for n in spec.font_names
                                  if n != vals["font"]])
        fid = str(spec.flow_id or "").strip()
        spec.size = vals["size"]
        spec.char_spacing = vals["char_spacing"]
        spec.line_spacing = vals["line_spacing"]
        spec.frame_width = vals["frame_width"]
        spec.fixed_line_height = vals["fixed_line_height"]
        spec.frame_height = vals["frame_height"]
        rel_objs = self._chain_objs_for(fid)
        if obj not in rel_objs:
            rel_objs.append(obj)
        pre = {id(o): snapshot_object(o) for o in rel_objs}
        label, key = tr("修改文字属性"), field or "props"
        update_text_object(obj, spec, self.font_manager, preserve_position=True)
        if fid:
            if field not in ("frame_width", "frame_height"):
                sync_flow_style(self.controller.doc, fid, spec)
            reflow_flow_chain(self.controller.doc, fid, self.font_manager)
        entries = [(o, pre[id(o)], snapshot_object(o)) for o in rel_objs]
        self._commit_chain_changes(
            entries,
            [fid] if fid else [],
            label,
            merge_key=f"text-props:{obj.id}:{key}",
        )
        self.canvas.sync_scene()

    def _import_font(self) -> None:
        self.font_panel._import()

    # ------------------------------------------------------------ 富内容
    def _insert_content(self, kind: str) -> None:
        dlg = ContentDialog(self.font_manager, initial_kind=kind, parent=self,
                            default_font_chain=self._default_font_chain())
        if dlg.exec() != ContentDialog.Accepted:
            return
        payload = dlg.payload()
        if kind == KIND_MARKDOWN:
            self._remember_font_chain(payload.data.get("font_names"))
        try:
            obj = self._build_content_object(
                payload, imported=self._dialog_cached_import(dlg, payload),
            )
        except Exception as exc:
            QMessageBox.critical(self, tr("插入失败"), str(exc))
            return
        if obj is None or not obj.local_strokes:
            QMessageBox.warning(self, tr("无内容"), tr("未能生成任何笔画。"))
            return
        self._place_object(obj)
        self.controller.add_object(obj)
        self.canvas.sync_scene()
        self.canvas.select_object(obj)
        self._report_missing(obj)

    @staticmethod
    def _dialog_cached_import(dlg, payload):
        fn = getattr(dlg, "cached_import", None)
        return fn(payload) if callable(fn) else None

    def _build_content_object(self, payload, imported=None):
        d = payload.data
        if payload.kind == KIND_MARKDOWN:
            style = MarkdownStyle(size=float(d.get("size", 4.0)),
                                  char_spacing=float(d.get("char_spacing", 0.0)),
                                  wrap_width=float(d.get("wrap_width", 120.0)),
                                  table_width=float(d.get("table_width", 0.0)),
                                  table_end_jitter=float(
                                      d.get("table_end_jitter", 0.5)),
                                  table_overshoot=float(
                                      d.get("table_overshoot", 0.6)),
                                  table_row_jitter=float(
                                      d.get("table_row_jitter", 0.0)),
                                  table_col_jitter=float(
                                      d.get("table_col_jitter", 0.0)))
            return make_markdown_object(
                d.get("text", ""), self.font_manager,
                font_names=d.get("font_names"),
                style=style,
                perturb=PerturbParams.from_data(d.get("perturb")),
            )
        if payload.kind == KIND_EQUATION:
            return make_equation_object(
                d.get("latex", ""), float(d.get("size", 6.0)),
                perturb=PerturbParams.from_data(d.get("perturb")),
                # 公式中链上画得出的字符用本软件字体重排（手写字迹）
                font_names=d.get("font_names") or None,
                manager=self.font_manager,
                text_scale=float(d.get("text_scale", 1.0) or 1.0))
        if payload.kind == KIND_LATEX:
            from ..content.builder import make_latex_object
            return make_latex_object(d.get("source", ""),
                                     d.get("target_width"),
                                     font_names=d.get("font_names") or None,
                                     manager=self.font_manager)
        if payload.kind == KIND_TIKZ:
            from ..content.builder import make_tikz_object
            # 节点文字用所选本软件字体重排（用户自己的手写字迹）
            return make_tikz_object(
                d.get("source", ""), d.get("target_width"),
                font_names=d.get("font_names") or None,
                manager=self.font_manager,
                text_scale=float(d.get("text_scale", 1.0) or 1.0))
        if payload.kind == KIND_SVG:
            path = d.get("path", "")
            if not path:
                raise ValueError(tr("未选择 SVG 文件"))
            return make_svg_object(
                path, d.get("target_width"),
                wobble_amplitude=float(d.get("wobble_amplitude", 0.0)),
                wobble_wavelength=float(d.get("wobble_wavelength", 20.0)),
                perturb=PerturbParams.from_data(d.get("perturb")),
                imported=imported,
            )
        if payload.kind == KIND_PDF:
            path = d.get("path", "")
            if not path:
                raise ValueError(tr("未选择 PDF 文件"))
            return make_pdf_object(
                path,
                page_index=int(d.get("page_index", 0) or 0),
                target_width_mm=d.get("target_width"),
                wobble_amplitude=float(d.get("wobble_amplitude", 0.0)),
                wobble_wavelength=float(d.get("wobble_wavelength", 20.0)),
                perturb=PerturbParams.from_data(d.get("perturb")),
                text_mode=str(d.get("text_mode", "auto") or "auto"),
                font_names=d.get("font_names") or None,
                manager=self.font_manager,
                text_scale=float(d.get("text_scale", 1.0) or 1.0),
                imported=imported,
            )
        if payload.kind == KIND_DXF:
            path = d.get("path", "")
            if not path:
                raise ValueError(tr("未选择 CAD DXF 文件"))
            return make_dxf_object(
                path,
                target_width_mm=d.get("target_width"),
                unit_override=d.get("unit_override"),
                layers=d.get("layers"),
                wobble_amplitude=float(d.get("wobble_amplitude", 0.0)),
                wobble_wavelength=float(d.get("wobble_wavelength", 20.0)),
                perturb=PerturbParams.from_data(d.get("perturb")),
                imported=imported,
            )
        return None

    def _place_object(self, obj) -> None:
        """把新对象放到页面左上；若与已有内容重叠则级联错开，避免叠在一起。"""
        from ..core.geometry import AffineTransform
        page = self.controller.doc.page
        box = obj.local_bbox()
        if box.is_empty:
            return
        base_x = page.margin - box.x0
        base_y = page.height - page.margin - box.y1
        step = 8.0
        x, y = base_x, base_y
        for _ in range(40):
            candidate = AffineTransform.translate(x, y)
            new_box = BBox.from_points(
                candidate.apply(p) for p in _box_corners(box))
            if not self._overlaps_existing(new_box):
                obj.transform = candidate
                return
            x += step
            y -= step
            if x + box.x1 > page.width - page.margin or y + box.y0 < page.margin:
                x, y = base_x, base_y       # 回绕，仍重叠就接受（避免无限循环）
                step = max(step * 0.5, 2.0)
                if step <= 2.0:
                    break
        obj.transform = AffineTransform.translate(base_x, base_y)

    def _overlaps_existing(self, new_box: BBox) -> bool:
        for o in self.controller.doc.objects:
            if not o.visible:
                continue
            b = o.world_bbox()
            if b.is_empty:
                continue
            if (new_box.x0 < b.x1 and new_box.x1 > b.x0
                    and new_box.y0 < b.y1 and new_box.y1 > b.y0):
                return True
        return False

    # ------------------------------------------------------------ 扰动命令
    def _text_objects(self):
        return [o for o in self._selected() if o.source.kind == "text"]

    def _perturbable_objects(self):
        """所有支持扰动的选中对象（文本 + 矢量/静态图形）。"""
        return [o for o in self._selected() if supports_perturb(o)]

    def _perturb_selected(self) -> None:
        """打开扰动对话框：文本复用文本编辑器的扰动页签，矢量用独立面板。"""
        objs = self._perturbable_objects()
        if not objs:
            QMessageBox.information(
                self, tr("手写扰动"),
                tr("请先选择一个对象（文本或矢量图形均可）。"))
            return
        obj = objs[0]
        fid = str(obj.source.data.get("flow_id", "") or "").strip() if obj.source.kind == "text" else ""
        rel_objs = self._chain_objs_for(fid) if fid else [obj]
        if obj not in rel_objs:
            rel_objs.append(obj)
        pre = {id(o): snapshot_object(o) for o in rel_objs}
        if obj.source.kind == "text":
            spec = TextSpec.from_data(obj.source.data)
            dlg = TextEditDialog(spec, self.font_manager, self)
            dlg.tabs.setCurrentWidget(dlg.perturb_panel)  # 直接切到扰动页签
            if dlg.exec() != TextEditDialog.Accepted:
                return
            new_spec = dlg.result_spec()
            update_text_object(obj, new_spec, self.font_manager, preserve_position=True)
            new_fid = str(new_spec.flow_id or "").strip()
            if new_fid:
                sync_flow_style(self.controller.doc, new_fid, new_spec)
                for co in rel_objs:
                    if co is not obj:
                        apply_perturb(co, new_spec.perturb, self.font_manager)
                reflow_flow_chain(self.controller.doc, new_fid, self.font_manager)
        else:
            params = resolve_perturb(obj) or PerturbParams()
            from .perturb_panel import PerturbDialog
            hint = object_perturb_size_hint(obj)
            mode = perturb_mode_for_object(obj)
            dlg = PerturbDialog(params, title=trf('手写扰动 — {v0}', v0=obj.name),
                                size_hint=hint, parent=self, mode=mode)
            if dlg.exec() != PerturbDialog.Accepted:
                return
            apply_perturb(obj, dlg.result_params(), self.font_manager)
        entries = [(o, pre[id(o)], snapshot_object(o)) for o in rel_objs]
        fids = [fid] if (obj.source.kind == "text" and fid) else []
        self._commit_chain_changes(entries, fids, tr("调整手写扰动"))
        self._load_global_perturb_from(obj)
        self.canvas.sync_scene()

    def _reseed_selected(self) -> None:
        """换随机种子，重新渲染选中对象（保持其它参数不变），可撤销。"""
        objs = self._perturbable_objects()
        if not objs:
            return
        flow_ids = []
        for o in objs:
            if o.source.kind == "text":
                f = str(o.source.data.get("flow_id", "") or "").strip()
                if f and f not in flow_ids:
                    flow_ids.append(f)
        rel_objs = list(objs)
        seen = {id(o) for o in rel_objs}
        for o in self._chain_objs_for(*flow_ids):
            if id(o) not in seen:
                seen.add(id(o))
                rel_objs.append(o)
        pre = {id(o): snapshot_object(o) for o in rel_objs}
        for o in objs:
            p = resolve_perturb(o)
            if p is None:
                continue
            if not p.enabled:
                p = PerturbParams.natural(object_perturb_size_hint(o), seed=p.seed)
            p.seed = (p.seed * 1103515245 + 12345) % (2 ** 31)
            apply_perturb(o, p, self.font_manager)
        for fid in flow_ids:
            reflow_flow_chain(self.controller.doc, fid, self.font_manager)
        entries = [(o, pre[id(o)], snapshot_object(o)) for o in rel_objs]
        self.controller.replace_objects(entries, tr("重新随机"))
        self._load_global_perturb_from(objs[-1])
        self.canvas.sync_scene()

    def _clear_perturb(self) -> None:
        objs = self._perturbable_objects()
        if not objs:
            return
        off = PerturbParams(enabled=False)
        flow_ids = []
        for o in objs:
            if o.source.kind == "text":
                f = str(o.source.data.get("flow_id", "") or "").strip()
                if f and f not in flow_ids:
                    flow_ids.append(f)
        rel_objs = list(objs)
        seen = {id(o) for o in rel_objs}
        for o in self._chain_objs_for(*flow_ids):
            if id(o) not in seen:
                seen.add(id(o))
                rel_objs.append(o)
        pre = {id(o): snapshot_object(o) for o in rel_objs}
        for o in objs:
            apply_perturb(o, off, self.font_manager)
        for fid in flow_ids:
            reflow_flow_chain(self.controller.doc, fid, self.font_manager)
        entries = [(o, pre[id(o)], snapshot_object(o)) for o in rel_objs]
        self.controller.replace_objects(entries, tr("清除扰动"))
        self._load_global_perturb_from(objs[-1])
        self.canvas.sync_scene()

    # --------------------------------------------------- 全局面板 ↔ 选中对象
    def _perturb_size_hint(self, obj) -> float:
        """扰动「尺寸提示」：文本/Markdown/公式取真实字号，矢量取稳健参考尺度。"""
        return object_perturb_size_hint(obj)

    def _load_global_perturb_from(self, obj, *, mode: str | None = None) -> None:
        """把对象当前的扰动参数回填到全局面板（切换选择时调用）。"""
        p = resolve_perturb(obj)
        if p is None:
            return
        target_mode = mode if mode is not None else perturb_mode_for_object(obj)
        self.global_perturb.set_mode(target_mode)
        self.global_perturb.set_size_hint(self._perturb_size_hint(obj))
        self.global_perturb.set_params(p)

    # ------------------------------------------------------------ 文件命令
    def _window_title(self) -> str:
        name = Path(self.project_path).name if self.project_path else tr('未命名')
        mark = " *" if self._dirty else ""
        return trf('{v0}{v1} — WriterStudio', v0=name, v1=mark)

    def _update_title(self) -> None:
        self.setWindowTitle(self._window_title())

    def _mark_dirty(self) -> None:
        if not self._dirty:
            self._dirty = True
            self._update_title()
        self._recovery_armed = True       # 本次会话写过/该管快照了
        self._recovery_timer.start()      # 有未保存修改 → 开始定期快照

    def _mark_clean(self) -> None:
        self._dirty = False
        self._update_title()
        self._recovery_timer.stop()
        # 只有本次会话建立的快照才在这里清：启动时 _mark_clean 会把
        # 上次异常退出留下的快照删掉，用户就再也没机会恢复它了
        if self._recovery_armed:
            recovery.clear()
            self._recovery_armed = False

    def _autosave_recovery(self) -> None:
        """定期把未保存的文档写进恢复文件（意外终止后可找回）。"""
        if not self._dirty:
            self._recovery_timer.stop()
            return
        # 大项目快照可能阻塞串口发送，作业运行时跳过本轮，保留定时器。
        if self.machine_panel.link.state is LinkState.RUNNING:
            return
        if not any(pg.objects or pg.references for pg in self.controller.doc.pages):
            return
        # 恢复快照省略完整撤销历史日志，减小大文档周期写盘体积与卡顿
        recovery.write(self._collect_project(include_history=False))

    def maybe_offer_recovery(self) -> bool:
        """启动时若有异常退出留下的快照，问一句是否恢复。

        只由程序入口（``writerstudio/__main__.py``）在 ``show()`` 之后调用，
        窗口构造与测试都不触发弹窗。返回是否恢复。
        """
        if not recovery.exists():
            return False
        from PySide6.QtWidgets import QMessageBox
        snap = recovery.newest()
        where = trf('\n\n快照文件：{v0}', v0=snap) if snap is not None else ""
        if not ask_yes_no(
            self, tr("恢复未保存的文档"),
            tr("检测到上次异常退出时未保存的内容，是否恢复？")
            + where
            + tr("\n（选「否」将丢弃该快照，不影响已保存的项目文件）"),
            default_yes=True,
        ):
            recovery.clear()
            return False
        try:
            _, project = recovery.load_with_path(unlink_corrupt=True)
        except Exception as exc:
            QMessageBox.warning(self, tr("恢复失败"), str(exc))
            return False
        self._apply_project(project, force_load_params=True)
        self._set_current_path(None)      # 恢复到未命名文档，另存为准
        self._mark_dirty()                # 仍是未保存状态
        self.statusBar().showMessage(tr("已恢复上次未保存的内容，请另存为项目文件"),
                                     8000)
        return True

    def _collect_project(self, *, include_history: bool = True) -> ProjectData:
        """把当前界面状态汇总为项目数据（可选包含撤销历史日志）。"""
        dirs = [str(d) for d in getattr(self.font_manager, "_extra_dirs", [])]
        return ProjectData(
            document=self.controller.doc,
            machine_config=self.machine_panel.current_config(),
            start_point=self.machine_panel.current_start_point(),
            search_dirs=dirs,
            metadata={},
            # 撤销历史日志（已撤销的 redo 分支随保存丢弃，与文档一致）
            history=self.controller.saved_history() if include_history else [],
            history_pool=self.controller.saved_history_pool() if include_history else None,
        )

    def _apply_project(
        self,
        project: ProjectData,
        *,
        force_load_params: bool = False,
    ) -> int:
        # 先恢复外部字体目录，再做按需重生成（缺笔画/旧版缺框几何时重渲染）
        self._loaded_ready = False
        self._auto_register_send_pending = False
        self._origin_job_pending = False
        added_fonts = 0
        for d in project.search_dirs:
            try:
                added_fonts += self.font_manager.add_search_dir(d)
            except Exception:
                pass
        if added_fonts > 0:
            self.font_panel.refresh()
        n = regenerate_all(project, self.font_manager, only_missing=True)
        self.controller.set_document(project.document)
        # 撤销历史日志重建（当前文档 = 最终状态，跳过首次重放与重复场景信号）
        self.controller.rebuild_history(
            project.history, project.history_pool, emit_replaced=False)
        # 始终保留文件内参数供用户在「参数」页按需手动载入
        self._loaded_file_machine_params = (
            project.machine_config.clone(),
            project.start_point.clone(),
        )
        self.machine_panel.set_has_file_params(True)
        # 按参数读取策略决定是否覆盖当前机器参数与写字起点（崩溃恢复强制载入快照内参数）；
        # 无论何种策略，本机硬件禁用指令黑名单只做并集保留，绝不被旧项目文件清空
        if force_load_params or self.machine_panel.param_load_mode() == PARAM_MODE_FILE:
            local_fc = self.machine_panel.current_config().forbidden_commands
            next_cfg = project.machine_config.clone()
            next_cfg.forbidden_commands = merge_forbidden_commands(
                local_fc, next_cfg.forbidden_commands
            )
            self.machine_panel.config = next_cfg
            self.machine_panel.start_point = project.start_point.clone()
            self.machine_panel._apply_config_to_ui()
        else:
            # 保留当前面板上的参数与起点：同步控件当前值并仅重画画布坐标标记
            self.machine_panel.config = self.machine_panel.current_config()
        # 轴基线对齐到刚加载的描述：项目里的起点数据按项目自己的轴描述
        # 存的，下面的 _on_machine_config_changed 只刷新显示，不得把已加载
        # 的数据当作「旧描述」再做一次换算
        self._axis_state = self._axis_opts()
        self._on_machine_config_changed()
        self.canvas.fit_page()
        self._loaded_ready = True
        return n

    def _on_param_load_mode_changed(self, mode: str) -> None:
        """参数读取策略变更时立即落盘，确保下次打开项目生效。"""
        self.settings.set_param_load_mode(mode)
        self.settings.sync()

    def _apply_loaded_file_machine_params(self) -> None:
        """用户主动点击「从当前文件载入参数」时应用当前打开项目里保存的参数。"""
        pair = getattr(self, "_loaded_file_machine_params", None)
        if not pair:
            return
        cfg, sp = pair
        local_fc = self.machine_panel.current_config().forbidden_commands
        next_cfg = cfg.clone()
        next_cfg.forbidden_commands = merge_forbidden_commands(
            local_fc, next_cfg.forbidden_commands
        )
        self.machine_panel.config = next_cfg
        self.machine_panel.start_point = sp.clone()
        self.machine_panel._apply_config_to_ui()
        self._axis_state = self._axis_opts()
        self._on_machine_config_changed()
        self.statusBar().showMessage(tr("已从当前项目文件载入机器参数"), 4000)

    def _confirm_discard(self) -> bool:
        """有未保存修改时询问；返回 True 表示可以继续。

        以下情形直接放行，避免模态框在无人值守时阻塞：
          * ``confirm_on_close`` 被显式关闭（测试/自动化）
          * 窗口未显示
        """
        if not self._dirty or not self.confirm_on_close or not self.isVisible():
            return True
        choice = ask_save_discard_cancel(
            self, tr("未保存的修改"),
            tr("当前项目有未保存的修改，是否保存？"))
        if choice == "save":
            return self._save_project()
        return choice == "discard"

    def _new_project(self) -> None:
        if not self._confirm_discard():
            return
        self._auto_register_send_pending = False
        self._origin_job_pending = False
        w, h = self.settings.page_size((297.0, 210.0))
        doc = Document(page=PageSpec(width=w, height=h,
                                     margin=self.settings.page_margin(10.0),
                                     preset_name=self.settings.page_preset_name("")))
        self.controller.set_document(doc)
        self._loaded_file_machine_params = None
        self.machine_panel.set_has_file_params(False)
        self._set_current_path(None)
        self._mark_clean()
        self.canvas.fit_page()
        self.statusBar().showMessage(tr("已新建项目"), 3000)

    def _open_project(self) -> None:
        start_dir = filedialog.start_dir()
        path, _ = QFileDialog.getOpenFileName(
            self, tr("打开文件"), start_dir,
            trf('项目与 G-code (*{v0} *.gcode *.nc *.ngc);;WriterStudio 项目 (*{v0});;G-code 文件 (*.gcode *.nc *.ngc);;所有文件 (*)', v0=FILE_SUFFIX))
        if not path:
            return
        if is_gcode_path(path):
            self._open_gcode_path(path)
            return
        if not self._confirm_discard():
            return
        self._load_project_path(path)

    def _open_gcode_dialog(self) -> None:
        """打开外部 G-code 文件并在独立编辑器窗口中预览/编辑/发送。"""
        start_dir = filedialog.start_dir()
        path, _ = QFileDialog.getOpenFileName(
            self, tr("打开 G-code 文件"), start_dir,
            tr("G-code 文件 (*.gcode *.nc *.ngc);;所有文件 (*)"))
        if not path:
            return
        self._open_gcode_path(path)

    def _open_gcode_path(self, path: str, *, show_dialog: bool = True) -> bool:
        """加载指定的 `.gcode` / `.nc` / `.ngc` 文件并打开预览编辑器窗口。"""
        try:
            text = load_gcode_file(path)
        except Exception as exc:
            QMessageBox.critical(self, tr("打开失败"), f"{path}\n\n{exc}")
            return False
        prof = getattr(self.machine_panel.link, "profile", None)
        accel_xy = float(getattr(prof, "accel_xy", 0.0) or 0.0) if prof else 0.0
        parsed = parse_gcode(text, accel_xy=accel_xy)
        dlg = GCodeEditorDialog(
            text=text,
            file_path=path,
            parsed=parsed,
            send_callback=self._send_raw_gcode,
            machine_panel=self.machine_panel,
            parent=self,
        )
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        self._gcode_editors.append(dlg)
        dlg.finished.connect(
            lambda _res, d=dlg: self._gcode_editors.remove(d)
            if d in self._gcode_editors else None
        )
        self.settings.add_recent_file(path)
        filedialog.remember(path)
        self._rebuild_recent_menu()
        self.statusBar().showMessage(
            trf('已打开 G-code：{v0}（{v1} 条指令，绘制 {v2:.1f} mm）',
                v0=Path(path).name, v1=parsed.command_count, v2=parsed.draw_length),
            5000,
        )
        if show_dialog:
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        return True

    def _load_project_path(self, path: str, *, interactive: bool = True) -> bool:
        try:
            project = load_project(path)
        except Exception as exc:
            if interactive:
                QMessageBox.critical(self, tr("打开失败"), f"{path}\n\n{exc}")
            else:
                self.statusBar().showMessage(trf("打开失败：{v0}", v0=exc), 6000)
            return False
        # 先查是否被其他活实例打开，再登记本实例锁，避免先 claim 覆盖或取消误占锁
        self._warn_if_shared(path, interactive=interactive)
        n = self._apply_project(project)
        self._set_current_path(path)
        self._mark_clean()
        self.settings.add_recent_file(path)
        self.settings.set_last_dir(str(Path(path).parent))
        self._rebuild_recent_menu()
        msg = trf('已打开 {v0}', v0=Path(path).name)
        if n:
            msg += trf('（重新生成 {v0} 个对象）', v0=n)
        if self.machine_panel.param_load_mode() == PARAM_MODE_FILE:
            msg += tr("（已读取文件参数）")
        else:
            msg += tr("（保留上次参数）")
        self.statusBar().showMessage(msg, 4000)
        return True

    def _set_current_path(self, path: str | None) -> None:
        """切换当前项目文件：更新多实例登记与磁盘指纹（供保存前比对）。"""
        old = self.project_path
        if old and old != path:
            filelock.release(old)
        self.project_path = path
        if path:
            filelock.claim(path)
            self._file_stamp = FileStamp.of(path)
        else:
            self._file_stamp = None

    def _warn_if_shared(self, path: str, *, interactive: bool = True) -> None:
        """同一文件已被别的活实例打开时提醒一句（后保存的会整份覆盖）。"""
        who = filelock.others(path)
        if not who:
            return
        pids = "、".join(str(w.get("pid")) for w in who[:3])
        if not interactive or not self.isVisible():
            self.statusBar().showMessage(
                trf('提示：「{v0}」已在另一个实例（PID {v1}）中打开', v0=Path(path).name, v1=pids),
                8000,
            )
            return
        QMessageBox.warning(
            self, tr("该文件已在另一个实例中打开"),
            trf('「{v0}」已被另一个 WriterStudio 实例（PID {v1}）打开。\n\n两个实例各编各的，后保存的那份会整份覆盖先保存的——建议只留一个实例编辑这个文件。\n\n万一被覆盖：未保存的改动会定期快照到\n{v2}（recovery-<PID>.wsproj），可从最新一份快照里找回。', v0=Path(path).name, v1=pids, v2=recovery.home_dir()))

    def _save_project(self) -> bool:
        if not self.project_path:
            return self._save_project_as()
        path = self.project_path
        while True:
            try:
                save_project(path, self._collect_project(),
                             expect=self._file_stamp)
            except ExternalChangeError as exc:
                choice = self._ask_external_change(exc)
                if choice == "overwrite":
                    self._file_stamp = None    # 用户明确要覆盖：跳过守卫重试
                    continue
                if choice == "save_as":
                    return self._save_project_as()
                if choice == "reload":
                    return self._load_project_path(str(exc.path))
                return False
            except Exception as exc:
                QMessageBox.critical(self, tr("保存失败"), str(exc))
                return False
            break
        self._set_current_path(path)
        self._mark_clean()
        try:
            self.controller.undo_stack.setClean()   # 保存后撤销栈基准点=当前，
            # 否则「保存→改动→撤销回保存态」标题栏仍显示未保存标记
        except Exception:
            pass
        self.settings.add_recent_file(self.project_path)
        self.settings.set_last_dir(str(Path(self.project_path).parent))
        self._rebuild_recent_menu()
        self.statusBar().showMessage(trf('已保存 {v0}', v0=Path(self.project_path).name), 3000)
        return True

    def _ask_external_change(self, exc: ExternalChangeError) -> str:
        """文件被外部改过：问是覆盖、另存还是改用磁盘上那份。

        返回 ``"overwrite"`` / ``"save_as"`` / ``"reload"`` / ``"cancel"``。
        """
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(tr("文件已被外部修改"))
        box.setText(
            trf('「{v0}」在打开之后被别的程序或实例改过，直接保存会把对方写进去的内容整份覆盖。\n\n磁盘上的版本：{v1}（{v2:.2f} MB）\n内存里的版本：{v3:.2f} MB', v0=exc.path.name, v1=exc.actual.mtime_text(), v2=exc.actual.size / 1e6, v3=exc.expected.size / 1e6))
        overwrite = box.addButton(tr("覆盖保存"), QMessageBox.ButtonRole.DestructiveRole)
        save_as = box.addButton(tr("另存为…"), QMessageBox.ButtonRole.ActionRole)
        reload_btn = box.addButton(tr("重新载入磁盘版本"), QMessageBox.ButtonRole.ActionRole)
        box.addButton(tr("取消"), QMessageBox.ButtonRole.RejectRole)
        box.setInformativeText(
            tr("「重新载入磁盘版本」会丢弃内存中的内容")
            + (tr('（包括当前未保存的改动）') if self._dirty else "") + tr("。"))
        box.exec()
        clicked = box.clickedButton()
        if clicked is overwrite:
            return "overwrite"
        if clicked is save_as:
            return "save_as"
        if clicked is reload_btn:
            return "reload"
        return "cancel"

    def _save_project_as(self) -> bool:
        default = self.project_path or trf('未命名{v0}', v0=FILE_SUFFIX)
        path, _ = QFileDialog.getSaveFileName(
            self, tr("另存为"), filedialog.path_for(default),
            trf('WriterStudio 项目 (*{v0});;所有文件 (*)', v0=FILE_SUFFIX))
        if not path:
            return False
        if not path.lower().endswith(FILE_SUFFIX):
            path += FILE_SUFFIX
        # 路径变了：以新文件当前的指纹为基准（同名文件已存在时另存对话框
        # 已经问过覆盖），否则会拿旧文件的指纹去比对，误报「外部修改」
        self._set_current_path(path)
        return self._save_project()

    def _page_setup(self) -> None:
        page = self.controller.doc.page
        dlg = PageSetupDialog(page, self.page_presets,
                              guide_visible=self.canvas.show_page_guide,
                              parent=self,
                              on_rotate=self._rotate_page,
                              duplex_mode=self.controller.doc.duplex_rotate_mode)
        if dlg.exec() != PageSetupDialog.Accepted:
            return
        g_fn = getattr(dlg, "result_guide", None)
        guide = (g_fn() if callable(g_fn)
                 else (dict(page.guide) if isinstance(page.guide, dict) else None))
        d_fn = getattr(dlg, "result_duplex_mode", None)
        new_duplex = (
            d_fn() if callable(d_fn)
            else self.controller.doc.duplex_rotate_mode
        )
        new = PageSpec(dlg.result_width(), dlg.result_height(),
                       dlg.result_margin(), dlg.result_preset_name(),
                       guide=guide)
        self.canvas.show_page_guide = dlg.guide_visible()
        self.act_toggle_guide.setChecked(self.canvas.show_page_guide)
        # 对话框内可能已实时旋转过页面（自带完整撤销宏）。旧值必须在对话框
        # 关闭后重新读取，否则一次 Ctrl+Z 只撤回页面尺寸、内容仍是转过的。
        cur = self.controller.doc.page
        old = cur.clone()
        page_changed = (old != new)
        duplex_changed = (new_duplex != self.controller.doc.duplex_rotate_mode)
        marker_q_old = None
        if page_changed and self.machine_panel.start_point.pen_marker is not None:
            marker_q_old = self._machine_to_page(
                self.machine_panel.start_point.pen_marker)
        if page_changed and duplex_changed:
            self.controller.undo_stack.beginMacro(tr("页面设置"))
            try:
                self.controller.set_page(old, new)
                self.controller.set_duplex_rotate_mode(new_duplex)
            finally:
                self.controller.undo_stack.endMacro()
        elif page_changed:
            self.controller.set_page(old, new)
        elif duplex_changed:
            self.controller.set_duplex_rotate_mode(new_duplex)
        if marker_q_old is not None:
            self.machine_panel.start_point.pen_marker = \
                self._page_to_machine(marker_q_old)
        self.settings.set_page_size(new.width, new.height)
        self.settings.set_page_margin(new.margin)
        self.settings.set_page_preset_name(new.preset_name)
        self.canvas._update_scene_rect()
        self.canvas.fit_page()
        if duplex_changed:
            self._update_canvas_origin_marker()
            self._refresh_pen_marker_canvas()
        self._refresh_page_bar()
        self.statusBar().showMessage(
            trf('页面：{v0:.0f}×{v1:.0f} mm', v0=new.width, v1=new.height)
            + (trf('（{v0}）', v0=new.preset_name) if new.preset_name else ""), 4000)

    def _toggle_page_guide(self, checked: bool) -> None:
        self.canvas.show_page_guide = bool(checked)
        self.canvas.viewport().update()

    def _toggle_rulers(self, checked: bool) -> None:
        on = bool(checked)
        self.canvas.show_rulers = on
        self.settings.set_show_rulers(on)

    def _rotate_page(self, direction: str) -> None:
        """把纸张连同全部内容（对象、参考层）一起旋转，保持版面相对关系。

        旋转以纸面中心为轴并重新归一化到新页面原点，因此内容不会转出纸外；
        整组操作（含新页面尺寸）合并为**一条**撤销记录。

        书写坐标按固定映射（机械原点 = 纸张左上角）在生成时换算，因此
        旋转纸张**不再改写轴映射**——内容转了方向，机器仍从左上角原点
        出发书写，机械原点标注也始终钉在左上角。
        """
        page = self.controller.doc.page
        rot, new_w, new_h = page_rotation(direction, page.width, page.height)
        label = tr(ROTATE_LABELS.get(direction, direction))
        objs = list(self.controller.doc.objects)
        refs = list(self.controller.doc.references)
        # 起点标记是纸面上的物理参考点：纸转它也转，否则校准锚点漂移
        marker_q_old = None
        if self.machine_panel.start_point.pen_marker is not None:
            marker_q_old = self._machine_to_page(
                self.machine_panel.start_point.pen_marker)

        self.controller.undo_stack.beginMacro(trf('旋转纸张（{v0}）', v0=label))
        for o in objs:
            self.controller.set_model_transform(o, rot @ o.transform, tr("旋转纸张"))
        for r in refs:
            self.controller.edit_reference(
                r, tr("旋转纸张"), {"transform": rot @ r.transform})
        self.controller.set_page(
            page.clone(),
            page.rotated(direction),
            trf('旋转纸张（{v0}）', v0=label))
        self.controller.undo_stack.endMacro()

        if marker_q_old is not None:
            self.machine_panel.start_point.pen_marker = self._page_to_machine(
                rot.apply(marker_q_old))

        self.canvas._update_scene_rect()
        self.canvas.fit_page()
        self._on_machine_config_changed()
        self.settings.set_page_size(new_w, new_h)
        self.statusBar().showMessage(
            trf('已{v0}旋转纸张（{v1:.0f}×{v2:.0f} mm）', v0=label, v1=new_w, v2=new_h), 5000)

    # ------------------------------------------------------------ 参考层
    def _add_reference_image(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("添加参考图片"), filedialog.start_dir(),
            tr("图片 (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp *.gif);;所有文件 (*)"))
        if not path:
            return
        self._add_reference(path, KIND_IMAGE)

    def _add_reference_svg(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("添加参考 SVG"), filedialog.start_dir(),
            tr("SVG (*.svg *.svgz);;所有文件 (*)"))
        if not path:
            return
        self._add_reference(path, REF_KIND_SVG)

    def _add_reference_pdf(self) -> None:
        from PySide6.QtWidgets import QInputDialog
        path, _ = QFileDialog.getOpenFileName(
            self, tr("添加参考 PDF"), filedialog.start_dir(),
            tr("PDF 文档 (*.pdf);;所有文件 (*)"))
        if not path:
            return
        page_idx = 0
        try:
            from ..content.pdf_import import pdf_page_count
            total = pdf_page_count(path)
            if total > 1:
                num, ok = QInputDialog.getInt(
                    self, tr("选择 PDF 页码"),
                    trf("该 PDF 共 {v0} 页，请输入要作为参考底图的页码：", v0=total),
                    1, 1, total,
                )
                if not ok:
                    return
                page_idx = num - 1
        except Exception:
            pass
        self._add_reference(path, REF_KIND_PDF, page_index=page_idx)

    def _add_reference(self, path: str, kind: str,
                       page_index: int = 0) -> None:
        try:
            ref = make_reference_from_file(path, kind=kind,
                                           page_index=page_index)
        except Exception as exc:
            QMessageBox.critical(self, tr("添加参考图失败"), str(exc))
            return
        # 默认缩放到页边距内并居中
        page = self.controller.doc.page
        fit_reference_to_box(ref, page.margin_bbox(), align="center", margin=2.0)
        self.controller.add_reference(ref)
        self.reference_panel.refresh()
        self.reference_panel.select_ref(ref)
        self.canvas.select_reference(ref)
        filedialog.remember(path)
        self.statusBar().showMessage(trf('已添加参考图：{v0}', v0=Path(path).name), 4000)

    def _on_reference_activated(self, ref) -> None:
        """双击参考图：选中并聚焦到面板（可改透明度/适应/删除）。"""
        self.reference_panel.refresh()
        self.reference_panel.select_ref(ref)
        self.reference_dock.show()
        self.reference_dock.raise_()

    # ------------------------------------------------------------ 写字起点
    #
    # 起点标记统一以**机器坐标**存储在 ``start_point.pen_marker``
    # （标记即起点），也即「内容开始书写时笔头应处的物理位置」：
    #   * 「读取当前笔位作为起点」= 取机器坐标写入起点并落标记（校准模式下
    #     等价于重做校准，标记不动）；
    #   * 「手动标记起点」= 画布单击写入起点并落标记，之后可拖动标记微调；
    #   * 「移动到标记起点」= 直接 G0 到该机器坐标。
    # 生成 G-code 时由 :meth:`_start_anchor` 把该起点解析成「内容页面锚点 +
    # 机器系偏移」，使内容从标定笔位开始写（而非恒从纸张左上角）。
    def _pen_marker_machine(self):
        return self.machine_panel.start_point.pen_marker

    def _axis_opts(self) -> tuple[bool, bool, bool]:
        """坐标轴修正选项（对调/反转，来自机器面板「坐标轴」组）。"""
        cfg = self._machine_config()
        return (bool(getattr(cfg, "swap_xy", False)),
                bool(getattr(cfg, "invert_x", False)),
                bool(getattr(cfg, "invert_y", False)))

    def _page_to_machine(self, p):
        """页面坐标 → 机器坐标（固定映射 + 坐标轴对调/反转，正向）。

        机械原点恒在纸张左上角，轴修正只改方向不挪原点；拾取/拖动标记
        的换算与生成 G-code 同一条（:func:`page_to_machine`）。
        """
        page = self.controller.doc.page
        swap, ix, iy = self._axis_opts()
        return page_to_machine(p, page.height, swap, ix, iy)

    def _machine_to_page(self, m):
        """机器坐标 → 页面坐标（:func:`_page_to_machine` 的逆）。

        带对调时与正向不同（不可用同一函数往返），标记显示、机械原点
        标注用本函数。
        """
        page = self.controller.doc.page
        swap, ix, iy = self._axis_opts()
        return machine_to_page(m, page.height, swap, ix, iy)

    def _is_active_page_rotated_180(self) -> bool:
        """当前活跃页是否开启了双面 180° 导出旋转。"""
        return self.controller.doc.should_rotate_page_180()

    def _canvas_page_to_machine(self, p):
        """画布视角坐标 → 机器坐标（180° 导出页自动与画布正向编辑对齐）。"""
        page = self.controller.doc.page
        if self._is_active_page_rotated_180():
            p = (page.width - p[0], page.height - p[1])
        return self._page_to_machine(p)

    def _machine_to_canvas_page(self, m):
        """机器坐标 → 画布视角坐标（180° 导出页将原点与红点显示在对角）。"""
        p = self._machine_to_page(m)
        if self._is_active_page_rotated_180():
            page = self.controller.doc.page
            p = (page.width - p[0], page.height - p[1])
        return p

    def _pen_marker_page(self, marker_m):
        if marker_m is None:
            return None
        return self._machine_to_canvas_page(marker_m)

    def _on_machine_config_changed(self) -> None:
        """起点模式/坐标变化：重画起点标记与机械原点标注。"""
        self._reglue_marker_on_axis_change()
        self._refresh_pen_marker_canvas()
        self._update_canvas_origin_marker()

    def _reglue_marker_on_axis_change(self) -> None:
        """轴映射（对调/反转）变化时，把起点数据整体换算到新轴描述。

        对调/反转只是换一种描述机器轴的方式，纸没动、笔位校准标定的
        物理对应关系也不该动。起点标记（``pen_marker``）与校准记录的
        机器读数（``start.point``）都是**旧描述下的机器坐标**，必须一起
        换算到新描述，否则：

        * 标记的画布显示跳到别处（甚至页面外），参考点失效；
        * 更隐蔽的是校准读数不换算——校准平移 = 读数 − 标记映射，标记
          换算了而读数没换，平移被破坏，写出来的内容整体错位（错位量
          = 同一物理点在新旧描述下的读数差，对调时可达几十毫米），
          画布上却看不出任何异常，薄边距处表现为部分出纸。
        """
        cfg = self._machine_config()
        new_opts = (bool(cfg.swap_xy), bool(cfg.invert_x), bool(cfg.invert_y))
        old_opts = self._axis_state
        self._axis_state = new_opts
        if old_opts is None or old_opts == new_opts:
            return
        # 轴映射变更后使挂起的旧发送请求失效，并在初始化完成后标脏项目
        self._origin_job_pending = False
        self._auto_register_send_pending = False
        sp = self.machine_panel.start_point
        if sp.pen_marker is None:
            if self._loaded_ready:
                self._mark_dirty()
            return
        page = self.controller.doc.page
        h = page.height

        def rebase(c):
            return page_to_machine(machine_to_page(c, h, *old_opts),
                                   h, *new_opts)

        sp.pen_marker = rebase(sp.pen_marker)
        sp.point = rebase(sp.point)
        self.machine_panel._update_start_summary()
        self._mark_dirty()

    def _on_machine_profile(self, prof) -> None:
        """连接探测到固件能力档案：持久化，供下次会话直接复用。"""
        try:
            self.settings.set_machine_profile_data(prof.to_data())
        except Exception:
            pass

    def _restore_machine_profile(self) -> None:
        """把上次会话的机器档案回填到 link（仅用于耗时估算）。

        面板上的「固件参数」只在真正连上机器并探测完成后显示——回填的
        旧档案属于估算用的缓存，不代表当前连的是同一台机器。
        """
        from ..machine.profile import MachineProfile
        data = self.settings.machine_profile_data()
        if not data:
            return
        try:
            prof = MachineProfile.from_data(data)
        except Exception:
            return
        self.machine_panel.link.profile = prof

    def _refresh_pen_marker_canvas(self) -> None:
        """按固定映射，把起点标记（机器坐标）重绘到正确页面位置。"""
        marker = self._pen_marker_machine()
        if marker is None:
            self.canvas.set_pen_marker(None)
            return
        self.canvas.set_pen_marker(self._pen_marker_page(marker))

    def _update_canvas_origin_marker(self) -> None:
        """机械原点标注：未旋转时钉在纸张左上角；180° 双面导出页显示在画布右下角。

        圆点位置与 X/Y 轴箭头均经画布视角逆映射算出，保证用户在正向编辑
        画布时看到的物理台面原点与倒放纸张后的实际机位一致。
        """
        pos = self._machine_to_canvas_page((0.0, 0.0))
        xd = tuple(b - a for a, b in zip(pos, self._machine_to_canvas_page((1.0, 0.0))))
        yd = tuple(b - a for a, b in zip(pos, self._machine_to_canvas_page((0.0, 1.0))))
        self.canvas.set_machine_origin(pos, xd, yd)

    def _read_machine_pos(self):
        """取机器当前机械坐标 (x, y)（mm），没有则返回 None。"""
        pos = self.machine_panel.machine_pos()
        if pos is None and self.machine_panel.link.status is not None:
            pos = self.machine_panel.link.status.pos
        if pos is None:
            return None
        return (float(pos[0]), float(pos[1]))

    def _set_start_from_machine(self, marker_m, message: str = "") -> None:
        """把机器坐标写入写字起点，并在画布同一位置落起点标记。"""
        self.machine_panel.start_point.pen_marker = marker_m
        self.machine_panel.set_start_point(MODE_CANVAS, marker_m[0], marker_m[1])
        # 起点变了 → origin_offset 变了 → 原点标注也要跟着挪
        self._on_machine_config_changed()
        if message:
            self.statusBar().showMessage(message, 5000)
        self._mark_dirty()

    def _on_read_pen_as_start(self) -> None:
        """读取机器笔头当前位置并作为写字起点（异步等一次状态回报）。

        全程只操作状态栏提示，不弹模态框；串口异常就地消化——
        槽里抛未捕获异常会让整个应用直接退出（PySide6 行为）。
        """
        pos = self._read_machine_pos()
        if pos is not None:
            self._apply_read_pen(pos)
            return
        link = self.machine_panel.link
        if link.connected:
            self._pen_read_pending = True
            try:
                link.request_status()
            except Exception as exc:
                self._pen_read_pending = False
                self.statusBar().showMessage(trf('读取失败：{v0}', v0=exc), 5000)
                return
            self.statusBar().showMessage(tr("正在读取笔头位置…"), 2000)
        else:
            self.statusBar().showMessage(
                tr("未连接机器：请先连接，或点「手动标记起点」"), 5000)

    def _apply_read_pen(self, pos) -> None:
        """把读到的笔位落到起点上。

        若已处于**笔位校准**模式：用户是让笔停到标记处再点读取，因此这里
        等价于重做一次校准——保持标记不动、用新笔位刷新标定（回归：此前
        会退回画布模式并把标记移到笔位，校准被静默丢弃、起点位置随之改变）。
        否则按画布模式把标记移到笔位。
        """
        if self.machine_panel.start_point.mode == MODE_REGISTERED:
            self._register_pen_at(pos)
            return
        self._set_start_from_machine(
            pos, trf('已把笔头当前位置 ({v0:.1f}, {v1:.1f}) mm 设为写字起点', v0=pos[0], v1=pos[1]))

    def _on_machine_status_for_marker(self, status) -> None:
        # 校准请求优先（保持标记不动）
        if self._pen_register_pending:
            pos = getattr(status, "pos", None)
            if pos is None:
                return
            self._pen_register_pending = False
            self._register_pen_at((float(pos[0]), float(pos[1])))
            return
        if not self._pen_read_pending:
            return
        pos = getattr(status, "pos", None)
        if pos is None:
            return
        self._pen_read_pending = False
        self._apply_read_pen((float(pos[0]), float(pos[1])))

    def _on_register_pen(self) -> None:
        """以当前笔位校准标记：**标记不动**，记录「笔现在就在标记处」。

        用户先把红色标记放到纸上希望起笔的位置，再把笔**手动**移到纸上同一点，
        点此按钮。软件记录笔此刻的机器坐标 M 并切换到笔位校准模式，据此建立
        「纸张坐标 ↔ 机器坐标」的对应（标记所在的纸面点 = M），机器原点与纸张
        角落的偏差由此被物理标定掉。

        与「读取当前笔位作为起点」的区别：后者会把标记移动到笔位；本功能
        保持标记原地不动。
        """
        marker = self.machine_panel.start_point.pen_marker
        if marker is None:
            self.statusBar().showMessage(
                tr("请先放置起点标记（用「手动标记起点」或拖动红色标记）"), 5000)
            return
        pos = self._read_machine_pos()
        if pos is not None:
            self._register_pen_at(pos)
            return
        link = self.machine_panel.link
        if link.connected:
            self._pen_register_pending = True
            try:
                link.request_status()
            except Exception as exc:
                self._pen_register_pending = False
                self.statusBar().showMessage(trf('读取失败：{v0}', v0=exc), 5000)
                return
            self.statusBar().showMessage(tr("正在读取笔头位置…"), 2000)
        else:
            self.statusBar().showMessage(
                tr("未连接机器：请先连接并把笔移到标记处，再点校准"), 5000)

    def _register_pen_at(self, machine_pos) -> None:
        """记录笔位并切到笔位校准模式（标记保持不变）。"""
        self.machine_panel.set_start_point(
            MODE_REGISTERED, machine_pos[0], machine_pos[1])
        self._on_machine_config_changed()
        self.statusBar().showMessage(
            trf('已用笔位校准：标记处 = 机器坐标 ({v0:.1f}, {v1:.1f}) mm', v0=machine_pos[0], v1=machine_pos[1]), 5000)
        self._mark_dirty()

    def _on_mark_start_toggled(self, checked: bool) -> None:
        """「手动标记起点」：画布单击一点作为写字起点。"""
        if checked:
            self.canvas.set_pick_mode(True, self._on_start_marked)
            self.statusBar().showMessage(tr("请在画布上单击写字起点…"))
        else:
            self.canvas.set_pick_mode(False, None)

    def _on_start_marked(self, x: float, y: float) -> None:
        """画布拾取到起点（画布视角坐标）→ 按轴映射换算机器坐标写入起点并落标记。"""
        self.machine_panel.reset_mark_start()
        marker = self._canvas_page_to_machine((x, y))
        self._set_start_from_machine(
            marker, trf('写字起点已设为机器坐标 ({v0:.1f}, {v1:.1f}) mm', v0=marker[0], v1=marker[1]))

    def _on_pen_marker_moved(self, x: float, y: float) -> None:
        """画布拖动起点标记（画布视角坐标）→ 起点跟随标记。

        若处于「笔位校准」模式：拖动只是把纸面参考钉挪到新位置，纸没动，
        校准得到的**平移量**必须保持——否则拖多少毫米，写出来的内容就
        整体错位多少毫米，画布上看不出。因此标记挪到新页面位置的同时，
        记录的机器读数按「新标记位置 + 原校准平移」重推，内容落点完全
        不变；若想让笔重新对准新标记，把笔移过去再点一次校准即可。
        """
        sp = self.machine_panel.start_point
        marker = self._canvas_page_to_machine((x, y))
        if sp.mode == MODE_REGISTERED and sp.pen_marker is not None:
            t = (sp.point[0] - sp.pen_marker[0],
                 sp.point[1] - sp.pen_marker[1])
            sp.pen_marker = marker
            self.machine_panel.set_start_point(
                MODE_REGISTERED, marker[0] + t[0], marker[1] + t[1])
            self._mark_dirty()
            self.statusBar().showMessage(
                tr("标记已移动，校准平移保持不变（书写内容不动）；"
                "如需以新位置为准，把笔移到标记处重新校准"), 5000)
            return
        self._set_start_from_machine(marker)

    def _on_remove_start_marker(self) -> None:
        """「移除手动标记点」：清掉标记（退出笔位校准），画布不再显示。"""
        self._auto_register_send_pending = False
        self.machine_panel.remove_start_marker()
        self._mark_dirty()
        self.statusBar().showMessage(tr("已移除手动标记点"), 4000)

    def _on_move_pen_to_marker(self) -> None:
        """把笔头移动到起点标记（机器坐标，直接 G0）。

        笔位校准模式下，标记的物理位置对应的机器坐标是校准记录的笔位
        （``start.point``），不是标记拖放时按轴映射算出的坐标——用后者会
        带着「原点与纸张的偏差」跑，正好差掉校准要修正的那段距离。
        """
        sp = self.machine_panel.current_start_point()
        if sp.mode == MODE_REGISTERED:
            marker = (sp.point[0], sp.point[1])
        else:
            marker = self._pen_marker_machine()
        if marker is None:
            self.statusBar().showMessage(tr("尚未设置写字起点"), 4000)
            return
        link = self.machine_panel.link
        if not link.connected:
            self.statusBar().showMessage(tr("未连接机器：请先在上方连接串口"), 4000)
            return
        cfg = self.machine_panel.current_config()
        mx, my = marker[0], marker[1]
        try:
            # 先取消落笔停留定时器，再校验抬笔未被禁用指令拦截，并统一走保序队列
            self.machine_panel.cancel_pen_test()
            from ..machine.config import is_effective_pen_lift_line
            raw_up = cfg.pen_up_lines()
            kept_up = link._filter_lines_for_send(raw_up, cfg)
            raw_eff_up = [ln for ln in raw_up if is_effective_pen_lift_line(ln)]
            kept_eff_up = [ln for ln in kept_up if is_effective_pen_lift_line(ln)]
            if raw_eff_up and not kept_eff_up:
                self.statusBar().showMessage(
                    tr("抬笔指令被禁用规则拦截，已取消移动以免拖笔划纸"), 6000)
                return
            if kept_up:
                link._send_or_queue_manual(kept_up, pen_cfg=cfg)
            link.goto(mx, my, feed=cfg.travel_feed)
        except Exception as exc:
            self.statusBar().showMessage(trf('移动失败：{v0}', v0=exc), 5000)
            return
        self.statusBar().showMessage(
            trf('已命令笔头移动到机器坐标 ({v0:.1f}, {v1:.1f}) mm', v0=mx, v1=my), 4000)

    def _rebuild_recent_menu(self) -> None:
        self.recent_menu.clear()
        recents = self.settings.recent_files()
        if not recents:
            a = self.recent_menu.addAction(tr("（无）"))
            a.setEnabled(False)
            return
        for p in recents:
            act = self.recent_menu.addAction(p)
            act.triggered.connect(lambda checked=False, path=p: self._open_recent(path))
        self.recent_menu.addSeparator()
        self.recent_menu.addAction(tr("清除列表"), self._clear_recent)

    def _open_recent(self, path: str) -> None:
        if not Path(path).exists():
            QMessageBox.warning(self, tr("文件不存在"), path)
            recents = [p for p in self.settings.recent_files() if p != path]
            self.settings.set("files/recent", recents)
            self._rebuild_recent_menu()
            return
        if is_gcode_path(path):
            self._open_gcode_path(path)
            return
        if not self._confirm_discard():
            return
        self._load_project_path(path)

    def _clear_recent(self) -> None:
        self.settings.clear_recent_files()
        self._rebuild_recent_menu()

    # ------------------------------------------------------------ 设置恢复
    def _restore_settings(self) -> None:
        # 外部字体目录 + 置顶/隐藏字体
        for d in self.settings.font_search_dirs():
            try:
                self.font_manager.add_search_dir(d)
            except Exception:
                pass
        for n in self.settings.font_pinned():
            self.font_manager.pin(n, True)
        for n in self.settings.font_hidden():
            self.font_manager.hide(n, True)
        self.font_panel.refresh()
        # 机器参数（含起点标记）；恢复失败用默认值并记日志，
        # 但坐标轴/标记标注仍按当前（默认或部分恢复的）配置初始化
        try:
            self.settings.load_machine_into(self.machine_panel.config,
                                            self.machine_panel.start_point)
            # 兼容旧数据：画布模式记了起点坐标但没落标记 → 补落标记
            self.machine_panel.normalize_start_point()
            migrated = self.settings.apply_machine_pen_defaults(
                self.machine_panel.config)
            if self.settings.apply_p40_write_defaults(
                    self.machine_panel.config):
                migrated = True
                logging.getLogger(__name__).info(
                    "已把书写参数一次性迁移为 P40 推荐值"
                    "（Z 速 12000 / 书写 4400 / 收笔斜抬 1.5 / 入笔斜落 0.5）")
            # 先把（可能已迁移的）配置刷进控件，再落盘——否则 save_machine
            # 会经 current_config() 读回旧控件值，把迁移结果覆盖掉
            self.machine_panel._apply_config_to_ui()
            if migrated:
                logging.getLogger(__name__).info(
                    "已把抬落笔默认迁移为步进 Z 轴（抬0/落6, zSpeed 3000）")
                self.settings.save_machine(self.machine_panel.current_config(),
                                           self.machine_panel.current_start_point())
        except Exception:
            logging.getLogger(__name__).exception("恢复机器配置失败，使用默认值")
        # 面板散项（点动步长/速度、连接选项、单步/休眠、波特率、参数读取模式、分页卡片）
        try:
            self.machine_panel.apply_panel_state(self.settings.panel_state())
            self.machine_panel.set_card_indices(*self.settings.machine_cards())
            self.machine_panel.set_baud(self.settings.baud())
            self.machine_panel.set_param_load_mode(self.settings.param_load_mode())
        except Exception:
            logging.getLogger(__name__).exception("恢复面板参数失败，使用默认值")
        # 轴基线对齐到刚恢复的描述（理由同 _apply_project：存档里的起点
        # 数据按存档时的轴描述解释，恢复本身不做换算）
        self._axis_state = self._axis_opts()
        self._on_machine_config_changed()
        # 页面边距/预设与标尺偏好
        self.controller.doc.page.margin = self.settings.page_margin(10.0)
        self.controller.doc.page.preset_name = self.settings.page_preset_name("")
        rulers_on = self.settings.show_rulers(True)
        self.canvas.show_rulers = rulers_on
        self.act_toggle_rulers.setChecked(rulers_on)
        self._rebuild_recent_menu()
        self._update_title()
        # 若用户之前调整并保存过停靠栏布局，则恢复之（否则走首次默认宽度）
        self._restored_dock_state = False
        raw_state = self.settings.window_state()
        if isinstance(raw_state, (bytes, bytearray, QByteArray)) and len(raw_state) > 0:
            try:
                ba = raw_state if isinstance(raw_state, QByteArray) else QByteArray(bytes(raw_state))
                if self.restoreState(ba):
                    self._restored_dock_state = True
            except Exception:
                pass

    def _persist_settings(self) -> None:
        dirs = [str(d) for d in getattr(self.font_manager, "_extra_dirs", [])]
        self.settings.set_font_search_dirs(dirs)
        self.settings.set_font_pinned(self.font_manager.pinned_names())
        self.settings.set_font_hidden(self.font_manager.hidden_names())
        # 若 AI 工具曾以 persist=False 临时覆写过部分字段，仅对用户未再手动改动的
        # 临时覆写字段还原为磁盘原值；用户后续手动调整的起点、步长与其它参数照常持久化。
        cfg = self.machine_panel.current_config()
        sp = self.machine_panel.current_start_point()
        pstate = self.machine_panel.panel_state()
        baud = self.machine_panel.baud()
        load_mode = self.machine_panel.param_load_mode()
        overrides = self._session_only_overrides
        if isinstance(overrides, dict) and overrides:
            def _same_val(a, b) -> bool:
                if isinstance(a, float) or isinstance(b, float):
                    try:
                        return abs(float(a) - float(b)) < 1e-9
                    except (TypeError, ValueError):
                        return False
                return a == b

            for okey, (disk_val, over_val) in overrides.items():
                if okey.startswith("cfg:"):
                    attr = okey[4:]
                    if hasattr(cfg, attr) and _same_val(getattr(cfg, attr), over_val):
                        setattr(cfg, attr, disk_val)
                elif okey.startswith("panel:"):
                    pkey = okey[6:]
                    if pkey in pstate and _same_val(pstate[pkey], over_val):
                        pstate[pkey] = disk_val
                elif okey == "baud" and _same_val(baud, over_val):
                    baud = disk_val
                elif okey == "param_load_mode" and _same_val(load_mode, over_val):
                    load_mode = disk_val
        try:
            self.settings.save_machine(cfg, sp)
        except Exception:
            pass
        # 面板散项（点动步长/速度、连接选项、单步/休眠、分页卡片）——不属于
        # GCodeConfig，单独持久化，避免用户每次重开都要重设
        try:
            self.settings.set_panel_state(**pstate)
            self.settings.set_machine_cards(*self.machine_panel.card_indices())
            self.settings.set_baud(baud)
            self.settings.set_param_load_mode(load_mode)
        except Exception:
            pass
        try:
            self.settings.set_window_state(self.saveState())
        except Exception:
            pass
        page = self.controller.doc.page
        self.settings.set_page_size(page.width, page.height)
        self.settings.set_page_margin(page.margin)
        self.settings.set_page_preset_name(page.preset_name)
        self.settings.sync()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # 首次显示后给右侧「对象/机器控制」标签组一个能完整放下机器面板的
        # 默认宽度：过早调用会被首次布局覆盖，故挂到事件循环下一拍。
        if not self._dock_widths_applied:
            self._dock_widths_applied = True
            if not self._restored_dock_state:
                # 带接收者版本：窗口销毁时定时器自动取消，不致回调已删对象
                QTimer.singleShot(0, self, self._apply_default_dock_widths)

    def _apply_default_dock_widths(self) -> None:
        # 左侧字体/扰动/参考层标签组与右侧「历史/对象/机器控制」各给一个
        # 能完整显示内容的默认宽度：字体面板的 sizeHint 偏大（缩略图列表），
        # 不约束的话默认布局会把右侧挤到需要横向滚动、控件显示不全。
        self.resizeDocks([self.font_panel, self.perturb_dock, self.reference_dock],
                         [280, 280, 280], Qt.Horizontal)
        # 机器面板最宽行约 267px（qdarktheme 默认字体密度下），取 300 留些
        # 余量；同步给右侧历史面板，整列宽度一致。
        self.resizeDocks([self.undo_panel, self.dock, self.machine_dock],
                         [300, 300, 300], Qt.Horizontal)

    def closeEvent(self, event) -> None:
        # 先关闭未关闭的 G-code 编辑窗口（若用户取消则阻止主窗口关闭）
        for ed in list(getattr(self, "_gcode_editors", [])):
            if not ed.close():
                event.ignore()
                return
        # 先结束笔画编辑（丢弃未松手的预览），再判断是否未保存
        if self.stroke_editor is not None and self.stroke_editor.active:
            self._exit_stroke_edit()
        if not self._confirm_discard():
            event.ignore()
            return
        self.global_perturb.flush()     # 挂起的扰动参数调整立即应用
        self._persist_settings()
        # 停掉字体面板与画布显示缓存的后台线程，避免退出后线程回调已销毁的对象
        try:
            self.font_panel.shutdown()
        except Exception:
            pass
        try:
            from .items import shutdown_display_cache
            shutdown_display_cache()
        except Exception:
            pass
        # 断开串口：不主动断的话读线程是 daemon、串口不会关闭，
        # 作业还在控制器缓冲里就会继续写
        try:
            self.machine_panel.ensure_pen_up_if_dwelling()
            self.machine_panel.cancel_pen_test()
            self.machine_panel.link.disconnect()
        except Exception:
            pass
        self.stop_ai_server()
        # 走到这里说明用户已确认（保存或明确放弃）——快照的使命结束。
        # 若此刻仍保留它，下次启动会再问一次「是否恢复」，与用户刚才的
        # 选择自相矛盾
        self._recovery_timer.stop()
        recovery.clear()
        self._recovery_armed = False
        # 撤销多实例登记（本实例确实在编辑该文件时才有）
        if self.project_path:
            try:
                filelock.release(self.project_path)
            except Exception:
                pass
        super().closeEvent(event)

    # ------------------------------------------------------------ 机器命令
    def _machine_config(self):
        """取机器面板配置（书写坐标由固定映射决定，起点不再产生偏移）。

        起点系统现在只负责「写之前把笔停到哪」（首条 G0 / 完成后回位），
        内容恒按固定映射从纸张左上角原点铺开——WYSIWYG：页面上内容的
        位置/方向就是纸上的位置/方向。
        """
        return self.machine_panel.current_config()

    def _start_machine_xy(self):
        """起点是否已设置（未设置返回 None）。

        起点以机器坐标存储于 ``pen_marker``（画布/校准模式），或绝对原点
        模式；真正决定书写落点的是 :meth:`_start_anchor`，这里只回答
        「有没有设置起点」——发送前据此询问是否以机械原点开始。
        """
        sp = self.machine_panel.start_point
        if sp.mode == MODE_ORIGIN:
            return None
        return sp.pen_marker

    def _start_anchor(self, page_index: int | None = None,
                      rotate_180: bool | None = None):
        """解析目标页的写字起点，返回 ``(s_page, machine_offset)``；未设置返回 ``None``。

        * ``s_page`` —— 导出**台面纸张坐标系**下的起笔/回位锚点（首条 G0 的目标）：
          笔位校准取台面纸面标记点；普通起点取内容（若该页启用 180° 导出旋转，
          则取旋转 180° 后）包围盒左下角。
        * ``machine_offset`` —— 机器系刚体平移
          ``标定笔位 − page_to_machine(s_page)``，保证
          ``page_to_machine(s_page) + machine_offset == target`` 恒成立。

        画布上的标记显示通过 :meth:`_machine_to_canvas_page` 与导出视角对齐，
        不改变底层 ``pen_marker`` 的物理机器坐标语义。
        """
        sp = self.machine_panel.start_point
        if sp.mode == MODE_ORIGIN:
            return None
        marker = sp.pen_marker
        if marker is None:
            return None
        doc = self.controller.doc
        if page_index is not None and 0 <= int(page_index) < len(doc.pages):
            target_idx = int(page_index)
            pg = doc.pages[target_idx]
        else:
            target_idx = doc.current_page_index
            pg = doc.active_page
        page = pg.page
        swap, ix, iy = self._axis_opts()
        do_rot = (doc.should_rotate_page_180(target_idx)
                  if rotate_180 is None else bool(rotate_180))

        def pm(p):
            return page_to_machine(p, page.height, swap, ix, iy)

        def mp(m):
            return machine_to_page(m, page.height, swap, ix, iy)

        if sp.mode == MODE_REGISTERED:
            # 标记的台面纸面点即物理参考点，标定笔位记在 start.point
            s_page = mp(marker)
            target = (float(sp.point[0]), float(sp.point[1]))
        else:
            from ..core.geometry import BBox
            box = BBox()
            for o in pg.objects:
                if o.visible:
                    box = box.union(o.world_bbox())
            if not box.is_empty:
                s_page = (
                    (page.width - box.x1, page.height - box.y1)
                    if do_rot else (box.x0, box.y0)
                )
            else:
                s_page = mp(marker)
            target = (float(marker[0]), float(marker[1]))
        mx, my = pm(s_page)
        return s_page, (target[0] - mx, target[1] - my)

    def _build_gcode(self, optimize: bool = True):
        cfg = self._machine_config()
        anchor = self._start_anchor()
        start, offset = anchor if anchor is not None else (None, (0.0, 0.0))
        # start_point 是页面锚点；生成端先按固定映射换算成机器坐标，再叠加
        # 起点偏移——两者合起来让内容从标定的物理笔位开始写。
        return generate_from_document(self.controller.doc, cfg,
                                      optimize=optimize, start_point=start,
                                      start_offset=offset)

    def _generate_preview(self) -> None:
        if not self.controller.doc.objects:
            QMessageBox.information(self, tr("生成 G-code"), tr("文档为空。"))
            return
        sp = self.machine_panel.start_point
        if sp.mode != MODE_ORIGIN and sp.pen_marker is not None:
            q = self._machine_to_canvas_page(sp.pen_marker)
            page = self.controller.doc.page
            if not (0 <= q[0] <= page.width and 0 <= q[1] <= page.height):
                self.statusBar().showMessage(
                    trf('提示：起点标记在页面外 ({v0:.1f}, {v1:.1f}) mm，校准可能已失效，建议重新放置并校准', v0=q[0], v1=q[1]), 8000)
        if not self._warn_bounds():
            return
        self.global_perturb.flush()
        from ..core.geometry import rdp_simplify
        from ..core.strokes import Stroke
        from ..machine.gcode_gen import collect_grouped_strokes
        from ..machine.path_optimizer import order_for_writing
        cfg = self._machine_config()
        anchor = self._start_anchor()
        start, _ = anchor if anchor is not None else (None, (0.0, 0.0))
        result = self._build_gcode(optimize=True)
        strokes, groups = collect_grouped_strokes(self.controller.doc.objects)
        if self.controller.doc.should_rotate_page_180():
            pg = self.controller.doc.page
            xf, _, _ = page_rotation(ROTATE_180, pg.width, pg.height)
            strokes = [s.transformed(xf) for s in strokes]
        # 与 generate_gcode 保持一致的最小点数过滤与抽稀，确保预览路径与指令一致
        idx = [i for i, s in enumerate(strokes) if len(s.points) >= 2]
        use = [strokes[i] for i in idx]
        grp = [groups[i] for i in idx]
        if cfg.simplify_mm > 0:
            simplified = []
            kept_groups = []
            for j, s in enumerate(use):
                pts = rdp_simplify(list(s.points), cfg.simplify_mm) \
                    if not s.closed else list(s.points)
                if len(pts) >= 2:
                    simplified.append(Stroke(pts, s.closed, s.role, s.group))
                    kept_groups.append(grp[j])
            use = simplified
            grp = kept_groups
        # 与生成 G-code 用同一条笔序规划，否则预览的空程线与实际书写顺序不一致
        ordered = order_for_writing(
            use, groups=grp, start=start,
            mode=getattr(cfg, "order_mode", "reading"))
        # 完整空程线包含「起笔点 → 第一笔」以及可选的「末笔 → 回起点」
        job_start = (
            start if start is not None
            else (ordered[0].points[0] if ordered else (0.0, 0.0))
        )
        travels = []
        cur = job_start
        for s in ordered:
            if s.points[0] != cur:
                travels.append((cur, s.points[0]))
            cur = s.points[-1]
        if cfg.return_to_start and ordered and cur != job_start:
            travels.append((cur, job_start))
        rotated_180 = bool(self.controller.doc.should_rotate_page_180())
        pg = self.controller.doc.page
        swap, ix, iy = self._axis_opts()
        off_x, off_y = anchor[1] if anchor is not None else (0.0, 0.0)
        page_h = float(pg.height)

        def _inv_m2p(m: tuple[float, float]) -> tuple[float, float]:
            return machine_to_page((m[0] - off_x, m[1] - off_y), page_h, swap, ix, iy)

        dlg = GCodePreviewDialog(
            result,
            ordered,
            travels,
            self,
            start_pos=job_start,
            page_rect=(0.0, 0.0, float(pg.width), float(pg.height)),
            rotated_180=rotated_180,
            machine_to_page_fn=_inv_m2p,
            send_callback=self._send_raw_gcode,
            machine_panel=self.machine_panel,
        )
        dlg.exec()

    def _export_gcode(self) -> None:
        self._export_as("gcode")

    def _export_as(self, initial_fmt: str | None = None) -> None:
        """统一导出入口：弹出导出窗口选择格式、页码范围与对应参数后执行。"""
        doc = self.controller.doc
        if not any(pg.objects for pg in doc.pages):
            msg = tr("文档为空，没有可导出的内容")
            if self.isVisible():
                QMessageBox.information(self, tr("导出"), msg)
            else:
                self.statusBar().showMessage(msg, 5000)
            return
        from .export_dialog import ExportDialog

        fmt0 = initial_fmt or getattr(self, "_last_export_fmt", "gcode")
        req = ExportDialog.ask(
            doc,
            initial_fmt=fmt0,
            dpi=self.settings.png_export_dpi(),
            stroke_width_mm=getattr(self, "_last_stroke_width_mm", 0.35),
            transparent=self.settings.export_transparent(),
            parent=self,
        )
        if req is None:
            return
        self._last_export_fmt = req.fmt
        self._last_stroke_width_mm = req.stroke_width_mm
        if req.fmt == "png":
            self.settings.set_png_export_dpi(req.dpi)
        if req.fmt in ("png", "svg", "pdf"):
            self.settings.set_export_transparent(req.transparent)
        self._execute_export(req)

    def _execute_export(self, req) -> None:
        """按统一 ExportRequest 执行单页或指定页范围批量导出。"""
        from ..export import (
            save_page_dxf,
            save_page_png,
            save_page_svg,
            save_pages_pdf,
            single_page_document,
        )

        doc = self.controller.doc
        indices = [i for i in req.page_indices if 0 <= i < doc.page_count]
        if not indices or not any(doc.pages[i].objects for i in indices):
            QMessageBox.information(self, tr("导出"), tr("所选页面均为空，没有可导出的内容。"))
            return

        fmt = req.fmt
        self.global_perturb.flush()

        def _rot_flag(page_idx: int) -> bool | None:
            if req.duplex_mode == "follow":
                return None
            if req.duplex_mode == DUPLEX_NONE:
                return False
            if req.duplex_mode == DUPLEX_EVEN:
                return (page_idx + 1) % 2 == 0
            if req.duplex_mode == DUPLEX_ODD:
                return (page_idx + 1) % 2 == 1
            return None

        if fmt == "gcode" and any(doc.pages[i].objects for i in indices):
            if not self._warn_bounds(page_indices=indices):
                return

        single_file = (len(indices) == 1) or (fmt == "pdf" and req.merge_pdf)
        if single_file:
            meta_map = {
                "gcode": (tr("导出 G-code"), "output.gcode", tr("G-code (*.gcode *.nc *.ngc);;所有文件 (*)")),
                "png": (tr("导出为 PNG"), "output.png", tr("PNG 图片 (*.png)")),
                "svg": (tr("导出为 SVG"), "output.svg", tr("SVG 矢量图 (*.svg)")),
                "pdf": (tr("导出为 PDF"), "output.pdf", tr("PDF 文档 (*.pdf)")),
                "dxf": (tr("导出为 DXF"), "output.dxf", tr("CAD DXF (*.dxf)")),
            }
            title, default_name, filt = meta_map.get(fmt, meta_map["gcode"])
            path, _ = QFileDialog.getSaveFileName(
                self, title, filedialog.path_for(default_name), filt)
            if not path:
                return
            ext = "." + fmt
            if fmt == "gcode":
                if not path.lower().endswith((".gcode", ".nc", ".ngc")):
                    path += ".gcode"
            elif not path.lower().endswith(ext):
                path += ext
            filedialog.remember(path)
            try:
                idx0 = indices[0]
                if fmt == "gcode":
                    cfg = self._machine_config()
                    rot = _rot_flag(idx0)
                    anchor = self._start_anchor(page_index=idx0, rotate_180=rot)
                    start, offset = anchor if anchor is not None else (None, (0.0, 0.0))
                    res = generate_from_document(
                        doc, cfg, optimize=req.optimize_gcode,
                        start_point=start, start_offset=offset,
                        rotate_180=rot, page_index=idx0)
                    with open(path, "w", encoding="ascii", errors="replace") as f:
                        f.write(res.text())
                    detail = trf(
                        "{v0} 行，绘制 {v1:.1f} mm，空程 {v2:.1f} mm",
                        v0=len(res.lines), v1=res.draw_length, v2=res.travel_length)
                    stripped_n = int(getattr(res, "stripped_forbidden_count", 0) or 0)
                    if stripped_n > 0:
                        detail += "\n" + trf(
                            "已按禁用规则剔除 {v0} 条指令（{v1}）",
                            v0=stripped_n,
                            v1=", ".join(getattr(res, "stripped_forbidden_commands", []) or []),
                        )
                elif fmt == "pdf":
                    n_pages, n_objs = save_pages_pdf(
                        doc, path, indices,
                        stroke_width_mm=req.stroke_width_mm,
                        transparent=req.transparent)
                    detail = (
                        trf("共 {v0} 页，{v1} 个对象，1:1 物理尺寸", v0=n_pages, v1=n_objs)
                        if n_pages > 1
                        else trf("{v0} 个对象，1:1 物理尺寸", v0=n_objs)
                    )
                else:
                    sub = single_page_document(doc, idx0)
                    if fmt == "png":
                        w, h = save_page_png(
                            sub, path, float(req.dpi),
                            transparent=req.transparent,
                            stroke_width_mm=req.stroke_width_mm)
                        detail = trf("{v0}×{v1} 像素（{v2} DPI）", v0=w, v1=h, v2=req.dpi)
                    elif fmt == "dxf":
                        n = save_page_dxf(sub, path)
                        detail = trf("{v0} 个对象，1 单位 = 1 mm", v0=n)
                    else:
                        n = save_page_svg(
                            sub, path,
                            stroke_width_mm=req.stroke_width_mm,
                            transparent=req.transparent)
                        detail = trf("{v0} 个对象，1 单位 = 1 mm", v0=n)
            except Exception as exc:
                QMessageBox.critical(self, tr("导出失败"), str(exc))
                return
            QMessageBox.information(
                self, tr("导出完成"), trf("已导出到\n{v0}\n{v1}", v0=path, v1=detail))
            return

        # 多页批量逐页导出到目录
        out_dir = QFileDialog.getExistingDirectory(
            self, tr("选择批量导出文件夹"), filedialog.path_for(""))
        if not out_dir:
            return
        out_path = Path(out_dir)
        exported = 0
        rotated_pages = 0
        total_draw = 0.0
        stripped_total = 0
        stripped_cmds_all: list[str] = []
        cfg = self._machine_config() if fmt == "gcode" else None

        try:
            for idx in indices:
                if not doc.pages[idx].objects:
                    continue
                fname = out_path / f"page_{idx + 1:03d}.{fmt}"
                if fmt == "gcode":
                    rot = _rot_flag(idx)
                    anchor = self._start_anchor(page_index=idx, rotate_180=rot)
                    start, offset = anchor if anchor is not None else (None, (0.0, 0.0))
                    res = generate_from_document(
                        doc, cfg, optimize=req.optimize_gcode,
                        start_point=start, start_offset=offset,
                        rotate_180=rot, page_index=idx)
                    fname.write_text(res.text(), encoding="ascii", errors="replace")
                    total_draw += res.draw_length
                    stripped_total += int(getattr(res, "stripped_forbidden_count", 0) or 0)
                    for cmd in (getattr(res, "stripped_forbidden_commands", []) or []):
                        if cmd not in stripped_cmds_all:
                            stripped_cmds_all.append(cmd)
                    effective_rot = doc.should_rotate_page_180(idx) if rot is None else rot
                    if effective_rot:
                        rotated_pages += 1
                else:
                    sub = single_page_document(doc, idx)
                    if fmt == "png":
                        save_page_png(
                            sub, str(fname), float(req.dpi),
                            transparent=req.transparent,
                            stroke_width_mm=req.stroke_width_mm)
                    elif fmt == "pdf":
                        save_pages_pdf(
                            doc, str(fname), [idx],
                            stroke_width_mm=req.stroke_width_mm,
                            transparent=req.transparent)
                    elif fmt == "dxf":
                        save_page_dxf(sub, str(fname))
                    else:
                        save_page_svg(
                            sub, str(fname),
                            stroke_width_mm=req.stroke_width_mm,
                            transparent=req.transparent)
                exported += 1
        except Exception as exc:
            QMessageBox.critical(self, tr("批量导出失败"), str(exc))
            return

        if fmt == "gcode":
            msg = trf(
                "已导出 {v0} 页 G-code 到目录：\n{v1}\n其中 {v2} 页已旋转 180°，总绘制 {v3:.1f} mm",
                v0=exported, v1=str(out_path), v2=rotated_pages, v3=total_draw)
            if stripped_total > 0:
                msg += "\n" + trf(
                    "已按禁用规则剔除 {v0} 条指令（{v1}）",
                    v0=stripped_total, v1=", ".join(stripped_cmds_all))
        else:
            msg = trf(
                "已导出 {v0} 个 {v1} 文件到目录：\n{v2}",
                v0=exported, v1=fmt.upper(), v2=str(out_path))
        QMessageBox.information(self, tr("批量导出完成"), msg)

    def _export_all_pages_gcode(self) -> None:
        """批量导出全部页面 G-code（保留方法接口兼容外部调用）。"""
        from .export_dialog import ExportRequest
        doc = self.controller.doc
        self._execute_export(
            ExportRequest(fmt="gcode", page_indices=list(range(doc.page_count)))
        )

    def _export_image(self, fmt: str) -> None:
        """导出整页为 PNG（位图，分辨率可选）或 SVG / PDF / CAD DXF（矢量）。

        四种格式都先在选项对话框里确认（PNG 选分辨率，PNG/SVG/PDF 可选透明背景）。
        与 G-code 导出的取源一致：先提交挂起的扰动编辑，确保导出内容
        与画布上所见相同。
        """
        if not self.controller.doc.objects:
            self.statusBar().showMessage(tr("文档为空，没有可导出的内容"), 5000)
            return
        from PySide6.QtWidgets import QFileDialog, QMessageBox

        from ..export import (
            save_page_dxf,
            save_page_pdf,
            save_page_png,
            save_page_svg,
        )
        from .export_dialog import ExportOptionsDialog

        doc = self.controller.doc
        if fmt == "png":
            title, filt, default = (tr("导出为 PNG"), tr("PNG 图片 (*.png)"),
                                    "output.png")
        elif fmt == "pdf":
            title, filt, default = (tr("导出为 PDF"), tr("PDF 文档 (*.pdf)"),
                                    "output.pdf")
        elif fmt == "dxf":
            title, filt, default = (tr("导出为 DXF"), tr("CAD DXF (*.dxf)"),
                                    "output.dxf")
        else:
            title, filt, default = (tr("导出为 SVG"), tr("SVG 矢量图 (*.svg)"),
                                    "output.svg")
        choice = ExportOptionsDialog.ask(
            doc.page, self.settings.png_export_dpi(), fmt=fmt,
            transparent=self.settings.export_transparent(), parent=self)
        if choice is None:
            return
        dpi, transparent = choice
        if fmt == "png":
            self.settings.set_png_export_dpi(dpi)   # 记住本次选择
        if fmt != "dxf":
            self.settings.set_export_transparent(transparent)

        path, _ = QFileDialog.getSaveFileName(
            self, title, filedialog.path_for(default), filt)
        if not path:
            return
        if not path.lower().endswith("." + fmt):
            path += "." + fmt                # 扩展名与内容保持一致
        filedialog.remember(path)
        self.global_perturb.flush()
        try:
            if fmt == "png":
                w, h = save_page_png(doc, path, float(dpi),
                                     transparent=transparent)
                detail = trf('{v0}×{v1} 像素（{v2} DPI）', v0=w, v1=h, v2=dpi)
            elif fmt == "pdf":
                n = save_page_pdf(doc, path, transparent=transparent)
                detail = trf('{v0} 个对象，1:1 物理尺寸', v0=n)
            elif fmt == "dxf":
                n = save_page_dxf(doc, path)
                detail = trf('{v0} 个对象，1 单位 = 1 mm', v0=n)
            else:
                n = save_page_svg(doc, path, transparent=transparent)
                detail = trf('{v0} 个对象，1 单位 = 1 mm', v0=n)
            if transparent and fmt != "dxf":
                detail += "\n" + tr("透明背景")
        except Exception as exc:
            QMessageBox.critical(self, tr("导出失败"), str(exc))
            return
        QMessageBox.information(self, tr("导出完成"), trf('已导出到\n{v0}\n{v1}', v0=path, v1=detail))

    def _warn_stale_marker(self) -> bool:
        """起点标记显示在页面外 → 标记/校准已因轴映射或页面几何变化失效。

        标记是「纸面上的物理参考点」，正常只可能被放在纸内；它跑到页面
        外，说明放置之后坐标轴设置或页面尺寸变过（或来自旧版本数据的
        陈旧标定），此前的笔位校准已不可信——直接书写会整体错位，而
        画布上的内容位置看不出任何异常。允许用户确认知情后强行继续。
        """
        sp = self.machine_panel.start_point
        if sp.mode == MODE_ORIGIN or sp.pen_marker is None:
            return True
        q = self._machine_to_canvas_page(sp.pen_marker)
        page = self.controller.doc.page
        tol = 1e-6
        if (-tol <= q[0] <= page.width + tol
                and -tol <= q[1] <= page.height + tol):
            return True
        return ask_yes_no(
            self, tr("起点标记在页面外"),
            trf('起点标记当前位于页面外 ({v0:.1f}, {v1:.1f}) mm。\n这通常说明放置标记后改过坐标轴设置或页面尺寸，\n先前的笔位校准已失效，直接书写会整体错位。\n\n建议：移除标记后重新放置并校准。仍要继续吗？', v0=q[0], v1=q[1]),
            warning=True)

    def _send_job(self) -> None:
        link = self.machine_panel.link
        if not link.connected:
            QMessageBox.warning(self, tr("未连接"), tr("请先在机器面板连接串口。"))
            return
        if link.state is LinkState.ALARM:
            QMessageBox.warning(
                self, tr("机器报警"),
                tr("控制器处于 ALARM 状态，作业不会被执行。\n"
                "请先回零（$H）或解锁（$X）再发送。"))
            return
        if link.state.value in ("running", "paused"):
            QMessageBox.information(self, tr("正在发送"), tr("已有作业在发送中。"))
            return
        if not self._warn_stale_marker():
            return
        if not self._warn_bounds():
            return
        self.machine_panel.ensure_pen_up_if_dwelling()
        self.machine_panel.cancel_pen_test()
        self.global_perturb.flush()
        if self._start_machine_xy() is None:
            if ask_yes_no(
                    self, tr("写字起点"),
                    tr("当前还没有设置起点，是否以机械原点作为起点？"),
                    default_yes=True):
                # 先读取笔的坐标，把笔移动到机械原点，再现场按最新配置生成并开始写
                self._send_job_from_origin()
                return
            # 否：不设起点，笔从当前位置直接开始（作业首条 G0 会移到首笔）
        elif self.machine_panel.auto_register_check.isChecked():
            # 发送前自动校准：向控制器拉取最新实时笔位，回调中校准并现场生成发送
            self._auto_register_send_pending = True
            try:
                link.request_status()
            except Exception as exc:
                self._auto_register_send_pending = False
                msg = trf('读取失败：{v0}', v0=exc)
                self.statusBar().showMessage(msg, 5000)
                self.machine_panel.set_progress(msg)
                return
            self.statusBar().showMessage(tr("正在读取当前笔位并校准…"), 2000)
            return
        result = self._build_gcode(optimize=True)
        self._dispatch_job(result)

    def _send_raw_gcode(
        self,
        lines: list[str],
        draw_length: float = 0.0,
        source_name: str = "",
        pen_hint: dict | None = None,
    ) -> bool:
        """直接将给定的 G-code 行序列发送到当前已连接机器（供 G-code 编辑器/预览窗口调用）。"""
        link = self.machine_panel.link
        if not link.connected:
            QMessageBox.warning(self, tr("未连接"), tr("请先在机器面板连接串口。"))
            return False
        if link.state is LinkState.ALARM:
            QMessageBox.warning(
                self, tr("机器报警"),
                tr("控制器处于 ALARM 状态，作业不会被执行。\n"
                "请先回零（$H）或解锁（$X）再发送。"))
            return False
        if link.state.value in ("running", "paused"):
            QMessageBox.information(self, tr("正在发送"), tr("已有作业在发送中。"))
            return False
        # 发送前同样执行机器级禁用指令过滤，防止外部文件/手动编辑绕过导出规则
        forbidden_spec = str(getattr(self._machine_config(), "forbidden_commands", "") or "").strip()
        removed_info = ""
        if forbidden_spec:
            lines, removed = filter_forbidden_lines(lines, forbidden_spec)
            if removed:
                cmds: list[str] = []
                for _, _, cmd in removed:
                    if cmd not in cmds:
                        cmds.append(cmd)
                removed_info = trf(
                    "已按禁用规则剔除 {v0} 条指令（{v1}）",
                    v0=len(removed),
                    v1=", ".join(cmds),
                )
                self.statusBar().showMessage(removed_info, 6000)
                if not lines:
                    self.machine_panel.set_progress(removed_info)
                    QMessageBox.information(self, tr("发送到机器"), removed_info)
                    return False
        self.machine_panel.ensure_pen_up_if_dwelling()
        self.machine_panel.cancel_pen_test()
        try:
            queued = link.load_job(
                lines,
                source_name=source_name,
                draw_length=draw_length,
                pen_hint=pen_hint,
            )
        except Exception as exc:
            msg = trf('发送失败：{v0}', v0=exc)
            self.statusBar().showMessage(msg, 6000)
            self.machine_panel.set_progress(msg)
            return False
        if not queued:
            msg = removed_info or tr("作业为空或全部指令已被禁用规则拦截，未发送")
            self.statusBar().showMessage(msg, 6000)
            self.machine_panel.set_progress(msg)
            return False
        self.machine_panel.add_draw_length(draw_length)
        prog = trf('发送中：0%（0/{v0} 行）', v0=queued)
        if removed_info:
            prog = f"{prog} · {removed_info}"
        self.machine_panel.set_progress(prog)
        if source_name:
            self.statusBar().showMessage(
                trf('已发送 {v0}（{v1} 行）', v0=source_name, v1=queued),
                4000,
            )
        return True

    def _dispatch_job(self, result, source_name: str = "", pre_lines=()) -> None:
        name = source_name or (Path(self.project_path).name if self.project_path else "")
        try:
            queued = self.machine_panel.link.load_job(
                result.lines,
                source_name=name,
                draw_length=result.draw_length,
                pre_lines=pre_lines,
            )
        except Exception as exc:
            msg = trf('发送失败：{v0}', v0=exc)
            self.statusBar().showMessage(msg, 6000)
            self.machine_panel.set_progress(msg)
            return
        if not queued:
            msg = tr("作业为空或全部指令已被禁用规则拦截，未发送")
            self.statusBar().showMessage(msg, 6000)
            self.machine_panel.set_progress(msg)
            return
        self.machine_panel.add_draw_length(result.draw_length)  # 笔寿命累计
        prog = trf('发送中：0%（0/{v0} 行）', v0=queued)
        stripped_n = int(getattr(result, "stripped_forbidden_count", 0) or 0)
        if stripped_n > 0:
            prog += " · " + trf(
                "已按禁用规则剔除 {v0} 条指令（{v1}）",
                v0=stripped_n,
                v1=", ".join(getattr(result, "stripped_forbidden_commands", []) or []),
            )
        self.machine_panel.set_progress(prog)

    def _send_job_from_origin(self) -> None:
        """以机械原点为起点发送：先读笔位，再移到原点，然后按最新配置生成并发送作业。"""
        link = self.machine_panel.link
        pos = self._read_machine_pos()
        if pos is None:
            # 笔位尚未回报：仅记下待发送标记，等状态回报到达后再按最新配置生成 G-code
            self._origin_job_pending = True
            try:
                link.request_status()
            except Exception as exc:
                self._origin_job_pending = False
                msg = trf('读取失败：{v0}', v0=exc)
                self.statusBar().showMessage(msg, 5000)
                self.machine_panel.set_progress(msg)
                return
            self.statusBar().showMessage(tr("正在读取笔头位置…"), 2000)
            return
        self._origin_move_and_send(pos)

    def _origin_move_and_send(self, pos) -> None:
        from ..machine import grbl
        from ..machine.config import is_effective_pen_lift_line
        link = self.machine_panel.link
        cfg = self.machine_panel.current_config()
        result = self._build_gcode(optimize=True)
        raw_up = cfg.pen_up_lines()
        kept_up = link._filter_lines_for_send(raw_up, cfg)
        raw_eff_up = [ln for ln in raw_up if is_effective_pen_lift_line(ln)]
        kept_eff_up = [ln for ln in kept_up if is_effective_pen_lift_line(ln)]
        if raw_eff_up and not kept_eff_up:
            msg = tr("抬笔指令被禁用规则拦截，已取消移动与发送以免拖笔划纸")
            self.statusBar().showMessage(msg, 6000)
            self.machine_panel.set_progress(msg)
            return
        # 把抬笔与移回机械原点并入作业前置流控队列，杜绝 send_line 迟到 ok 串台弹出作业 _pending
        pre_lines = [*kept_up, grbl.goto_command(0.0, 0.0, feed=cfg.travel_feed)]
        self.statusBar().showMessage(
            trf('笔位 ({v0:.1f}, {v1:.1f}) mm，正在移动到机械原点并开始书写…', v0=pos[0], v1=pos[1]),
            4000)
        self._dispatch_job(result, pre_lines=pre_lines)

    def _on_machine_link_event(self, event) -> None:
        """断连或报警时取消挂起的自动校准发送，防止重连后误触发旧请求。"""
        if getattr(event, "kind", "") == "state" and getattr(event, "text", "") in (
            LinkState.DISCONNECTED.value, LinkState.ALARM.value
        ):
            self._auto_register_send_pending = False
            self._origin_job_pending = False

    def _on_machine_status_for_send(self, status) -> None:
        """「发送前自动校准」与「以机械原点为起点」等待笔位回报的续场。"""
        if getattr(self, "_auto_register_send_pending", False):
            pos = getattr(status, "pos", None)
            if pos is None:
                return
            self._auto_register_send_pending = False
            link = self.machine_panel.link
            if (not link.connected or link.state is not LinkState.IDLE
                    or self._start_machine_xy() is None):
                return
            self._register_pen_at((float(pos[0]), float(pos[1])))
            result = self._build_gcode(optimize=True)
            self._dispatch_job(result)
            return
        if not getattr(self, "_origin_job_pending", False):
            return
        pos = getattr(status, "pos", None)
        if pos is None:
            return
        self._origin_job_pending = False
        self._origin_move_and_send((float(pos[0]), float(pos[1])))

    def _about(self) -> None:
        from .. import __version__
        QMessageBox.information(
            self, tr("关于 WriterStudio"),
            trf("WriterStudio — ESP32 GRBL 写字机软件\n\n版本 {v0}\n"
                "开源写字机 / 绘图软件（GPL-3.0）。\n"
                "项目主页：github.com/ZhengXieGang/WriterStudio", v0=__version__),
        )
