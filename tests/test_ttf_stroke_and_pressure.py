# -*- coding: utf-8 -*-
"""TTF 零幻觉单线 + 逐点笔宽 + 步进 Z 轴动态笔压全链路测试。"""

from __future__ import annotations

import math
import pathlib
import re
import time

import pytest

from writerstudio.core.geometry import AffineTransform, rdp_simplify_with_widths
from writerstudio.core.strokes import ROLE_GLYPH, Stroke
from writerstudio.fonts import ttf_stroke
from writerstudio.fonts.truetype import parse_truetype
from writerstudio.machine.config import GCodeConfig, PEN_LASER, PEN_M3M5, PEN_SERVO_ANGLE, PEN_Z
from writerstudio.machine.gcode_gen import generate_gcode
from writerstudio.machine.gcode_parser import parse_gcode
from writerstudio.machine.path_optimizer import order_for_writing
from writerstudio.perturb.apply import _strokes_from_data, _strokes_to_data
from writerstudio.perturb.engine import perturb_layout, perturb_strokes
from writerstudio.perturb.params import PerturbParams
from writerstudio.project import stroke_from_data, stroke_to_data

_DEJAVU = pathlib.Path(__import__("matplotlib").get_data_path()) / "fonts" / "ttf" / "DejaVuSans.ttf"
_LIGUOFU = pathlib.Path(
    "/home/zhengxg/.gemini/antigravity/brain/6f82044a-faf4-4abb-94bc-a0701285b1f9"
    "/scratch/ttf2stroke/data/liguofu.ttf"
)


def test_stroke_widths_model_and_transforms():
    s = Stroke(
        points=[(0.0, 0.0), (5.0, 0.0), (10.0, 0.2), (15.0, 0.0)],
        closed=False,
        role=ROLE_GLYPH,
        group=1,
        widths=[0.2, 0.5, 0.8, 0.3],
    )
    # 克隆隔离
    c = s.clone()
    c.widths[0] = 9.9
    assert s.widths[0] == pytest.approx(0.2)

    # 仿射缩放同步按 sqrt(|det|) 缩放笔宽
    t = AffineTransform.scale(2.0, 2.0) @ AffineTransform.translate(10.0, 5.0)
    st = s.transformed(t)
    assert st.widths == pytest.approx([0.4, 1.0, 1.6, 0.6])

    # 反转同步翻转 points 与 widths
    sr = s.reversed()
    assert sr.points[0] == s.points[-1]
    assert sr.widths == pytest.approx([0.3, 0.8, 0.5, 0.2])

    # 脏长度自动回退为 None
    bad = Stroke(points=[(0.0, 0.0), (1.0, 0.0)], widths=[0.5])
    assert bad.widths is None

    # RDP 抽稀同步保留对应笔宽
    pts_s, ws_s = rdp_simplify_with_widths(s.points, s.widths, tol=0.25)
    assert len(pts_s) == len(ws_s)
    assert pts_s[0] == s.points[0] and ws_s[0] == pytest.approx(0.2)
    assert pts_s[-1] == s.points[-1] and ws_s[-1] == pytest.approx(0.3)


def test_project_serialization_widths_and_panache_compat():
    s_plain = Stroke([(0.0, 0.0), (1.0, 1.0)])
    d_plain = stroke_to_data(s_plain)
    assert "widths" not in d_plain
    assert stroke_from_data(d_plain).widths is None

    s_w = Stroke([(0.0, 0.0), (2.0, 0.0), (4.0, 1.0)], widths=[0.25, 0.75, 0.4])
    d_w = stroke_to_data(s_w)
    assert d_w["widths"] == pytest.approx([0.25, 0.75, 0.4])
    rt = stroke_from_data(d_w)
    assert rt.widths == pytest.approx([0.25, 0.75, 0.4])

    # 兼容外部 Panache 协作格式 widths_mm 键名
    ext = {"pts": [[0, 0], [3, 0]], "closed": False, "widths_mm": [0.3, 0.9]}
    s_ext = stroke_from_data(ext)
    assert s_ext.widths == pytest.approx([0.3, 0.9])

    # perturb/apply 序列化保留 widths
    app_rt = _strokes_from_data(_strokes_to_data([s_w]))
    assert app_rt[0].widths == pytest.approx([0.25, 0.75, 0.4])


