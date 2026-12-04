"""第二阶段 Rust 原生加速测试：.gfont 解密/盒形字、GCodePreview、扰动、合并、G-code 生成。"""

from __future__ import annotations

import math
import os
import random
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from writerstudio import _native as native_mod  # noqa: E402
from writerstudio.core.strokes import Stroke  # noqa: E402
from writerstudio.fonts.gfont import (  # noqa: E402
    _decrypt_header,
    gfont_metadata,
    parse_gfont,
)
from writerstudio.fonts.layout import DIR_V_RL, TextStyle, layout_text  # noqa: E402
from writerstudio.fonts.manager import FontManager  # noqa: E402
from writerstudio.machine.config import (  # noqa: E402
    PEN_LASER,
    PEN_M3M5,
    PEN_Z,
    GCodeConfig,
)
from writerstudio.machine.gcode_gen import generate_gcode  # noqa: E402
from writerstudio.machine.path_optimizer import _merge_touching  # noqa: E402
from writerstudio.perturb.engine import perturb_layout  # noqa: E402
from writerstudio.perturb.params import PRESETS, PerturbParams  # noqa: E402
from writerstudio.ui.gcode_preview import GCodePreview  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def test_gfont_decrypt_header_matches_python():
    rng = random.Random(42)
    samples = [b"", b"1234", os.urandom(8), bytes(rng.randrange(256) for _ in range(64)), bytes(rng.randrange(256) for _ in range(69))]
    for raw in samples:
        native_mod.set_enabled(True)
        out_rust = _decrypt_header(raw)
        native_mod.set_enabled(False)
        try:
            out_py = _decrypt_header(raw)
        finally:
            native_mod.set_enabled(True)
        assert out_rust == out_py

    # 真实内置 .gfont 文件头验证
    fm = FontManager()
    entry = fm._entries.get("手写真迹") or next((e for e in fm._entries.values() if e.kind == "gfont"), None)
    if entry is not None:
        native_mod.set_enabled(True)
        m_rust = gfont_metadata(entry.path)
        native_mod.set_enabled(False)
        try:
            m_py = gfont_metadata(entry.path)
        finally:
            native_mod.set_enabled(True)
        assert m_rust == m_py


def test_gfont_classify_frames_matches_python():
    fm = FontManager()
    entry = fm._entries.get("手写真迹") or next((e for e in fm._entries.values() if e.kind == "gfont"), None)
    if entry is None:
        pytest.skip("无可用 .gfont 字库")
    native_mod.set_enabled(True)
    f_rust = parse_gfont(entry.path)
    native_mod.set_enabled(False)
    try:
        f_py = parse_gfont(entry.path)
    finally:
        native_mod.set_enabled(True)

    gr, gp = f_rust.glyphs, f_py.glyphs
    assert len(gr) == len(gp)
    assert list(gr._s) == pytest.approx(list(gp._s))
    assert list(gr._xs) == pytest.approx(list(gp._xs))
    assert list(gr._ys) == pytest.approx(list(gp._ys))
    assert list(gr._dx) == pytest.approx(list(gp._dx))
    assert list(gr._adv) == pytest.approx(list(gp._adv))


def test_gcode_preview_native_matches_qt(qapp):
    strokes = [
        Stroke([(10.0, 10.0), (120.0, 40.0), (80.0, 100.0)]),
        Stroke([(30.0, 20.0), (60.0, 80.0)]),
    ]
    travels = [((10.0, 10.0), (30.0, 20.0))]

    gp = GCodePreview()
    gp.resize(520, 420)
    native_mod.set_enabled(True)
    gp.set_paths(strokes, travels)
    img_rust = gp.grab().toImage()

    native_mod.set_enabled(False)
    try:
        gp.set_paths(strokes, travels)
        img_qt = gp.grab().toImage()
    finally:
        native_mod.set_enabled(True)

    w, h = img_rust.width(), img_rust.height()
    diff = 0
    n = 0
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            a = img_rust.pixelColor(x, y)
            b = img_qt.pixelColor(x, y)
            diff += abs(a.red() - b.red()) + abs(a.green() - b.green()) + abs(a.blue() - b.blue())
            n += 1
    assert diff / n < 4.0


