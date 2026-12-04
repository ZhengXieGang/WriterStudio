"""Rust 原生笔画渲染、命中测试、PNG 导出与笔序优化测试。"""

from __future__ import annotations

import math
import os
import random
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import QPointF  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from writerstudio import _native as native_mod  # noqa: E402
from writerstudio.core.document import (  # noqa: E402
    Document,
    PageSpec,
    make_static_object,
)
from writerstudio.core.geometry import AffineTransform  # noqa: E402
from writerstudio.core.reference import ReferenceItem  # noqa: E402
from writerstudio.core.sample import make_rect  # noqa: E402
from writerstudio.core.strokes import Stroke  # noqa: E402
from writerstudio.export import render_page_image  # noqa: E402
from writerstudio.machine.path_optimizer import optimize_order  # noqa: E402
from writerstudio.ui.canvas import CanvasView  # noqa: E402
from writerstudio.ui.controller import DocumentController  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def _make_dense_strokes(n_strokes: int, n_points: int) -> list[Stroke]:
    out = []
    cols = max(1, int(math.sqrt(n_strokes)))
    for s in range(n_strokes):
        cx = 12.0 + (s % cols) * (270.0 / cols)
        cy = 12.0 + (s // cols) * (185.0 / cols)
        out.append(
            Stroke(
                [
                    (cx + 1.8 * math.sin(i * 0.35 + s), cy + i * (3.0 / n_points))
                    for i in range(n_points)
                ]
            )
        )
    return out


def _view(doc: Document, w: int = 800, h: int = 600) -> CanvasView:
    v = CanvasView(DocumentController(doc))
    v.resize(w, h)
    v.show()
    QApplication.processEvents()
    v.fit_page()
    QApplication.processEvents()
    return v


def test_native_library_loaded_and_abi():
    assert native_mod.is_available() is True
    assert native_mod.abi_version() == 3


def test_canvas_renders_strokes_without_thumbnail_cache(qapp):
    """原生模式下笔画对象不再生成 _disp_pix 或 _fast_pix 缩略图缓存。"""
    doc = Document(page=PageSpec(297.0, 210.0, 10.0))
    doc.add(make_static_object([make_rect(20.0, 20.0, 80.0, 50.0)], name="rect"))
    v = _view(doc)
    try:
        it = next(iter(v._items.values()))
        v.viewport().repaint()
        assert it._disp_pix is None
        assert it._fast_pix is None
        assert it.display_cache_target_ppm(10.0) == 0.0
        assert it.display_cache_async_threshold() == 0

        # 滚轮缩放与手柄拖动均不生成位图缓存
        v._zoom_at(v.viewport().rect().center(), 2.5)
        v.viewport().repaint()
        assert it._disp_pix is None
        assert not v._cache_timer.isActive()

        it._drag_kind = "handle"
        it._drag_paint_hint_changed()
        it._ensure_fast_preview()
        assert it._fast_pix is None
    finally:
        v.close()


def test_reference_image_still_uses_cache_when_native_enabled(qapp, tmp_path):
    """参考图（图片/SVG）在原生开启时继续保留显示缓存。"""
    img = QImage(160, 120, QImage.Format_RGB32)
    img.fill(QColor(210, 220, 230))
    path = tmp_path / "ref.png"
    assert img.save(str(path))

    doc = Document(page=PageSpec(297.0, 210.0, 10.0))
    doc.add(make_static_object([make_rect(10.0, 10.0, 30.0, 20.0)], name="rect"))
    doc.references.append(
        ReferenceItem(kind="image", path=str(path), width_mm=100.0, height_mm=75.0)
    )
    v = _view(doc)
    try:
        v._refresh_item_caches()
        v.viewport().repaint()
        ref = next(iter(v._ref_items.values()))
        stroke_it = next(iter(v._items.values()))
        assert ref._disp_pix is not None
        assert stroke_it._disp_pix is None
        assert v._has_cached_items() is True
    finally:
        v.close()


@pytest.mark.parametrize(
    "transform",
    [
        AffineTransform.identity(),
        AffineTransform.rotate_about(25.0, (120.0, 100.0)),
        AffineTransform.scale_about(2.0, 0.4, (60.0, 80.0)),
    ],
)
def test_native_matches_qt_rendering_pixels(qapp, transform):
    """逐像素对比 Rust 原生渲染与 Qt QPainter.drawPath（含旋转、非等比缩放、闭合图形）。"""
    strokes = [
        make_rect(40.0, 40.0, 90.0, 60.0),
        Stroke([(50.0, 50.0), (120.0, 95.0), (140.0, 60.0)], closed=False),
        Stroke([(80.0, 120.0), (110.0, 145.0), (130.0, 120.0)], closed=True),
    ]
    doc = Document(page=PageSpec(297.0, 210.0, 10.0))
    obj = make_static_object(strokes, name="shape")
    obj.transform = transform
    doc.add(obj)

    v = _view(doc, w=640, h=480)
    try:
        v.viewport().repaint()
        native_img = v.grab().toImage()

        # 切换到 Qt 直接矢量绘制对比（不走缓存，直接 drawPath）
        native_mod.set_enabled(False)
        it = next(iter(v._items.values()))
        it._rebuild()
        orig_cache = it._build_display_cache
        it._disp_pix = None
        it._build_display_cache = lambda bbox, ppm: None
        v.viewport().repaint()
        qt_img = v.grab().toImage()
        it._build_display_cache = orig_cache
    finally:
        native_mod.set_enabled(True)
        v.close()

    w, h = native_img.width(), native_img.height()
    assert (w, h) == (qt_img.width(), qt_img.height())
    diff_sum = 0
    samples = 0
    native_ink = 0
    qt_ink = 0
    overlap_ink = 0
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            a = native_img.pixelColor(x, y)
            b = qt_img.pixelColor(x, y)
            diff_sum += abs(a.red() - b.red()) + abs(a.green() - b.green()) + abs(a.blue() - b.blue())
            samples += 1
            a_dark = a.lightness() < 180
            b_dark = b.lightness() < 180
            if a_dark:
                native_ink += 1
            if b_dark:
                qt_ink += 1
            if a_dark and b_dark:
                overlap_ink += 1
    assert diff_sum / samples < 4.0
    assert native_ink > 20 and qt_ink > 20
    # 中心墨迹高度重合
    assert overlap_ink >= min(native_ink, qt_ink) * 0.75


def test_native_high_zoom_is_sharp_not_clipped(qapp):
    """40 倍高倍放大时原生实时光栅化清晰无缩略图模糊。"""
    doc = Document(page=PageSpec(297.0, 210.0, 10.0))
    doc.add(make_static_object([Stroke([(100.0, 100.0), (180.0, 140.0)])], name="line"))
    v = _view(doc, w=600, h=400)
    try:
        # 先放大，再 centerOn（fit_page 缩小时滚动条范围受限，放大后才能居中到任意点）
        v._zoom_at(v.viewport().rect().center(), 25.0)
        v.centerOn(140.0, 120.0)
        v.viewport().repaint()
        img = v.grab().toImage()
        dark_px = 0
        for y in range(0, img.height(), 2):
            for x in range(0, img.width(), 2):
                if img.pixelColor(x, y).lightness() < 150:
                    dark_px += 1
        assert dark_px > 50
    finally:
        v.close()


def test_native_hit_test_matches_geometry(qapp):
    doc = Document(page=PageSpec(297.0, 210.0, 10.0))
    obj = make_static_object(
        [
            Stroke([(10.0, 10.0), (50.0, 10.0)]),
            Stroke([(70.0, 10.0), (80.0, 10.0), (75.0, 20.0)], closed=True),
        ],
        name="hit",
    )
    doc.add(obj)
    v = _view(doc)
    try:
        it = next(iter(v._items.values()))
        # 线段中段容差内命中（HIT_GRAB_MM = 1.6 -> 半径 0.8）
        assert it._hit_content(QPointF(30.0, 10.5)) is True
        assert it._hit_content(QPointF(30.0, 11.2)) is False
        # 闭合边 (75,20)->(70,10) 附近命中
        assert it._hit_content(QPointF(72.5, 15.0)) is True
        assert it._hit_content(QPointF(65.0, 15.0)) is False
    finally:
        v.close()


def test_native_optimize_order_exact_equivalence():
    rng = random.Random(20261204)
    for allow_rev in (True, False):
        strokes = []
        for i in range(150):
            x0 = round(rng.uniform(0.0, 250.0), 1)
            y0 = round(rng.uniform(0.0, 180.0), 1)
            x1 = round(x0 + rng.uniform(-12.0, 12.0), 1)
            y1 = round(y0 + rng.uniform(-12.0, 12.0), 1)
            strokes.append(Stroke([(x0, y0), (x1, y1)]))
        # 故意注入几条相同起点的等距笔画测决胜顺序
        strokes.append(Stroke([(10.0, 10.0), (20.0, 10.0)]))
        strokes.append(Stroke([(10.0, 10.0), (15.0, 15.0)]))

        native_mod.set_enabled(True)
        res_native = optimize_order(strokes, start=(0.0, 0.0), allow_reverse=allow_rev)

        native_mod.set_enabled(False)
        try:
            res_py = optimize_order(strokes, start=(0.0, 0.0), allow_reverse=allow_rev)
        finally:
            native_mod.set_enabled(True)

        assert len(res_native) == len(res_py)
        for a, b in zip(res_native, res_py):
            assert a.points == b.points
            assert a.closed == b.closed


def test_native_export_png_white_and_transparent(qapp):
    doc = Document(page=PageSpec(100.0, 80.0, 5.0))
    doc.add(make_static_object([Stroke([(10.0, 20.0), (80.0, 20.0)])], name="line"))

    opaque = render_page_image(doc, dpi=150.0, transparent=False)
    trans = render_page_image(doc, dpi=150.0, transparent=True)
    scale = 150.0 / 25.4
    ix = round(45.0 * scale)
    iy = round((80.0 - 20.0) * scale)
    bx = round(50.0 * scale)
    by = round(10.0 * scale)

    assert opaque.pixelColor(ix, iy).lightness() < 80
    assert opaque.pixelColor(bx, by) == QColor(255, 255, 255)
    assert trans.pixelColor(ix, iy).alpha() > 200
    assert trans.pixelColor(bx, by).alpha() == 0


def test_native_render_performance_50k_points(qapp):
    """5 万点密集文档整页实时渲染远快于原 Qt 光栅化（< 60ms，放大裁剪 < 20ms）。"""
    doc = Document(page=PageSpec(297.0, 210.0, 10.0))
    doc.add(make_static_object(_make_dense_strokes(2500, 20), name="dense50k"))
    v = _view(doc, w=1600, h=1000)
    try:
        # 预热一次后连续测 3 帧取最佳耗时，避免机器抖动影响
        v.viewport().repaint()
        best_full = float("inf")
        for _ in range(3):
            t0 = time.perf_counter()
            v.viewport().repaint()
            best_full = min(best_full, (time.perf_counter() - t0) * 1000.0)
        assert best_full < 60.0, f"50k 点整页渲染过慢: {best_full:.2f}ms"

        v.centerOn(150.0, 105.0)
        v._zoom_at(v.viewport().rect().center(), 15.0)
        v.viewport().repaint()
        best_zoom = float("inf")
        for _ in range(3):
            t0 = time.perf_counter()
            v.viewport().repaint()
            best_zoom = min(best_zoom, (time.perf_counter() - t0) * 1000.0)
        assert best_zoom < 20.0, f"50k 点高倍放大裁剪渲染过慢: {best_zoom:.2f}ms"
    finally:
        v.close()