def test_path_optimizer_and_perturb_preserve_widths():
    s1 = Stroke([(0.0, 0.0), (5.0, 0.0)], role="", group=0, widths=[0.2, 0.5])
    s2 = Stroke([(5.05, 0.0), (10.0, 0.0)], role="", group=0, widths=[0.5, 0.9])
    # 无宽度笔画不应与有宽度笔画强行合并
    s_plain = Stroke([(10.05, 0.0), (15.0, 0.0)], role="", group=0)
    ordered = order_for_writing([s1, s2, s_plain], groups=[0, 0, 0], mode="reading")
    assert len(ordered) == 2
    assert ordered[0].widths is not None
    assert len(ordered[0].widths) == len(ordered[0].points)
    assert ordered[0].widths[0] == pytest.approx(0.2)
    assert ordered[0].widths[-1] == pytest.approx(0.9)
    assert ordered[1].widths is None

    # 扰动引擎（通用笔画路径）保留 widths
    p = PerturbParams(
        enabled=True,
        seed=42,
        stroke_trim_mm=0.3,
        line_wobble=0.2,
        flare_mm=0.4,
        simplify_mm=0.05,
    )
    out = perturb_strokes([Stroke([(0.0, 0.0), (20.0, 0.0)], role="", widths=[0.3, 0.8])], p)
    assert len(out) == 1
    assert out[0].widths is not None
    assert len(out[0].widths) == len(out[0].points)

    # 排版扰动（跳过 Rust 批处理）保留 widths
    class _C:
        char = "永"
        font_name = "test"
        origin = (0.0, 0.0)
        advance = 10.0
        strokes = [Stroke([(0.0, 0.0), (6.0, 0.0), (6.0, 6.0)], role=ROLE_GLYPH, widths=[0.3, 0.9, 0.4])]

    class _L:
        x_start = 0.0
        baseline_y = 0.0
        width = 10.0
        chars = [_C()]

    class _Style:
        size = 10.0
        direction = "h"

    class _Layout:
        lines = [_L()]
        style = _Style()

    p_lay = PerturbParams(enabled=True, seed=7, size_sigma=0.08, char_rot_sigma=3.0, stroke_trim_mm=0.1)
    res = perturb_layout(_Layout(), p_lay)
    assert len(res.strokes) == 1
    assert res.strokes[0].widths is not None
    assert len(res.strokes[0].widths) == len(res.strokes[0].points)


def test_truetype_lazy_stroke_and_sqlite_cache(tmp_path, monkeypatch):
    if not _DEJAVU.exists():
        pytest.skip("缺少 DejaVuSans.ttf")
    if not ttf_stroke.is_available():
        pytest.skip("缺少 ttf_stroke 图像依赖")

    monkeypatch.setattr(ttf_stroke, "_default_cache_dir", lambda: tmp_path / "cache")

    t0 = time.perf_counter()
    fam = parse_truetype(_DEJAVU, mode="stroke")
    load_dt = time.perf_counter() - t0
    assert load_dt < 0.5, f"TTF 懒加载过慢: {load_dt:.3f}s"

    # 首次访问 A / 1 / . / 空格
    ga = fam.glyph("A")
    gd = fam.glyph(".")
    gsp = fam.glyph(" ")
    assert ga is not None and ga.strokes and ga.stroke_widths is not None
    assert len(ga.strokes) == len(ga.stroke_widths)
    for st, ws in zip(ga.strokes, ga.stroke_widths):
        assert len(st) >= 2 and len(st) == len(ws)
    assert gsp is not None and len(gsp.strokes) == 0

    # 防撑大小标点：句号高度应远小于大写字母 A
    assert gd is not None and gd.strokes
    assert gd.bbox().height < ga.bbox().height * 0.45

    # 第二次重建 FontFamily 必须命中 SQLite 缓存且极快
    t1 = time.perf_counter()
    fam2 = parse_truetype(_DEJAVU, mode="stroke")
    ga2 = fam2.glyph("A")
    hit_dt = time.perf_counter() - t1
    assert ga2 is not None and len(ga2.strokes) == len(ga.strokes)
    for s1, s2 in zip(ga.strokes, ga2.strokes):
        assert len(s1) == len(s2)
        for (x1, y1), (x2, y2) in zip(s1, s2):
            assert x2 == pytest.approx(x1, abs=0.02)
            assert y2 == pytest.approx(y1, abs=0.02)
    assert hit_dt < 0.25

    # 若存在李国夫手写体样本，额外验证中文与 to_strokes mm 级笔宽
    if _LIGUOFU.exists():
        fam_cn = parse_truetype(_LIGUOFU, mode="stroke")
        g_ce = fam_cn.glyph("测")
        assert g_ce is not None and g_ce.strokes and g_ce.stroke_widths is not None
        mm_strokes = g_ce.to_strokes(fam_cn.scale_for_size(12.0), (10.0, 20.0))
        assert all(s.widths is not None and len(s.widths) == len(s.points) for s in mm_strokes)
        assert all(s.role == ROLE_GLYPH for s in mm_strokes)