@pytest.mark.parametrize("preset_name", ["轻微", "自然", "强烈"])
def test_perturb_layout_native_matches_python(preset_name):
    fm = FontManager()
    font = fm.get("手写真迹") or fm.get(fm.names()[0])
    sample = "写字机手写扰动对比测试，包含中英文 ABC123 与标点！\n第二行换行测试。"
    for direction in ("h", DIR_V_RL):
        lay = layout_text(sample, [font], TextStyle(size=7.0, frame_width=90.0, direction=direction))
        params = PRESETS[preset_name]()
        params.simplify_mm = 0.05

        native_mod.set_enabled(True)
        r_rust = perturb_layout(lay, params, seed=99)

        native_mod.set_enabled(False)
        try:
            r_py = perturb_layout(lay, params, seed=99)
        finally:
            native_mod.set_enabled(True)

        assert len(r_rust.strokes) == len(r_py.strokes)
        assert len(r_rust.chars) == len(r_py.chars)
        for sa, sb in zip(r_rust.strokes, r_py.strokes):
            assert sa.closed == sb.closed
            assert sa.role == sb.role
            assert sa.group == sb.group
            assert len(sa.points) == len(sb.points)
            for (xa, ya), (xb, yb) in zip(sa.points, sb.points):
                assert xa == pytest.approx(xb, abs=1e-7)
                assert ya == pytest.approx(yb, abs=1e-7)


def test_perturb_layout_flare_and_smoothing_matches_python():
    fm = FontManager()
    font = fm.get(fm.names()[0])
    lay = layout_text("Hello World 123", [font], TextStyle(size=8.0))
    params = PerturbParams(
        enabled=True,
        seed=7,
        size_sigma=0.05,
        stroke_theta_sigma=3.0,
        stroke_stretch_sigma=0.05,
        stroke_trim_mm=0.2,
        smoothing=0.25,
        flare_mm=0.4,
    )
    native_mod.set_enabled(True)
    r_rust = perturb_layout(lay, params)
    native_mod.set_enabled(False)
    try:
        r_py = perturb_layout(lay, params)
    finally:
        native_mod.set_enabled(True)

    assert len(r_rust.strokes) == len(r_py.strokes)
    for sa, sb in zip(r_rust.strokes, r_py.strokes):
        assert len(sa.points) == len(sb.points)
        for (xa, ya), (xb, yb) in zip(sa.points, sb.points):
            assert xa == pytest.approx(xb, abs=1e-7)
            assert ya == pytest.approx(yb, abs=1e-7)


def test_merge_touching_native_matches_python():
    rng = random.Random(1234)
    strokes = []
    for i in range(120):
        x0 = round(rng.uniform(0.0, 50.0), 2)
        y0 = round(rng.uniform(0.0, 50.0), 2)
        x1 = round(x0 + rng.uniform(-5.0, 5.0), 2)
        y1 = round(y0 + rng.uniform(-5.0, 5.0), 2)
        strokes.append(Stroke([(x0, y0), (x1, y1)], closed=(i % 15 == 0)))
        if i % 3 == 0:
            # 刻意构造首尾相接或反向相接笔画
            strokes.append(Stroke([(x1 + 0.05, y1), (x1 + 4.0, y1 + 2.0)]))
            strokes.append(Stroke([(x1 + 8.0, y1), (x1 + 4.02, y1 + 2.01)]))

    native_mod.set_enabled(True)
    res_rust = _merge_touching(strokes, 0.2)
    native_mod.set_enabled(False)
    try:
        res_py = _merge_touching(strokes, 0.2)
    finally:
        native_mod.set_enabled(True)

    assert len(res_rust) == len(res_py)
    for a, b in zip(res_rust, res_py):
        assert a.points == b.points
        assert a.closed == b.closed


