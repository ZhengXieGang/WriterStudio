"""画布视图：网格/页面渲染 + 平移、缩放、框选、参考层与笔位标记。

关键点：scene 坐标 = 页面坐标（mm，Y 向上）；视图变换里对 Y 取负，
从而把「Y 向上」翻转为屏幕方向。所有交互（滚轮缩放、中键平移、框选）
由 QGraphicsView 原生处理，文档层无需关心屏幕方向。

参考层（图片/SVG）绘制在书写对象**下方**，仅用于对齐纸张，不参与导出。
笔位标记（当前笔头位置）绘制在最上层，可用鼠标直接拖动。
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QTransform,
)
from PySide6.QtWidgets import QGraphicsScene, QGraphicsView, QWidget

from ..core.document import (
    DEFAULT_GUIDE_LINE_WIDTH,
    GUIDE_DOUBLE_LINES,
    GUIDE_GRID,
    GUIDE_LINES,
    GUIDE_NONE,
    ROTATE_180,
    ROTATE_CCW,
    ROTATE_CW,
    default_guide,
    normalize_guide_color,
    normalized_guide,
    page_rotation,
)
from .controller import DocumentController
from .items import (
    COLOR_MARKER,
    ObjectGraphicsItem,
    ReferenceGraphicsItem,
    take_display_cache,
)
from .theme import semantic_color

COLOR_BG = QColor(96, 99, 106)


def _bg_color() -> QColor:
    """画布工作台背景色：随当前深/浅主题自动联动。"""
    return QColor(semantic_color("canvas_bg"))
COLOR_PAPER = QColor(255, 255, 255)
COLOR_PAGE_BORDER = QColor(70, 70, 78)
COLOR_GRID_MINOR = QColor(0, 0, 0, 32)
COLOR_GRID_MAJOR = QColor(0, 0, 0, 72)
COLOR_GUIDE = QColor(0, 150, 170, 150)
COLOR_GUIDE_LINE = QColor(65, 125, 195, 155)
COLOR_GUIDE_SUBLINE = QColor(65, 125, 195, 95)


def _resolve_guide_colors(style: str, color_hex: str) -> tuple[QColor, QColor]:
    """按辅助线样式与自定义颜色返回 (主/次线条颜色) 对。

    * 网格模式返回 (次网格色, 5 格主网格色)；
    * 横线/双横线模式返回 (主横线色, 副横线色)。
    """
    norm = normalize_guide_color(color_hex)
    if not norm:
        if style == GUIDE_GRID:
            return COLOR_GRID_MINOR, COLOR_GRID_MAJOR
        return COLOR_GUIDE_LINE, COLOR_GUIDE_SUBLINE
    base = QColor(norm)
    r, g, b = base.red(), base.green(), base.blue()
    if style == GUIDE_GRID:
        return QColor(r, g, b, 120), QColor(r, g, b, 210)
    return QColor(r, g, b, 210), QColor(r, g, b, 130)
COLOR_ORIGIN = QColor(30, 90, 220)     # 机械原点圆圈
COLOR_AXIS_X = QColor(214, 48, 49)     # X 轴（红）
COLOR_AXIS_Y = QColor(0, 153, 68)      # Y 轴（绿）

MIN_ZOOM = 0.2
MAX_ZOOM = 200.0

MARKER_HIT_PX = 10.0     # 笔位标记点击命中半径(px)
MARKER_RADIUS_PX = 7.0   # 笔位标记绘制半径(px)
ORIGIN_AXIS_PX = 34.0    # 坐标轴箭头长度(px)
ORIGIN_RADIUS_PX = 4.0   # 原点圆圈半径(px)
RULER_SIZE = 22          # 画布顶部/左侧标尺槽位宽度(px)
COLOR_RULER_GUIDE = QColor(0, 145, 195)   # 拖动对齐垂线与标尺指示色
_RULER_STEPS = (1, 2, 5, 10, 20, 50, 100, 200, 500)


def _pick_ruler_step(zoom: float) -> tuple[float, int]:
    """按当前像素/mm 缩放比选取合适的主刻度步长与细分格数。"""
    z = max(1e-4, float(zoom))
    for step in _RULER_STEPS:
        if step * z >= 48.0:
            sub = 5 if step in (5, 10, 50, 100, 500) else 2
            return float(step), sub
    return 1000.0, 5


def _ruler_palette() -> tuple[QColor, QColor, QColor, QColor, QColor]:
    """返回 (背景, 纸张区间背景, 刻度线, 文字, 边框) 随当前主题联动。"""
    bg = _bg_color()
    if bg.lightness() < 128:
        return (
            QColor(44, 46, 51),
            QColor(58, 62, 70),
            QColor(150, 156, 166),
            QColor(210, 214, 222),
            QColor(72, 76, 84),
        )
    return (
        QColor(236, 238, 242),
        QColor(250, 251, 253),
        QColor(135, 142, 154),
        QColor(60, 64, 72),
        QColor(198, 202, 210),
    )


class _RulerCorner(QWidget):
    """顶部/左侧标尺交叉处的单位角标（显示 mm）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event) -> None:
        bg, _, _, text_col, border_col = _ruler_palette()
        p = QPainter(self)
        p.fillRect(self.rect(), bg)
        f = QFont(self.font())
        f.setPointSize(7)
        p.setFont(f)
        p.setPen(text_col)
        p.drawText(self.rect(), Qt.AlignCenter, "mm")
        p.setPen(QPen(border_col, 1))
        p.drawLine(self.width() - 1, 0, self.width() - 1, self.height() - 1)
        p.drawLine(0, self.height() - 1, self.width() - 1, self.height() - 1)