def _extract_g1_zs(lines: list[str]) -> list[float]:
    zs: list[float] = []
    for ln in lines:
        if ln.startswith("G1 "):
            m = re.search(r"Z([+-]?\d+(?:\.\d+)?)", ln)
            if m:
                zs.append(float(m.group(1)))
    return zs


def test_dynamic_pressure_gcode_positive_negative_and_guardrails():
    stroke = Stroke(
        points=[(10.0, 10.0), (20.0, 10.0), (30.0, 10.0), (40.0, 10.0)],
        widths=[0.2, 0.9, 0.9, 0.2],
        role=ROLE_GLYPH,
    )

    # 1) 默认关闭：行为与老版本一致，不超出 pen_down_z
    cfg_off = GCodeConfig(
        pen_mode=PEN_Z,
        pen_up_z=0.0,
        pen_down_z=6.0,
        page_size=(210.0, 297.0),
        pressure_enabled=False,
        pressure_depth_mm=0.8,
        entry_taper_mm=0.5,
        stroke_taper_mm=1.5,
    )
    res_off = generate_gcode([stroke], cfg_off, optimize=False)
    zs_off = _extract_g1_zs(res_off.lines)
    assert all(0.0 <= z <= 6.0 + 1e-6 for z in zs_off)

    # 2) 正向弹簧笔架：up=0, down=6, depth=0.8 -> Z ∈ [0.0, 6.8]，粗段明显更深
    cfg_pos = cfg_off.clone()
    cfg_pos.pressure_enabled = True
    res_pos = generate_gcode([stroke], cfg_pos, optimize=False)
    zs_pos = _extract_g1_zs(res_pos.lines)
    assert all(0.0 <= z <= 6.8 + 1e-6 for z in zs_pos)
    assert max(zs_pos) > 6.5, f"粗段下压未生效: {zs_pos}"
    # 可被预览解析器正常解析
    parsed = parse_gcode(res_pos.lines)
    assert parsed.stroke_count == 1
    assert parsed.inferred_pen_mode == PEN_Z

    # 3) 传统负向 CNC：up=2, down=-1, depth=0.8 -> Z ∈ [-1.8, 2.0]，粗段更负
    cfg_neg = GCodeConfig(
        pen_mode=PEN_Z,
        pen_up_z=2.0,
        pen_down_z=-1.0,
        page_size=(210.0, 297.0),
        pressure_enabled=True,
        pressure_depth_mm=0.8,
        entry_taper_mm=0.5,
        stroke_taper_mm=1.5,
    )
    res_neg = generate_gcode([stroke], cfg_neg, optimize=False)
    zs_neg = _extract_g1_zs(res_neg.lines)
    assert all(-1.8 - 1e-6 <= z <= 2.0 + 1e-6 for z in zs_neg)
    assert min(zs_neg) < -1.5, f"负向 Z 粗段下压未生效: {zs_neg}"

    # 4) 非 Z 轴模式即使开启 pressure_enabled 也绝不输出 Z 词
    for mode in (PEN_SERVO_ANGLE, PEN_LASER, PEN_M3M5):
        cfg_nz = GCodeConfig(
            pen_mode=mode,
            page_size=(210.0, 297.0),
            pressure_enabled=True,
            pressure_depth_mm=0.8,
        )
        res_nz = generate_gcode([stroke], cfg_nz, optimize=False)
        assert not _extract_g1_zs(res_nz.lines)

    # 5) 序列化往返与边界钳制
    data = cfg_pos.to_data()
    data["pressure_depth_mm"] = 99.0
    data["pressure_gamma"] = 0.01
    rt = GCodeConfig.from_data(data)
    assert rt.pressure_enabled is True
    assert rt.pressure_depth_mm == pytest.approx(3.0)
    assert rt.pressure_gamma == pytest.approx(0.3)
    assert math.isfinite(rt.pressure_depth_mm)


def test_mcp_machine_settings_pressure():
    from PySide6.QtWidgets import QApplication
    from writerstudio.ai.tools import AiTools, ToolError
    from writerstudio.ui.main_window import MainWindow

    _ = QApplication.instance() or QApplication([])
    win = MainWindow()
    ctx = AiTools(win)
    try:
        out = ctx.tool_set_machine_settings({
            "pen_mode": "z",
            "pressure_enabled": True,
            "pressure_depth_mm": 0.6,
            "pressure_gamma": 0.9,
            "persist": False,
        })
        assert out["ok"] is True
        snap = ctx.tool_get_machine_settings({})
        assert snap["pressure_enabled"] is True
        assert snap["pressure_depth_mm"] == pytest.approx(0.6)
        assert snap["pressure_gamma"] == pytest.approx(0.9)

        with pytest.raises(ToolError):
            ctx.tool_set_machine_settings({"pressure_depth_mm": 5.0, "persist": False})
    finally:
        win.close()