@pytest.mark.parametrize(
    "cfg_kwargs",
    [
        {"pen_mode": PEN_Z, "page_size": (297.0, 210.0), "entry_taper_mm": 1.2, "stroke_taper_mm": 1.5, "pen_on_delay": 0.05},
        {"pen_mode": PEN_M3M5, "page_size": (297.0, 210.0), "swap_xy": True, "invert_x": True},
        {"pen_mode": PEN_LASER, "page_size": (297.0, 210.0), "invert_y": True, "decimals": 2},
    ],
)
def test_generate_gcode_native_matches_python(cfg_kwargs):
    strokes = [
        Stroke([(10.0 + i * 3.0, 20.0 + (i % 5) * 4.0), (14.0 + i * 3.0, 22.0 + (i % 5) * 4.0), (16.0 + i * 3.0, 25.0)])
        for i in range(40)
    ]
    cfg = GCodeConfig(**cfg_kwargs)

    native_mod.set_enabled(True)
    r_rust = generate_gcode(strokes, cfg, optimize=True, start_point=(5.0, 5.0), start_offset=(12.0, -3.0))

    native_mod.set_enabled(False)
    try:
        r_py = generate_gcode(strokes, cfg, optimize=True, start_point=(5.0, 5.0), start_offset=(12.0, -3.0))
    finally:
        native_mod.set_enabled(True)

    assert r_rust.lines == r_py.lines
    assert r_rust.draw_length == pytest.approx(r_py.draw_length, abs=1e-7)
    assert r_rust.travel_length == pytest.approx(r_py.travel_length, abs=1e-7)
    assert r_rust.estimated_seconds == pytest.approx(r_py.estimated_seconds, abs=1e-7)
    assert r_rust.point_count == r_py.point_count
    assert r_rust.stroke_count == r_py.stroke_count