class _CanvasRuler(QWidget):
    """轻量画布标尺：与状态栏页面坐标（mm，左下角为原点）完全一致。"""

    def __init__(self, view: "CanvasView", orientation: Qt.Orientation) -> None:
        super().__init__(view)
        self._view = view
        self._orient = orientation
        self._mouse_mm: Optional[float] = None
        self._guide_mm: Optional[float] = None
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def set_markers(
        self,
        mouse_mm: Optional[float],
        guide_mm: Optional[float],
    ) -> None:
        if self._mouse_mm != mouse_mm or self._guide_mm != guide_mm:
            self._mouse_mm = mouse_mm
            self._guide_mm = guide_mm
            self.update()

    def paintEvent(self, event) -> None:
        view = self._view
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        bg, paper_bg, tick_col, text_col, border_col = _ruler_palette()
        p = QPainter(self)
        p.fillRect(self.rect(), bg)

        page = view.controller.doc.page
        zoom = view.current_zoom()
        step, sub = _pick_ruler_step(zoom)
        sub_step = step / sub

        horiz = self._orient == Qt.Horizontal
        vp_span = view.viewport().width() if horiz else view.viewport().height()
        if vp_span <= 0:
            return

        # 用视图变换直接反算视口两端对应的页面 mm 范围
        s0 = view.mapToScene(QPoint(0, 0))
        s1 = view.mapToScene(QPoint(view.viewport().width(), view.viewport().height()))
        if horiz:
            mm_min, mm_max = min(s0.x(), s1.x()), max(s0.x(), s1.x())
            page_lo, page_hi = 0.0, float(page.width)
        else:
            mm_min, mm_max = min(s0.y(), s1.y()), max(s0.y(), s1.y())
            page_lo, page_hi = 0.0, float(page.height)

        def _mm_to_px(mm: float) -> float:
            pt = view.mapFromScene(QPointF(mm, 0.0) if horiz else QPointF(0.0, mm))
            return float(pt.x() if horiz else pt.y())

        # 纸张范围底色略区分纸外工作台区域
        p_lo = _mm_to_px(page_lo)
        p_hi = _mm_to_px(page_hi)
        a_px, b_px = min(p_lo, p_hi), max(p_lo, p_hi)
        if horiz:
            p.fillRect(QRectF(a_px, 0, max(0.0, b_px - a_px), h - 1), paper_bg)
        else:
            p.fillRect(QRectF(0, a_px, w - 1, max(0.0, b_px - a_px)), paper_bg)

        f = QFont(self.font())
        f.setPointSize(7)
        p.setFont(f)
        fm = p.fontMetrics()

        import math
        first = math.floor(mm_min / sub_step) * sub_step
        last = mm_max + sub_step
        k0 = int(round(first / sub_step))
        k1 = int(math.ceil(last / sub_step))
        # 极端缩小时兜底避免循环过长
        if k1 - k0 > 1200:
            sub = 1
            sub_step = step
            k0 = int(math.floor(mm_min / step))
            k1 = int(math.ceil(mm_max / step))

        tick_pen = QPen(tick_col, 1)
        for k in range(k0, k1 + 1):
            val = k * sub_step
            px = _mm_to_px(val)
            if px < -2 or px > (w if horiz else h) + 2:
                continue
            is_major = (sub <= 1) or (k % sub == 0)
            tick_len = 8 if is_major else 4
            p.setPen(tick_pen)
            if horiz:
                p.drawLine(QPointF(px, h - 1), QPointF(px, h - 1 - tick_len))
                if is_major:
                    p.setPen(text_col)
                    label = f"{val:.0f}"
                    p.drawText(QPointF(px + 2, fm.ascent() + 1), label)
            else:
                p.drawLine(QPointF(w - 1, px), QPointF(w - 1 - tick_len, px))
                if is_major:
                    p.setPen(text_col)
                    label = f"{val:.0f}"
                    p.save()
                    p.translate(fm.ascent() + 1, px - 2)
                    p.rotate(-90)
                    p.drawText(QPointF(0, 0), label)
                    p.restore()

        # 鼠标位置细指示线
        if self._mouse_mm is not None:
            mpx = _mm_to_px(self._mouse_mm)
            p.setPen(QPen(QColor(tick_col.red(), tick_col.green(), tick_col.blue(), 190), 1))
            if horiz:
                p.drawLine(QPointF(mpx, 0), QPointF(mpx, h - 1))
            else:
                p.drawLine(QPointF(0, mpx), QPointF(w - 1, mpx))

        # 拖动对象左上角高亮刻度标记
        if self._guide_mm is not None:
            gpx = _mm_to_px(self._guide_mm)
            p.setPen(QPen(COLOR_RULER_GUIDE, 1.5))
            if horiz:
                p.drawLine(QPointF(gpx, 0), QPointF(gpx, h - 1))
            else:
                p.drawLine(QPointF(0, gpx), QPointF(w - 1, gpx))

        # 底/右分隔边线
        p.setPen(QPen(border_col, 1))
        if horiz:
            p.drawLine(0, h - 1, w - 1, h - 1)
        else:
            p.drawLine(w - 1, 0, w - 1, h - 1)

# ---- 缩放后的显示缓存重建 ------------------------------------------------
# 对象在平移/缩放期间直接用按“上次静止时分辨率”渲染的位图（与笔画数
# 无关），停手后分批按新分辨率重建；整轮完成后一次性替换，避免新旧缓存
# 混排导致同一页线条粗细/深浅不一。
CACHE_REFRESH_IDLE_MS = 80      # 最后一次缩放/滚轮后等多久再重建
CACHE_REFRESH_SLICE_MS = 8      # 每轮最多占用 GUI 线程多久（之后让出事件循环）
CACHE_REFRESH_STEP_MS = 0       # 让出后立即继续（0=下一轮事件循环）

# 滚轮/滚动条移动期间关掉位图平滑插值：参考图缓存是整页位图，双线性
# 重采样每帧要十几毫秒；停手后恢复平滑（缓存批次未提交时继续延后，
# 避免旧图在批次中途突然变糊）。
SMOOTH_RESTORE_IDLE_MS = 140