def test_canvas_zoom_refreshes_variable_width_cache():
    from PySide6.QtWidgets import QApplication
    from writerstudio.core.document import Document, DocumentObject, SourceSpec
    from writerstudio.ui.canvas import CanvasView
    from writerstudio.ui.controller import DocumentController
    from writerstudio.ui.items import ObjectGraphicsItem

    _ = QApplication.instance() or QApplication([])
    doc = Document()
    obj = DocumentObject(
        name="变宽测试",
        source=SourceSpec("static", {}),
        local_strokes=[
            Stroke([(0.0, 0.0), (10.0, 0.0), (20.0, 2.0)], role=ROLE_GLYPH, widths=[0.2, 0.8, 0.4])
        ],
    )
    doc.objects.append(obj)
    ctrl = DocumentController(doc)
    canvas = CanvasView(ctrl)
    canvas.resize(640, 480)
    items = [it for it in canvas.scene().items() if isinstance(it, ObjectGraphicsItem)]
    assert len(items) == 1
    it = items[0]
    assert it._has_variable_widths is True
    assert it._use_native_for_item() is False
    # 修复点 1：即使启用了 Rust native，变宽对象也必须触发显示缓存刷新
    assert canvas._has_cached_items() is True

    # 模拟低倍建图后放大视图，刷新后缓存 ppm 必须随缩放倍率提升
    it.rebuild_display_cache_now(1.0)
    ppm_low = it.display_cache_ppm()
    assert ppm_low > 0.0
    canvas.scale(4.0, 4.0)
    view_ppm = canvas.current_zoom() * max(1.0, canvas.devicePixelRatioF())
    assert it.display_cache_target_ppm(view_ppm) > ppm_low
    canvas._refresh_item_caches()
    assert it.display_cache_ppm() > ppm_low * 2.0
    canvas.close()


def test_document_world_strokes_preserves_widths_for_pressure_gcode():
    from writerstudio.core.document import Document, DocumentObject, SourceSpec
    from writerstudio.core.geometry import AffineTransform
    from writerstudio.machine.gcode_gen import collect_strokes, generate_from_document

    doc = Document()
    # 带 2 倍缩放与平移的仿射变换，验证 widths 与 group 完整透传并按比例缩放
    xform = AffineTransform(2.0, 0.0, 0.0, 2.0, 10.0, 15.0)
    glyph = Stroke(
        [(0.0, 0.0), (10.0, 0.0), (20.0, 0.0)],
        role=ROLE_GLYPH,
        group=7,
        widths=[0.2, 1.0, 0.2],
    )
    plain = Stroke([(0.0, 5.0), (20.0, 5.0)], role=ROLE_GLYPH, group=9)
    doc.objects.append(
        DocumentObject(
            name="笔压透传回归",
            source=SourceSpec("static", {}),
            local_strokes=[glyph, plain],
            transform=xform,
        )
    )

    world = doc.objects[0].world_strokes()
    assert world[0].group == 7
    assert world[0].widths == pytest.approx([0.4, 2.0, 0.4])
    assert world[1].group == 9
    assert world[1].widths is None

    collected = collect_strokes(doc.objects)
    assert collected[0].widths == pytest.approx([0.4, 2.0, 0.4])
    assert collected[1].widths is None

    cfg = GCodeConfig(
        pen_mode=PEN_Z,
        pen_up_z=0.0,
        pen_down_z=2.0,
        page_size=(210.0, 297.0),
        pressure_enabled=True,
        pressure_depth_mm=0.6,
        entry_taper_mm=0.0,
        stroke_taper_mm=0.0,
    )
    res = generate_from_document(doc, cfg, optimize=False)
    zs = _extract_g1_zs(res.lines)
    # 带笔宽笔画应产生超过基准 2.0 的动态下压；无笔宽普通线保持基准 2.0
    assert any(z > 2.3 for z in zs), f"未生成动态笔压 Z 下压: {zs}"
    assert any(abs(z - 2.0) < 1e-4 for z in zs), f"普通线未保持基准下压: {zs}"
    assert all(0.0 <= z <= 2.6 + 1e-6 for z in zs)