def test_gcode_preview_120k_performance(qapp):
    strokes = [
        Stroke([(10.0 + (s % 50) * 5.0 + 1.5 * math.sin(i * 0.2), 10.0 + (s // 50) * 3.0 + i * 0.05) for i in range(40)])
        for s in range(3000)
    ]
    gp = GCodePreview()
    gp.resize(520, 500)
    gp.set_paths(strokes, [])
    gp.grab()
    best = float("inf")
    for _ in range(3):
        t0 = time.perf_counter()
        gp.grab()
        best = min(best, (time.perf_counter() - t0) * 1000.0)
    assert best < 40.0, f"GCodePreview 120k点渲染过慢: {best:.2f}ms"


def test_backend_modules_importable_without_pyside6():
    """纯后端模块导入原生加速层时不强依赖 PySide6。"""
    import subprocess
    import sys

    code = (
        "import sys\n"
        "class _BlockPySide6:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'PySide6' or fullname.startswith('PySide6.'):\n"
        "            raise ModuleNotFoundError(fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockPySide6())\n"
        "import writerstudio._native as n\n"
        "assert n.is_available()\n"
        "import writerstudio.fonts.gfont\n"
        "import writerstudio.perturb.engine\n"
        "import writerstudio.machine.path_optimizer\n"
        "import writerstudio.machine.gcode_gen\n"
        "import writerstudio.export\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"无 PySide6 导入失败:\n{proc.stderr}"


def test_hidpi_dpr2_stroke_width_matches_qt(qapp):
    """HiDPI (dpr=2.0) 下线宽应保持 1.6 物理像素，不乘 dpr 导致笔画翻倍变粗。"""
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QImage, QPainter
    from writerstudio.core.document import Document, PageSpec, make_static_object
    from writerstudio.ui.canvas import CanvasView
    from writerstudio.ui.controller import DocumentController

    doc = Document(page=PageSpec(297.0, 210.0, 0.0))
    doc.add(make_static_object([Stroke([(40.0, 40.0), (200.0, 160.0)])], name="t"))
    v = CanvasView(DocumentController(doc))
    try:
        def _ink_at_2x(use_native: bool) -> int:
            native_mod.set_enabled(use_native)
            it = next(iter(v._items.values()))
            it._rebuild()
            it._disp_pix = None
            if not use_native:
                it._build_display_cache = lambda b, p: None
            img = QImage(800, 600, QImage.Format_ARGB32_Premultiplied)
            img.setDevicePixelRatio(2.0)
            img.fill(Qt.white)
            p = QPainter(img)
            v.scene().render(p, QRectF(0, 0, 400, 300), QRectF(0, 0, 297, 210))
            p.end()
            return sum(
                1
                for y in range(0, 600, 2)
                for x in range(0, 800, 2)
                if img.pixelColor(x, y).red() < 150
            )

        r_ink = _ink_at_2x(True)
        q_ink = _ink_at_2x(False)
    finally:
        native_mod.set_enabled(True)
        v.close()

    ratio = r_ink / max(1, q_ink)
    assert 0.85 <= ratio <= 1.15, f"HiDPI dpr=2.0 墨迹像素比例异常: {r_ink}/{q_ink} = {ratio:.2f}"


def test_qpicture_replay_does_not_lose_strokes(qapp):
    """QPicture 延迟录制/回放设备上不可因复用缓冲或空路径而丢图。"""
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QImage, QPainter, QPicture
    from writerstudio.core.document import Document, PageSpec, make_static_object
    from writerstudio.ui.canvas import CanvasView
    from writerstudio.ui.controller import DocumentController

    doc = Document(page=PageSpec(297.0, 210.0, 10.0))
    doc.add(make_static_object([Stroke([(20.0, 20.0), (160.0, 20.0)])], name="s1"))
    doc.add(make_static_object([Stroke([(20.0, 180.0), (160.0, 180.0)])], name="s2"))
    v = CanvasView(DocumentController(doc))
    try:
        v.resize(400, 300)
        v.fit_page()
        pic = QPicture()
        p = QPainter(pic)
        v.scene().render(p, QRectF(0, 0, 400, 300), QRectF(0, 0, 297, 210))
        p.end()

        img = QImage(400, 300, QImage.Format_RGB32)
        img.fill(Qt.white)
        p2 = QPainter(img)
        p2.drawPicture(0, 0, pic)
        p2.end()

        dark = sum(
            1
            for y in range(img.height())
            for x in range(img.width())
            if img.pixelColor(x, y).red() < 120
        )
        assert dark > 80
    finally:
        v.close()


def test_perturb_single_point_with_simplify_preserves_role():
    """单点笔画在 simplify_mm > 0 时应与 Python 一样保留 role 与 group。"""
    from writerstudio.fonts.model import FontFamily, Glyph

    f = FontFamily(
        name="single",
        kind="hershey",
        units_per_em=10.0,
        glyphs={"A": Glyph("A", [[(0, 0)], [(0, 0), (10, 0), (10, 10)]], advance=12)},
    )
    lay = layout_text("A", [f], TextStyle(size=10.0))
    p = PerturbParams(enabled=True, seed=1, size_sigma=0.1, simplify_mm=0.2)

    native_mod.set_enabled(True)
    rr = perturb_layout(lay, p)
    native_mod.set_enabled(False)
    try:
        rp = perturb_layout(lay, p)
    finally:
        native_mod.set_enabled(True)

    assert len(rr.strokes) == len(rp.strokes)
    for sa, sb in zip(rr.strokes, rp.strokes):
        assert len(sa.points) == len(sb.points)
        assert sa.role == sb.role
        assert sa.group == sb.group
        assert sa.closed == sb.closed


def test_parse_stroke_json_native_matches_python(tmp_path):
    """Rust 解析单线笔画字库 JSON 与纯 Python 路径完全一致。"""
    import json
    from writerstudio.fonts.stroke_json import parse_stroke_json

    data = {
        "U+4E00": [[[0.1, 0.5], [0.9, 0.5]]],
        "U+4E8C": [[], [[0.2, 0.25], [0.8, 0.25]], [[0.1, 7.5e-1], [0.9, 0.75]]],
        "A": [[[0.0, 0.0], [0.5, 1.0], [1.0, 0.0]]],
        "ignored_key": [[[0.0, 0.0]]],
    }
    p = tmp_path / "STRK-test.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    native_mod.set_enabled(True)
    f_rust = parse_stroke_json(p)
    native_mod.set_enabled(False)
    try:
        f_py = parse_stroke_json(p)
    finally:
        native_mod.set_enabled(True)

    assert f_rust.ascent == pytest.approx(f_py.ascent, abs=1e-12)
    assert f_rust.descent == pytest.approx(f_py.descent, abs=1e-12)
    assert list(f_rust.glyphs.keys()) == list(f_py.glyphs.keys())
    for ch in f_py.glyphs:
        assert f_rust.glyphs[ch].strokes == f_py.glyphs[ch].strokes