class CanvasView(QGraphicsView):
    """写字机内容画布。"""

    mouseMoved = Signal(QPointF)   # scene 坐标(mm)
    zoomChanged = Signal(float)
    penMarkerMoved = Signal(float, float)   # 笔位标记拖动到页面坐标(mm)
    interactionStarted = Signal()  # 用户开始交互（按下/滚轮/拖动中），供
                                   # 后台任务让路（如字体缩略图解析暂停）

    def __init__(self, controller: DocumentController, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller

        self._scene = QGraphicsScene(self)
        # 关掉场景的空间索引（BSP 树）：画布上每个文档对象只有一个 item，
        # 索引带来的收益可以忽略，而它每次增删/移动 item 都要维护树结构，
        # 绘制时还要走 Qt 内部那套索引链遍历——0.2.0 的四次段错误（core
        # 里 Qt 绘制链路走指针链走进了一块字体数据缓冲区）都落在这一带。
        # NoIndex 下 Qt 直接用按 z 值排序的 item 表，项数少时更快也更稳。
        self._scene.setItemIndexMethod(QGraphicsScene.ItemIndexMethod.NoIndex)
        self.setScene(self._scene)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setRubberBandSelectionMode(Qt.IntersectsItemShape)
        self.setTransformationAnchor(QGraphicsView.NoAnchor)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        # 局部重绘：拖动/旋转对象时只重画受影响的区域（全视口重绘在带
        # 参考图+网格的画面上每帧成本太高，旋转手感发卡）。标记/原点
        # 标注变化处都显式调用 viewport().update()，不受影响。
        self.setViewportUpdateMode(QGraphicsView.MinimalViewportUpdate)
        # 背景缓存：网格/纸面/边框/参考线只画一次，之后每帧直接贴缓存。
        # 拖动参考图/对象时曝光区要连同背景一起重画，A4 网格逐线重画在
        # 实机（HiDPI 大窗口）上是拖动卡顿的大头——实测移动 6.3ms/帧 →
        # 0.54ms/帧，平移也更快。视图变形/尺寸变化时 Qt 会自动失效缓存；
        # 页面几何变化在 _update_scene_rect 里、参考线开关在下面的属性
        # setter 里显式失效。**滚动条滚动 Qt 不会重建缓存**（网格会"冻"
        # 在旧位置、与场景错位）——由下面的 scrollContentsBy 失效。
        self.setCacheMode(QGraphicsView.CacheBackground)
        self.setMouseTracking(True)
        self.setBackgroundBrush(_bg_color())

        self._items: dict[str, ObjectGraphicsItem] = {}
        self._ref_items: dict[str, ReferenceGraphicsItem] = {}
        self._panning = False
        self._pan_start = QPoint()
        self._pick_mode = False
        self._pick_callback: Optional[Callable] = None
        self._pick_hint = ""        # 笔位标记
        self._marker: Optional[tuple[float, float]] = None
        self._marker_dragging = False
        # 笔画编辑工具（由主窗口在进入模式时注入 StrokeEditor；None=未启用）
        self.stroke_editor = None
        self.setFocusPolicy(Qt.StrongFocus)   # 接收 Esc 退出笔画编辑
        # 机械原点标注：(原点页面坐标, X 轴单位方向, Y 轴单位方向)，页面 mm
        self._origin: Optional[tuple[tuple[float, float],
                                     tuple[float, float],
                                     tuple[float, float]]] = None
        self._show_page_guide = True    # 是否绘制页边距参考线
        self._show_rulers = True        # 是否显示顶部/左侧标尺
        self._drag_guide_pt: Optional[tuple[float, float]] = None
        self._mouse_scene_pos: Optional[tuple[float, float]] = None
        self._h_ruler = _CanvasRuler(self, Qt.Horizontal)
        self._v_ruler = _CanvasRuler(self, Qt.Vertical)
        self._ruler_corner = _RulerCorner(self)
        self.setViewportMargins(RULER_SIZE, RULER_SIZE, 0, 0)
        self._layout_rulers()
        # 背景缓存对应的页面几何（变化时失效缓存）
        self._bg_page_key: Optional[tuple] = None
        # 视口浮动控件（笔画编辑操作条）：(widget, 锚定位置)，滚动后被
        # blit 挪走时复位
        self._overlays: list[tuple, QPoint] = []

        # 缩放停手后逐个对象重建显示缓存（见 _refresh_item_caches）
        self._cache_timer = QTimer(self)
        self._cache_timer.setSingleShot(True)
        self._cache_timer.timeout.connect(self._refresh_item_caches)
        self._cache_queue: list = []
        # 暂存本轮新位图，全部对象都渲染完后再一次性替换。这样缩放后不会
        # 出现「先刷新的对象细、后刷新的对象粗」的中间态：画面上要么全是
        # 旧图（按同一比例缩放），要么全换成新图。
        self._cache_batch: dict = {}
        #: 每次缩放/平移/文档变化都 +1；旧批次的结果按代作废
        self._cache_gen = 0
        self._smooth_timer = QTimer(self)
        self._smooth_timer.setSingleShot(True)
        self._smooth_timer.timeout.connect(self._restore_smooth_pixmaps)
        # 复杂对象的位图在后台线程渲染，这里定时取回（不阻塞事件循环）
        # item -> (token, generation)
        self._pending_cache: dict = {}
        self._async_timer = QTimer(self)
        self._async_timer.setInterval(30)
        self._async_timer.timeout.connect(self._poll_async_caches)

        controller.documentChanged.connect(self.sync_scene)
        controller.documentReplaced.connect(self.rebuild_scene)
        self._scene.selectionChanged.connect(self._on_scene_selection)

        self.rebuild_scene()

    # --------------------------------------------------------------- 场景同步
    def rebuild_scene(self) -> None:
        self._scene.clear()
        self._items.clear()
        self._ref_items.clear()
        # 旧对象已被删除：作废排队中的缓存重建与已暂存的新位图
        self._cache_gen += 1
        self._cache_queue = []
        self._cache_batch.clear()
        self._pending_cache.clear()
        self._cache_timer.stop()
        self._async_timer.stop()
        # 参考层在底层（负 z），书写对象在上层
        for i, ref in enumerate(self.controller.doc.references):
            item = ReferenceGraphicsItem(ref, self.controller)
            item.setZValue(-1000 + i)
            self._scene.addItem(item)
            self._ref_items[ref.id] = item
        for i, obj in enumerate(self.controller.doc.objects):
            item = ObjectGraphicsItem(obj, self.controller)
            item.setZValue(i)
            self._scene.addItem(item)
            self._items[obj.id] = item
        self._update_scene_rect()
        self.viewport().update()

    def sync_scene(self) -> None:
        doc = self.controller.doc

        alive_refs: set[str] = set()
        for i, ref in enumerate(doc.references):
            alive_refs.add(ref.id)
            item = self._ref_items.get(ref.id)
            if item is None:
                item = ReferenceGraphicsItem(ref, self.controller)
                self._scene.addItem(item)
                self._ref_items[ref.id] = item
            item.ref = ref
            item.setZValue(-1000 + i)
            item.sync()
        for rid in list(self._ref_items):
            if rid not in alive_refs:
                item = self._ref_items.pop(rid)
                self._scene.removeItem(item)

        alive: set[str] = set()
        for i, obj in enumerate(doc.objects):
            alive.add(obj.id)
            item = self._items.get(obj.id)
            if item is None:
                item = ObjectGraphicsItem(obj, self.controller)
                self._scene.addItem(item)
                self._items[obj.id] = item
            item.obj = obj
            item.setZValue(i)
            item.sync()
        for oid in list(self._items):
            if oid not in alive:
                item = self._items.pop(oid)
                self._scene.removeItem(item)

        self._update_scene_rect()

        # 笔画编辑会话的世界缓存随文档刷新（撤销/重做后高亮/手柄否则
        # 会拿旧缓存画在旧位置，留下残影，直到点击画布才消失）
        se = self.stroke_editor
        if se is not None:
            se.on_document_synced()
        # 外部撤销/删对象/切页后若已无图元处于拖动中，清除可能残留的辅助垂线
        dragging = any(
            getattr(it, "_drag_kind", None) == "move"
            for it in (*self._items.values(), *self._ref_items.values())
        )
        if not dragging and self._drag_guide_pt is not None:
            self.set_drag_guide_point(None)

    def sync_object(self, obj) -> None:
        """只同步单个书写对象（轻量；供拖动重排等高频路径使用）。

        :meth:`sync_scene` 会遍历全部对象/参考图并对每个 item 调
        ``update()``——高频调用时（拖宽度手柄）无关的参考图也被反复标脏，
        整视口跟着重绘。对象还没有 item 时（刚添加未同步过）退化为全量。
        """
        item = self._items.get(obj.id)
        if item is None:
            self.sync_scene()
            return
        item.sync()

    def _update_scene_rect(self) -> None:
        page = self.controller.doc.page
        pad = 40.0
        self.setSceneRect(QRectF(-pad, -pad, page.width + 2 * pad, page.height + 2 * pad))
        # 页面几何（尺寸/边距）或辅助线配置变了 → 画进背景缓存的纸框/辅助线已过期。
        # setSceneRect 相同值时 Qt 不会失效缓存，边距或辅助线单独改必须这里兜底。
        guide_cfg = normalized_guide(page.guide) or default_guide()
        guide_key = tuple(sorted(guide_cfg.items()))
        key = (page.width, page.height, page.margin, guide_key)
        if key != self._bg_page_key:
            self._bg_page_key = key
            self.resetCachedContent()
        self._update_rulers()

    def _layout_rulers(self) -> None:
        """按当前视图内矩形摆放顶部标尺、左侧标尺与角标。"""
        show = self._show_rulers
        self._h_ruler.setVisible(show)
        self._v_ruler.setVisible(show)
        self._ruler_corner.setVisible(show)
        if not show:
            return
        vp = self.viewport().geometry()
        top = vp.top() - RULER_SIZE
        left = vp.left() - RULER_SIZE
        self._ruler_corner.setGeometry(left, top, RULER_SIZE, RULER_SIZE)
        self._h_ruler.setGeometry(vp.left(), top, vp.width(), RULER_SIZE)
        self._v_ruler.setGeometry(left, vp.top(), RULER_SIZE, vp.height())
        self._ruler_corner.raise_()
        self._h_ruler.raise_()
        self._v_ruler.raise_()

    def _update_rulers(self) -> None:
        if not getattr(self, "_show_rulers", False):
            return
        mx = self._mouse_scene_pos[0] if self._mouse_scene_pos is not None else None
        my = self._mouse_scene_pos[1] if self._mouse_scene_pos is not None else None
        gx = self._drag_guide_pt[0] if self._drag_guide_pt is not None else None
        gy = self._drag_guide_pt[1] if self._drag_guide_pt is not None else None
        self._h_ruler.set_markers(mx, gx)
        self._v_ruler.set_markers(my, gy)
        self._h_ruler.update()
        self._v_ruler.update()
        self._ruler_corner.update()

    def _drag_guide_dirty_rects(self, pt: Optional[tuple[float, float]]) -> list[QRect]:
        """计算单组辅助垂线与坐标读数气泡在视口内的局部脏矩形列表。"""
        if pt is None:
            return []
        vp_rect = self.viewport().rect()
        vp = QPointF(self.mapFromScene(QPointF(pt[0], pt[1])))
        vx, vy = int(round(vp.x())), int(round(vp.y()))
        pad = 6
        rects = [
            QRect(vx - pad, 0, pad * 2 + 1, max(0, vy) + pad + 1),
            QRect(0, vy - pad, max(0, vx) + pad + 1, pad * 2 + 1),
        ]
        # 与 _draw_drag_guides 气泡定位逻辑保持一致并留足余量
        txt = f"{pt[0]:.1f}, {pt[1]:.1f}"
        f = QFont(self.font())
        f.setPointSize(8)
        fm = self.fontMetrics()
        tw = max(fm.horizontalAdvance(txt), int(len(txt) * 8)) + 16
        th = max(fm.height(), 18) + 12
        lx = int(vp.x()) + 6
        ly = int(vp.y()) - th - 4
        if ly < 2:
            ly = int(vp.y()) + 6
        if lx + tw > vp_rect.width() - 2:
            lx = int(vp.x()) - tw - 6
        rects.append(QRect(lx - 4, ly - 4, tw + 8, th + 8))
        return [r.intersected(vp_rect) for r in rects if r.intersects(vp_rect)]

    def set_drag_guide_point(self, pt: Optional[tuple[float, float]]) -> None:
        """设置拖动对象的左上角辅助垂线坐标（mm）；传 None 清除（仅局部重绘脏区）。"""
        norm = (float(pt[0]), float(pt[1])) if pt is not None else None
        if norm != self._drag_guide_pt:
            old_pt = self._drag_guide_pt
            self._drag_guide_pt = norm
            self._update_rulers()
            dirty = self._drag_guide_dirty_rects(old_pt) + self._drag_guide_dirty_rects(norm)
            for r in dirty:
                if not r.isEmpty():
                    self.viewport().update(r)

    @property
    def show_rulers(self) -> bool:
        return self._show_rulers

    @show_rulers.setter
    def show_rulers(self, on: bool) -> None:
        flag = bool(on)
        if flag == self._show_rulers:
            return
        self._show_rulers = flag
        if flag:
            self.setViewportMargins(RULER_SIZE, RULER_SIZE, 0, 0)
        else:
            self.setViewportMargins(0, 0, 0, 0)
        self._layout_rulers()
        self._update_rulers()

    def focusOutEvent(self, event) -> None:  # noqa: N802
        if self._drag_guide_pt is not None:
            self.set_drag_guide_point(None)
        super().focusOutEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._layout_rulers()
        self._update_rulers()

    @property
    def show_page_guide(self) -> bool:
        return self._show_page_guide

    @show_page_guide.setter
    def show_page_guide(self, on: bool) -> None:
        if bool(on) == self._show_page_guide:
            return
        self._show_page_guide = bool(on)
        self.resetCachedContent()

    def _on_scene_selection(self) -> None:
        self.controller.notify_selection()

    # --------------------------------------------------------------- 选择
    def selected_objects(self):
        return [it.obj for it in self._scene.selectedItems()
                if isinstance(it, ObjectGraphicsItem)]

    def selected_references(self):
        return [it.ref for it in self._scene.selectedItems()
                if isinstance(it, ReferenceGraphicsItem)]

    def selected_models(self) -> list:
        """被选中的书写对象 + 参考图（统一下标）。"""
        return self.selected_objects() + self.selected_references()

    def select_object(self, obj) -> None:
        self._scene.clearSelection()
        item = self._items.get(obj.id)
        if item is not None:
            item.setSelected(True)
            self.ensureVisible(item, 40, 40)

    def select_reference(self, ref) -> None:
        item = self._ref_items.get(ref.id)
        if item is not None:
            self._scene.clearSelection()
            item.setSelected(True)
            self.ensureVisible(item, 40, 40)

    def clear_selection(self) -> None:
        self._scene.clearSelection()

    def refresh_reference(self, ref) -> None:
        """参考图路径/尺寸变化后强制重载位图。"""
        item = self._ref_items.get(ref.id)
        if item is not None:
            item.invalidate_cache()

    # --------------------------------------------------------------- 笔位标记
    def set_pen_marker(self, pos: Optional[tuple[float, float]]) -> None:
        if self._marker_dragging:
            return          # 拖动中标记以鼠标为准，忽略程序回写（松手后统一刷新）
        self._marker = pos
        self.viewport().update()

    def pen_marker(self) -> Optional[tuple[float, float]]:
        return self._marker

    def set_machine_origin(self, pos: Optional[tuple[float, float]],
                           x_dir: tuple[float, float] = (1.0, 0.0),
                           y_dir: tuple[float, float] = (0.0, 1.0)) -> None:
        """设置机械原点标注（页面坐标 + X/Y 轴单位方向）；pos=None 隐藏。

        机械原点恒定在纸张左上角（由主窗口传入），X 沿顶边向右、Y 沿
        左边向下，不随起点拖动/纸张旋转变化。
        """
        self._origin = None if pos is None else (pos, x_dir, y_dir)
        self.viewport().update()

    def machine_origin(self):
        """当前机械原点标注 (原点页面坐标, X 方向, Y 方向)；未设置返回 None。"""
        return self._origin

    def _marker_view_pos(self) -> Optional[QPointF]:
        if self._marker is None:
            return None
        return QPointF(self.mapFromScene(QPointF(self._marker[0], self._marker[1])))

    def _hit_marker(self, view_pos: QPoint) -> bool:
        p = self._marker_view_pos()
        if p is None:
            return False
        return (abs(view_pos.x() - p.x()) <= MARKER_HIT_PX
                and abs(view_pos.y() - p.y()) <= MARKER_HIT_PX)

    # ----------------------------------------------------------------- 背景
    def refresh_theme(self) -> None:
        """主题热切换时更新工作台底色并失效背景缓存。"""
        self.setBackgroundBrush(_bg_color())
        self.resetCachedContent()
        self._update_rulers()
        self.viewport().update()

    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:
        painter.fillRect(rect, _bg_color())

        page = self.controller.doc.page
        page_rect = QRectF(0.0, 0.0, page.width, page.height)
        painter.fillRect(page_rect, COLOR_PAPER)

        # 仅在页面内绘制辅助线（仅画布显示，绝不参与 G-code 导出）
        painter.save()
        painter.setClipRect(page_rect)
        self._draw_page_guide(painter, page)
        painter.restore()

        # 页边距参考线（帮助对齐纸内区域）
        if self.show_page_guide and page.margin > 0:
            mb = page.margin_bbox()
            if mb.width > 0 and mb.height > 0:
                gp = QPen(COLOR_GUIDE)
                gp.setCosmetic(True)
                gp.setWidthF(1.0)
                gp.setStyle(Qt.DashLine)
                painter.setPen(gp)
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(QRectF(mb.x0, mb.y0, mb.width, mb.height))

        border = QPen(COLOR_PAGE_BORDER)
        border.setCosmetic(True)
        border.setWidthF(1.4)
        painter.setPen(border)
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(page_rect)

    def _draw_page_guide(self, painter: QPainter, page) -> None:
        """按页面辅助线样式与旋转角度绘制网格、横线或双横线（仅画布可见，不进导出）。"""
        g = normalized_guide(getattr(page, "guide", None)) or default_guide()
        style = g["style"]
        if style == GUIDE_NONE:
            return
        rot = int(g.get("rotation", 0) or 0) % 360
        if rot == 90:
            src_w, src_h = page.height, page.width
            xf, _, _ = page_rotation(ROTATE_CW, src_w, src_h)
        elif rot == 180:
            src_w, src_h = page.width, page.height
            xf, _, _ = page_rotation(ROTATE_180, src_w, src_h)
        elif rot == 270:
            src_w, src_h = page.height, page.width
            xf, _, _ = page_rotation(ROTATE_CCW, src_w, src_h)
        else:
            src_w, src_h = page.width, page.height
            xf = None

        if xf is not None:
            painter.save()
            painter.setTransform(
                QTransform(xf.a, xf.b, xf.c, xf.d, xf.e, xf.f), combine=True)
        try:
            if style in (GUIDE_LINES, GUIDE_DOUBLE_LINES):
                self._draw_ruled_lines(
                    painter, src_w, src_h, g, double=(style == GUIDE_DOUBLE_LINES))
                return

            # 默认与自定义横纵向网格
            line_w = max(0.5, min(6.0, float(g.get("line_width", DEFAULT_GUIDE_LINE_WIDTH))))
            minor_col, major_col = _resolve_guide_colors(GUIDE_GRID, str(g.get("color", "") or ""))
            step_x = max(1.0, float(g.get("grid_x", 10.0) or 10.0))
            step_y = max(1.0, float(g.get("grid_y", 10.0) or 10.0))
            while src_w / step_x > 160.0:
                step_x *= 2.0
            while src_h / step_y > 160.0:
                step_y *= 2.0

            minor = QPen(minor_col)
            minor.setCosmetic(True)
            minor.setWidthF(line_w)
            major = QPen(major_col)
            major.setCosmetic(True)
            major.setWidthF(min(line_w * 1.25, line_w + 0.6))

            minor_path = QPainterPath()
            major_path = QPainterPath()

            ix = 0
            while ix * step_x <= src_w + 1e-6:
                x = ix * step_x
                path = major_path if (ix % 5 == 0) else minor_path
                path.moveTo(x, 0.0)
                path.lineTo(x, src_h)
                ix += 1

            iy = 0
            while iy * step_y <= src_h + 1e-6:
                y = iy * step_y
                path = major_path if (iy % 5 == 0) else minor_path
                path.moveTo(0.0, y)
                path.lineTo(src_w, y)
                iy += 1

            painter.setPen(minor)
            painter.drawPath(minor_path)
            painter.setPen(major)
            painter.drawPath(major_path)
        finally:
            if xf is not None:
                painter.restore()

    def _draw_ruled_lines(self, painter: QPainter, page_w: float, page_h: float,
                          g: dict, *, double: bool) -> None:
        """按四向留白在源纸张坐标系内绘制水平横线或双横线（不受页边距虚线框限制，Y 向上）。"""
        spacing = max(2.0, float(g.get("line_spacing", 8.0) or 8.0))
        top_m = max(0.0, float(g.get("top_margin", 20.0) if g.get("top_margin") is not None else 20.0))
        bot_m = max(0.0, float(g.get("bottom_margin", 15.0) if g.get("bottom_margin") is not None else 15.0))
        left_m = max(0.0, float(g.get("left_margin", 10.0) if g.get("left_margin") is not None else 10.0))
        right_m = max(0.0, float(g.get("right_margin", 10.0) if g.get("right_margin") is not None else 10.0))
        double_gap = max(0.5, float(g.get("double_gap", 2.0) or 2.0))

        x0 = max(0.0, min(left_m, page_w))
        x1 = max(0.0, min(page_w - right_m, page_w))
        if x1 <= x0 + 1e-6:
            return

        main_path = QPainterPath()
        sub_path = QPainterPath()
        y_head = page_h - top_m
        y_min = bot_m - 1e-6

        if y_head >= y_min:
            main_path.moveTo(x0, y_head)
            main_path.lineTo(x1, y_head)
        k = 1
        while True:
            y = y_head - k * spacing
            if y < y_min:
                break
            main_path.moveTo(x0, y)
            main_path.lineTo(x1, y)
            if double and double_gap < spacing - 0.4:
                y_sub = y + double_gap
                sub_path.moveTo(x0, y_sub)
                sub_path.lineTo(x1, y_sub)
            k += 1

        line_w = max(0.5, min(6.0, float(g.get("line_width", DEFAULT_GUIDE_LINE_WIDTH))))
        style = GUIDE_DOUBLE_LINES if double else GUIDE_LINES
        main_col, sub_col = _resolve_guide_colors(style, str(g.get("color", "") or ""))

        if not sub_path.isEmpty():
            sp = QPen(sub_col)
            sp.setCosmetic(True)
            sp.setWidthF(max(0.6, line_w * 0.75))
            sp.setStyle(Qt.DotLine)
            painter.setPen(sp)
            painter.drawPath(sub_path)
        if not main_path.isEmpty():
            mp = QPen(main_col)
            mp.setCosmetic(True)
            mp.setWidthF(line_w)
            painter.setPen(mp)
            painter.drawPath(main_path)

    # --------------------------------------------------------------- 前景
    def drawForeground(self, painter: QPainter, rect: QRectF) -> None:
        """在最上层绘制笔位标记与机械原点/坐标轴标注。

        鼠标坐标不再画在画布上（状态栏右下角已有显示），也就不需要
        鼠标移动时全视口重绘——大参考图下拖动明显更流畅。
        """
        # 笔画编辑的高亮/手柄：场景坐标（mm）绘制，线宽用 cosmetic 保持像素宽
        se = self.stroke_editor
        if se is not None and (se.active or se.is_dragging()):
            painter.save()
            se.paint(painter)
            painter.restore()
        painter.save()
        painter.resetTransform()
        if self._drag_guide_pt is not None:
            self._draw_drag_guides(painter, self._drag_guide_pt)
        if self._origin is not None:
            self._draw_machine_origin(painter)
        if self._marker is not None:
            self._draw_pen_marker(painter)
        painter.restore()

    def _draw_drag_guides(
        self,
        painter: QPainter,
        pt: tuple[float, float],
    ) -> None:
        """在视口中绘制拖动对象左上角到顶部/左侧标尺的虚线垂线与坐标读数。"""
        vp = QPointF(self.mapFromScene(QPointF(pt[0], pt[1])))
        pen = QPen(COLOR_RULER_GUIDE)
        pen.setWidthF(1.0)
        pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.drawLine(QPointF(vp.x(), 0.0), vp)
        painter.drawLine(QPointF(0.0, vp.y()), vp)

        # 在交点右上旁显示紧凑坐标读数（避开对象自身遮挡）
        txt = f"{pt[0]:.1f}, {pt[1]:.1f}"
        f = QFont(self.font())
        f.setPointSize(8)
        painter.setFont(f)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(txt) + 8
        th = fm.height() + 4
        lx = vp.x() + 6.0
        ly = vp.y() - th - 4.0
        if ly < 2.0:
            ly = vp.y() + 6.0
        if lx + tw > self.viewport().width() - 2:
            lx = vp.x() - tw - 6.0
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 125, 175, 220))
        painter.drawRoundedRect(QRectF(lx, ly, tw, th), 3.0, 3.0)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(QRectF(lx, ly, tw, th), Qt.AlignCenter, txt)

    def _draw_machine_origin(self, painter: QPainter) -> None:
        """机械原点：圆圈十字 + 两根不同颜色的轴箭头（X 红、Y 绿，屏幕像素尺寸）。"""
        pos, x_dir, y_dir = self._origin
        # mapFromScene 返回 QPoint，与 QPointF 混算在 PySide6 里会炸，先包一层
        vp = QPointF(self.mapFromScene(QPointF(pos[0], pos[1])))

        def _screen_dir(d: tuple[float, float]) -> QPointF:
            # 页面 Y 向上、视图变换里翻了 Y，方向一律用两点换算，别手推符号
            p2 = QPointF(pos[0] + d[0], pos[1] + d[1])
            s2 = QPointF(self.mapFromScene(p2))
            vec = s2 - vp
            n = vec.manhattanLength()
            return vec / n if n > 1e-9 else QPointF(1, 0)

        pen = QPen(COLOR_ORIGIN)
        pen.setWidthF(1.6)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(vp, ORIGIN_RADIUS_PX, ORIGIN_RADIUS_PX)
        painter.drawLine(QPointF(vp.x() - 8, vp.y()), QPointF(vp.x() - 4, vp.y()))
        painter.drawLine(QPointF(vp.x() + 4, vp.y()), QPointF(vp.x() + 8, vp.y()))
        painter.drawLine(QPointF(vp.x(), vp.y() - 8), QPointF(vp.x(), vp.y() - 4))
        painter.drawLine(QPointF(vp.x(), vp.y() + 4), QPointF(vp.x(), vp.y() + 8))

        font = painter.font()
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        fm = painter.fontMetrics()
        for d, label, color in ((x_dir, "X", COLOR_AXIS_X),
                                (y_dir, "Y", COLOR_AXIS_Y)):
            sdir = _screen_dir(d)
            tip = vp + sdir * ORIGIN_AXIS_PX
            axpen = QPen(color)
            axpen.setWidthF(1.6)
            painter.setPen(axpen)
            painter.drawLine(vp, tip)
            # 箭头头部
            back = vp + sdir * (ORIGIN_AXIS_PX - 7.0)
            side = QPointF(-sdir.y(), sdir.x()) * 3.0
            painter.setBrush(color)
            painter.drawPolygon(QPolygonF([tip, back + side, back - side]))
            painter.setBrush(Qt.NoBrush)
            # 轴标签放在箭头稍外，颜色与轴一致
            lp = vp + sdir * (ORIGIN_AXIS_PX + 8.0)
            painter.drawText(QPointF(lp.x() - fm.horizontalAdvance(label) / 2,
                                     lp.y() + fm.ascent() / 2), label)

    def _draw_pen_marker(self, painter: QPainter) -> None:
        vp = QPointF(self.mapFromScene(QPointF(self._marker[0], self._marker[1])))
        pen = QPen(COLOR_MARKER)
        pen.setWidthF(1.8)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        r = MARKER_RADIUS_PX
        painter.drawEllipse(vp, r, r)
        painter.drawLine(QPointF(vp.x() - r - 5, vp.y()), QPointF(vp.x() + r + 5, vp.y()))
        painter.drawLine(QPointF(vp.x(), vp.y() - r - 5), QPointF(vp.x(), vp.y() + r + 5))
        tri = QPolygonF([QPointF(vp.x() - 4, vp.y() - r - 12),
                         QPointF(vp.x() + 4, vp.y() - r - 12),
                         QPointF(vp.x(), vp.y() - r - 4)])
        painter.setBrush(COLOR_MARKER)
        painter.drawPolygon(tri)

    def leaveEvent(self, event) -> None:
        self._mouse_scene_pos = None
        self._update_rulers()
        se = self.stroke_editor
        if se is not None and se.active:
            se.update_hover(None)        # 鼠标移出画布 → 清除悬停高亮
        super().leaveEvent(event)

    # ------------------------------------------------------------ 键盘
    def keyPressEvent(self, event) -> None:
        se = self.stroke_editor
        if (se is not None and se.active
                and event.key() == Qt.Key_Escape):
            se.requestExit.emit()      # 主窗口负责退出笔画编辑模式
            event.accept()
            return
        super().keyPressEvent(event)

    # ----------------------------------------------------------------- 缩放
    def current_zoom(self) -> float:
        return abs(self.transform().m11()) or 1.0

    def wheelEvent(self, event) -> None:
        self.interactionStarted.emit()
        factor = 1.0015 ** event.angleDelta().y()
        self._zoom_at(event.position().toPoint(), factor)
        event.accept()

    def _zoom_at(self, view_pos: QPoint, factor: float) -> None:
        old_scene = self.mapToScene(view_pos)
        new_zoom = max(MIN_ZOOM, min(MAX_ZOOM, self.current_zoom() * factor))
        factor = new_zoom / self.current_zoom()
        if abs(factor - 1.0) < 1e-9:
            return
        self._begin_fast_rendering()
        # 以鼠标位置为锚：缩放后修正平移，使锚点 scene 坐标不变
        self.scale(factor, factor)
        new_scene = self.mapToScene(view_pos)
        delta = new_scene - old_scene
        self.translate(delta.x(), delta.y())
        self.zoomChanged.emit(self.current_zoom())
        self._update_rulers()
        self._schedule_cache_refresh()

    # ------------------------------------------------- 显示缓存的延迟重建
    def _has_cached_items(self) -> bool:
        """是否存在依赖显示缓存的对象（参考图，或降级模式下的笔画对象）。"""
        for it in self._scene.items():
            if not isinstance(it, (ObjectGraphicsItem, ReferenceGraphicsItem)):
                continue
            if not it.isVisible():
                continue
            if isinstance(it, ReferenceGraphicsItem):
                return True
            if not it._use_native_for_item():
                return True
        return False

    def _schedule_cache_refresh(self) -> None:
        """缩放/平移停手后再按新分辨率重建对象位图。

        连续滚轮期间不断顺延；新的缩放会作废旧批次（已暂存的新位图一起
        丢弃），画面上继续显示同一批旧缓存，不会出现新旧混排。
        """
        self._cache_gen += 1
        self._cache_queue = []
        self._cache_batch.clear()
        self._pending_cache.clear()
        self._async_timer.stop()
        if not self._has_cached_items():
            self._cache_timer.stop()
            return
        self._cache_timer.start(CACHE_REFRESH_IDLE_MS)

    # --------------------------------------------- 交互期间的快速绘制开关
    def _begin_fast_rendering(self) -> None:
        """滚轮/滚动条移动期间关掉位图平滑插值，停手后恢复。"""
        if not self._has_cached_items():
            return
        hints = self.renderHints()
        if hints & QPainter.SmoothPixmapTransform:
            self.setRenderHints(hints & ~QPainter.SmoothPixmapTransform)
        self._smooth_timer.start(SMOOTH_RESTORE_IDLE_MS)

    def _restore_smooth_pixmaps(self) -> None:
        # 参考图拖拽期间由 items 自己控制平滑开关，别在拖拽中途又打开
        if any(getattr(it, "_drag_kind", None) for it in self._scene.items()):
            self._smooth_timer.start(SMOOTH_RESTORE_IDLE_MS)
            return
        # 缓存整轮刷新还没提交：旧位图仍在按最近邻放大。此时恢复双线性
        # 会让同一批旧图突然变糊/变浅；等提交后再恢复，画面只变一次。
        if (self._cache_timer.isActive() or self._cache_queue
                or self._pending_cache or self._cache_batch):
            self._smooth_timer.start(SMOOTH_RESTORE_IDLE_MS)
            return
        self.setRenderHints(self.renderHints() | QPainter.SmoothPixmapTransform)
        self.viewport().update()

    def _refresh_item_caches(self) -> None:
        """开始一轮可见对象的缓存重建（每次缩放/平移停手后调用一次）。

        重建按“8ms 时间片、让出事件循环”进行，但新位图先暂存在
        ``_cache_batch`` 里，等整轮对象都完成后 :meth:`_commit_cache_batch`
        一次性替换。这样缩放后不会出现半屏细线、半屏粗线的中间态；在
        提交之前画面继续使用同一批旧缓存，缩放比例一致，粗细也一致。

        缓存分辨率必须与当前视图一致：放大方向要重建（否则位图被放大
        发虚），缩小方向同样要重建（位图里的线宽按建图分辨率烘焙，缩小
        贴图会让线宽和颜色一起变浅）。
        """
        # 新一轮：旧批次的暂存结果和异步任务全部作废（旧缓存不受影响）
        self._cache_gen += 1
        gen = self._cache_gen
        self._cache_queue = []
        self._cache_batch.clear()
        self._pending_cache.clear()
        self._async_timer.stop()

        view_ppm = self.current_zoom() * max(1.0, self.devicePixelRatioF())
        rect = self.mapToScene(self.viewport().rect()).boundingRect()
        queue = []
        for it in self._scene.items():
            if not isinstance(it, (ObjectGraphicsItem, ReferenceGraphicsItem)):
                continue
            if not it.isVisible():
                continue
            target = it.display_cache_target_ppm(view_ppm)
            if target <= 0.0:
                continue
            cached = it.display_cache_ppm()
            # 缓存分辨率必须和当前视图一致（±2%），**缩小方向也要重建**：
            # 位图里的线宽是按建图时的分辨率画的，缩小贴图会让线宽跟着
            # 变细（1.6px → 1.6×新缩放/旧缩放），颜色也变浅；保留大图
            # 只省一次重建，却让不同对象长期粗细不一。
            if cached > 0.0 and abs(cached - target) <= target * 0.02:
                continue
            if it.sceneBoundingRect().intersects(rect):
                queue.append(it)
        self._cache_queue = queue
        if not queue:
            return
        self._refresh_one_cache(gen)

    @staticmethod
    def _restore_item_cache(it, old_pix, old_ppm, old_rect=None,
                            old_fast=None, old_fast_rect=None) -> None:
        """恢复 item 的旧缓存（暂存期间画面仍用旧图）。"""
        it._disp_pix = old_pix
        it._disp_ppm = old_ppm
        it._disp_rect = old_rect if old_rect is not None else QRectF()
        if hasattr(it, "_fast_pix"):
            it._fast_pix = old_fast
            it._fast_rect = old_fast_rect

    def _stage_sync_cache(self, it, view_ppm: float):
        """同步渲染一张新位图但不替换旧缓存。

        返回 ``(pixmap, ppm, rect, old_pix)``；旧位图对象身份用于提交时
        确认对象期间没有被改内容/变换（否则丢弃这张过期的新图）。
        """
        old_pix, old_ppm = it._disp_pix, it._disp_ppm
        old_rect = it._disp_rect
        old_fast = getattr(it, "_fast_pix", None)
        old_fast_rect = getattr(it, "_fast_rect", None)
        # 清空后再建，才能分辨“对象为空/建图失败”与“建出了新图”
        it._disp_pix = None
        it._disp_ppm = 0.0
        it._disp_rect = QRectF()
        try:
            it.rebuild_display_cache_now(view_ppm)
            new_pix, new_ppm, new_rect = (
                it._disp_pix, it._disp_ppm, it._disp_rect)
        finally:
            self._restore_item_cache(
                it, old_pix, old_ppm, old_rect, old_fast, old_fast_rect)
        return new_pix, new_ppm, new_rect, old_pix

    def _refresh_one_cache(self, gen: int) -> None:
        """在 8ms 时间片内尽量多建几个对象，然后让出事件循环。

        一页上百个小对象时，若每轮只建一个，要等十几轮才提交；这里按
        时间片批处理，既不让 GUI 长时间卡住，也能在 ~0.1s 级别完成整轮。
        """
        if gen != self._cache_gen:
            return
        start = time.monotonic()
        while self._cache_queue:
            it = self._cache_queue.pop(0)
            if it.scene() is not self._scene or not it.isVisible():
                continue
            view_ppm = self.current_zoom() * max(1.0, self.devicePixelRatioF())
            # 超密对象：交给后台线程渲染，主线程不冻结（旧位图先顶着）
            thr = it.display_cache_async_threshold()
            if thr > 0 and it.display_element_count() >= thr:
                if it not in self._pending_cache:
                    self._pending_cache[it] = (
                        it.request_display_cache_async(view_ppm), gen,
                        it._disp_pix)
                    self._async_timer.start()
                continue
            new_pix, new_ppm, new_rect, old_pix = \
                self._stage_sync_cache(it, view_ppm)
            if new_pix is not None:
                self._cache_batch[it] = (new_pix, new_ppm, new_rect, old_pix)
            if time.monotonic() - start >= CACHE_REFRESH_SLICE_MS / 1000.0:
                break
        if self._cache_queue:
            QTimer.singleShot(
                CACHE_REFRESH_STEP_MS,
                lambda: self._refresh_one_cache(gen))
        elif not self._pending_cache:
            self._commit_cache_batch(gen)

    def _commit_cache_batch(self, gen: int) -> None:
        """整轮缓存都就绪后一次性替换；代已变化则丢弃整批。"""
        if gen != self._cache_gen or not self._cache_batch:
            return
        view_ppm = self.current_zoom() * max(1.0, self.devicePixelRatioF())
        batch = self._cache_batch
        # 提交前再确认一遍：批处理期间若视图分辨率又变了（但没有走
        # _schedule_cache_refresh），整批作废重来，绝不提交新旧混排。
        for it in batch:
            try:
                alive = it.scene() is self._scene
            except RuntimeError:
                alive = False
            if not alive:
                continue
            target = it.display_cache_target_ppm(view_ppm)
            if target > 0.0 and abs(batch[it][1] - target) > target * 0.02:
                self._cache_batch = {}
                self._schedule_cache_refresh()
                return
        self._cache_batch = {}
        for it, (value, ppm, rect, old_pix) in batch.items():
            try:
                if it.scene() is not self._scene:
                    continue
                # 批处理期间对象改了内容/变换：旧缓存已被替换或作废，
                # 这张按旧内容渲染的新图不能再用
                if it._disp_pix is not old_pix:
                    continue
            except RuntimeError:
                continue
            if isinstance(value, QImage):
                value = QPixmap.fromImage(value)
            if value is None or value.isNull():
                continue
            it._disp_pix = value
            it._disp_ppm = ppm
            it._disp_rect = rect if rect is not None else QRectF()
            if hasattr(it, "_fast_pix") and not getattr(it, "_drag_kind", None):
                it._fast_pix = None
        # 全部换完只重绘一次：避免逐个对象刷新时看到粗细不一的中间态
        self.viewport().update()

    def _poll_async_caches(self) -> None:
        """取回后台渲染的位图；期间又缩放过/对象已删除的结果直接丢弃。"""
        if not self._pending_cache:
            self._async_timer.stop()
            if not self._cache_queue:
                self._commit_cache_batch(self._cache_gen)
            return
        done = []
        for it, (token, gen, old_pix) in list(self._pending_cache.items()):
            if gen != self._cache_gen:
                done.append(it)
                continue
            try:
                alive = it.scene() is self._scene
            except RuntimeError:
                alive = False
            if not alive:
                done.append(it)
                continue
            result = take_display_cache(token)
            if result is None:
                continue        # 还在渲染
            done.append(it)
            image, ppm, rect = result
            if image is None or image.isNull():
                continue
            # 渲染期间对象缓存被作废/重建：结果已过期
            if it._disp_pix is not old_pix:
                continue
            # 本轮代未变：结果就是当前视图要的分辨率，先暂存不替换
            self._cache_batch[it] = (image, ppm, rect, old_pix)
        for it in done:
            self._pending_cache.pop(it, None)
        if not self._pending_cache:
            self._async_timer.stop()
            if not self._cache_queue:
                self._commit_cache_batch(self._cache_gen)

    def zoom_in(self) -> None:
        self._zoom_at(self.viewport().rect().center(), 1.25)

    def zoom_out(self) -> None:
        self._zoom_at(self.viewport().rect().center(), 1.0 / 1.25)

    def fit_page(self) -> None:
        self._update_scene_rect()
        page = self.controller.doc.page
        rect = self.sceneRect()
        vw = max(1, self.viewport().width())
        vh = max(1, self.viewport().height())
        z = min(vw / rect.width(), vh / rect.height())
        z = max(MIN_ZOOM, min(MAX_ZOOM, z))
        self.setTransform(QTransform().scale(z, -z))
        self.centerOn(page.width / 2.0, page.height / 2.0)
        self.zoomChanged.emit(self.current_zoom())
        self._update_rulers()
        self._schedule_cache_refresh()

    def zoom_100(self) -> None:
        # 1mm = 3.78px（约 96dpi），便于直观预览实际尺寸
        z = 3.7795
        self.setTransform(QTransform().scale(z, -z))
        page = self.controller.doc.page
        self.centerOn(page.width / 2.0, page.height / 2.0)
        self.zoomChanged.emit(self.current_zoom())
        self._update_rulers()
        self._schedule_cache_refresh()

    def selection_bbox(self) -> Optional[QRectF]:
        """当前选中项（书写对象 + 参考图）在页面坐标下的包围矩形。"""
        rect: Optional[QRectF] = None
        items = [it for it in self._scene.selectedItems()
                 if isinstance(it, (ObjectGraphicsItem, ReferenceGraphicsItem))]
        for it in items:
            r = it.sceneBoundingRect()
            rect = r if rect is None else rect.united(r)
        return rect

    def zoom_to_selection(self, margin: float = 10.0) -> bool:
        """缩放到选中内容；无选择返回 False。"""
        rect = self.selection_bbox()
        if rect is None or rect.isEmpty():
            return False
        rect = rect.adjusted(-margin, -margin, margin, margin)
        vw = max(1, self.viewport().width())
        vh = max(1, self.viewport().height())
        z = min(vw / rect.width(), vh / rect.height())
        z = max(MIN_ZOOM, min(MAX_ZOOM, z))
        self.setTransform(QTransform().scale(z, -z))
        self.centerOn(rect.center())
        self.zoomChanged.emit(self.current_zoom())
        self._update_rulers()
        self._schedule_cache_refresh()
        return True

    # ------------------------------------------------------------- 起点拾取
    def set_pick_mode(self, enabled: bool,
                      callback: Optional[Callable[[float, float], None]] = None,
                      hint: str = "") -> None:
        """开启后，下一次左键点击会回调页面坐标(mm) 并自动退出。

        ``hint`` 用于区分拾取目标（起点 / 笔位标记），仅作提示。
        """
        self._pick_mode = enabled
        self._pick_callback = callback
        self._pick_hint = hint
        self.setCursor(Qt.CrossCursor if enabled else Qt.ArrowCursor)
        self.setDragMode(QGraphicsView.NoDrag if enabled
                         else QGraphicsView.RubberBandDrag)

    # ----------------------------------------------------------------- 平移
    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        if dx or dy:
            self._begin_fast_rendering()
            # 平移会露出之前离屏、还停在旧分辨率的对象：停手后补刷一次，
            # 避免它们一直以低分辨率（或放大糊）显示。
            self._schedule_cache_refresh()
            # CacheBackground 的缓存在滚动条滚动时不会重建：平移后网格/
            # 纸张会"冻"在旧位置、与场景错位（物件正常移动，笔画编辑的
            # 局部重绘预览也会被错位背景糊住——表现为"笔画拖不动"）。
            # 滚动本来就是全视口变化，立即作废缓存让下一帧全量重绘背景
            # （开销与无缓存模式相同）；对象/参考图拖动不触发滚动，仍享
            # 受缓存加速。
            self.resetCachedContent()
        self._update_rulers()
        # viewport 上的浮动控件（笔画编辑操作条）会被滚动的 blit 一起
        # 挪走——复位到注册的锚定位置
        for w, pos in self._overlays:
            if not w.isHidden():
                w.move(pos)

    def register_overlay(self, w, pos) -> None:
        """把视口上的浮动控件注册到锚定位置（滚动后自动复位）。"""
        self._overlays.append((w, pos))
        w.move(pos)

    def mousePressEvent(self, event) -> None:
        self.interactionStarted.emit()
        scene_pos = self.mapToScene(event.position().toPoint())
        if self._pick_mode and event.button() == Qt.LeftButton:
            p = scene_pos
            cb = self._pick_callback
            self.set_pick_mode(False, None)
            if cb is not None:
                cb(float(p.x()), float(p.y()))
            event.accept()
            return
        # 笔位标记优先：直接拖动标记（不改动选择）
        if (event.button() == Qt.LeftButton and self._marker is not None
                and self._hit_marker(event.position().toPoint())):
            self._marker_dragging = True
            self.setCursor(Qt.SizeAllCursor)
            event.accept()
            return
        # 笔画编辑工具：模式内完全接管左键（不移动对象、不框选）
        se = self.stroke_editor
        if (se is not None and se.active and event.button() == Qt.LeftButton
                and not (event.modifiers() & Qt.AltModifier)):
            if se.on_press(scene_pos, event.modifiers()):
                event.accept()
                return
        if event.button() == Qt.MiddleButton or (
                event.button() == Qt.LeftButton
                and event.modifiers() & Qt.AltModifier):
            self._panning = True
            self._pan_start = event.position().toPoint()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        # 任何按键按下的移动都属于拖动交互（对象/标记/平移/框选）——
        # 让后台任务持续让路。scene 会把事件发给 item，这里只是旁听。
        if event.buttons() != Qt.NoButton:
            self.interactionStarted.emit()
        scene_pos = self.mapToScene(event.position().toPoint())
        self._mouse_scene_pos = (float(scene_pos.x()), float(scene_pos.y()))
        self._update_rulers()
        self.mouseMoved.emit(scene_pos)
        se = self.stroke_editor
        if se is not None and se.active:
            if se.is_dragging():
                se.on_move(scene_pos)
                event.accept()
                return
            if not self._marker_dragging and not self._panning:
                se.update_hover(scene_pos)   # 悬停笔画高亮
        if self._marker_dragging:
            self._marker = (float(scene_pos.x()), float(scene_pos.y()))
            self.penMarkerMoved.emit(self._marker[0], self._marker[1])
            self.viewport().update()      # 只为移动笔位标记重绘
            event.accept()
            return
        if self._panning:
            pos = event.position().toPoint()
            delta = pos - self._pan_start
            self._pan_start = pos
            h = self.horizontalScrollBar()
            v = self.verticalScrollBar()
            # 视图 Y 已翻转：垂直方向符号取反
            h.setValue(h.value() - delta.x())
            v.setValue(v.value() - delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        # 笔画编辑会话期间，双击不许穿透到场景（否则会误开对象的属性
        # 对话框）；按普通按下处理
        scene_pos = self.mapToScene(event.position().toPoint())
        se = self.stroke_editor
        if (se is not None and se.active
                and event.button() == Qt.LeftButton
                and not (event.modifiers() & Qt.AltModifier)):
            se.on_press(scene_pos, event.modifiers())
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        se = self.stroke_editor
        if (se is not None and se.active and se.is_dragging()
                and event.button() == Qt.LeftButton):
            se.on_release()
            event.accept()
            return
        if self._marker_dragging and event.button() == Qt.LeftButton:
            self._marker_dragging = False
            self.setCursor(Qt.CrossCursor if self._pick_mode else Qt.ArrowCursor)
            if self._marker is not None:
                self.penMarkerMoved.emit(self._marker[0], self._marker[1])
            event.accept()
            return
        if self._panning and event.button() in (Qt.MiddleButton, Qt.LeftButton):
            self._panning = False
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)
