"""AI 排版工具层测试：坐标语义、内容生成、布局检查、可撤销、存盘/导出。"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from writerstudio.ai.tools import AiTools, ToolError  # noqa: E402
from writerstudio.settings import K_AI_ENABLED, Settings  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture()
def win(qapp):
    """关闭 AI 服务的主窗口（本文件直接测工具层，不占端口）。"""
    from writerstudio.ui.main_window import MainWindow
    st = Settings()
    st.set(K_AI_ENABLED, False)
    w = MainWindow(st)
    yield w
    w.close()


@pytest.fixture()
def tools(win):
    return AiTools(win)


# --------------------------------------------------------------- 页面与查询
def test_get_page_info_semantics(tools):
    r = tools.call("get_page_info", {})
    assert r["width_mm"] == pytest.approx(297.0)
    assert r["height_mm"] == pytest.approx(210.0)
    assert "左上" in r["coords"]           # AI 语义固定是左上原点
    assert r["object_count"] == 0


def test_set_page(tools):
    tools.call("set_page", {"width": 210, "height": 297, "margin": 8})
    r = tools.call("get_page_info", {})
    assert r["width_mm"] == pytest.approx(210.0)
    assert r["height_mm"] == pytest.approx(297.0)
    assert r["margin_mm"] == pytest.approx(8.0)
    tools.win.controller.undo()            # 可撤销
    assert tools.call("get_page_info", {})["width_mm"] == pytest.approx(297.0)


def test_list_fonts_names_valid(tools, win):
    r = tools.call("list_fonts", {})
    names = [f["name"] for f in r["fonts"]]
    assert names
    visible = {e.name: e for e in win.font_manager.visible_entries()}
    assert set(names) <= set(visible)
    has_positive = False
    for f in r["fonts"]:
        assert "glyph_count" in f
        expected = visible[f["name"]].hint_glyph_count()
        assert f["glyph_count"] == (expected if expected >= 0 else None)
        if isinstance(f["glyph_count"], int) and f["glyph_count"] > 0:
            has_positive = True
    assert has_positive


# --------------------------------------------------------------- 文本
def test_add_text_top_left_anchor_and_bbox(tools, win):
    r = tools.call("add_text", {"text": "测试标题", "x": 30, "y": 20,
                                "size": 6})
    obj = win.controller.doc.find(r["id"])
    assert obj is not None
    assert obj.source.kind == "text"
    # bbox 左上角应落在 (30, 20)（AI 语义）
    assert r["bbox"]["x"] == pytest.approx(30, abs=0.5)
    assert r["bbox"]["y"] == pytest.approx(20, abs=0.5)
    assert r["bbox"]["w"] > 0 and r["bbox"]["h"] > 0
    assert r["fits_page"] is True
    # 内部坐标系是 y 向上：内部包围盒顶 = page.height - 20
    box = obj.world_bbox()
    assert box.y1 == pytest.approx(win.controller.doc.page.height - 20, abs=0.5)


def test_add_text_unknown_font_lists_available(tools, win):
    avail = [e.name for e in win.font_manager.visible_entries()]
    with pytest.raises(ToolError) as ei:
        tools.call("add_text", {"text": "字", "font_names": ["不存在的字体"]})
    msg = str(ei.value)
    assert "不存在的字体" in msg
    assert avail[0] in msg                 # 错误里带可用字体线索


def test_add_text_empty_rejected(tools):
    with pytest.raises(ToolError):
        tools.call("add_text", {"text": "   "})
    with pytest.raises(ToolError):
        tools.call("add_text", {"text": "ok", "align": "middle"})


def test_add_text_autoplace_no_overlap(tools, win):
    r1 = tools.call("add_text", {"text": "第一块内容", "size": 6})
    r2 = tools.call("add_text", {"text": "第二块内容", "size": 6})
    assert r1["bbox"] != r2["bbox"]        # 自动错开
    assert not tools.call("check_layout", {})["issues"]


def test_update_text_regenerates_and_undoes(tools, win):
    r = tools.call("add_text", {"text": "旧文字", "size": 6, "x": 20, "y": 20})
    n_before = len(win.controller.doc.find(r["id"]).local_strokes)
    r2 = tools.call("update_text", {"object_id": r["id"], "text": "换成全新的长一点文字",
                                    "size": 8})
    obj = win.controller.doc.find(r["id"])
    assert obj.source.data["text"] == "换成全新的长一点文字"
    assert obj.source.data["size"] == pytest.approx(8.0)
    assert r2["bbox"]["w"] > r["bbox"]["w"]        # 字多了且更大
    win.controller.undo()                          # 撤销修改
    obj = win.controller.doc.find(r["id"])
    assert obj.source.data["text"] == "旧文字"
    assert len(obj.local_strokes) == n_before


def test_update_text_non_text_object_rejected(tools, win):
    r = tools.call("add_markdown", {"markdown": "# 标题\n正文"})
    with pytest.raises(ToolError):
        tools.call("update_text", {"object_id": r["id"], "text": "x"})


# --------------------------------------------------------------- 富内容
def test_add_markdown_with_table(tools, win):
    md = ("# 实验数据\n\n| 次数 | 电压V | 电流A |\n|---|---|---|\n"
          "| 1 | 3.0 | 0.30 |\n| 2 | 6.0 | 0.61 |\n")
    r = tools.call("add_markdown", {"markdown": md, "x": 20, "y": 60})
    obj = win.controller.doc.find(r["id"])
    assert obj.source.kind == "markdown"
    assert r["bbox"]["w"] > 20             # 表格线拉开了宽度
    assert obj.meta.get("md_table_box")    # 表格外框已记录


def test_add_markdown_empty_rejected(tools):
    with pytest.raises(ToolError):
        tools.call("add_markdown", {"markdown": ""})


def test_add_equation(tools, win):
    pytest.importorskip("matplotlib")
    from writerstudio.content.equation import mathtext_available
    if not mathtext_available():
        pytest.skip("mathtext 不可用")
    r = tools.call("add_equation", {"latex": "$F = ma$", "x": 200, "y": 100})
    assert win.controller.doc.find(r["id"]) is not None
    assert r["bbox"]["w"] > 0


def test_add_tikz_with_width(tools, win):
    from writerstudio.content.tikz import tikz_available
    if not tikz_available():
        pytest.skip("TeX/TikZ 不可用")
    code = "\\draw[->] (0,0) -- (3,0) node[right]{$t$}; \\draw[->] (0,0) -- (0,2) node[above]{$v$};"
    r = tools.call("add_tikz", {"code": code, "width_mm": 80, "x": 180, "y": 120})
    obj = win.controller.doc.find(r["id"])
    assert obj.source.kind == "tikz"
    assert r["bbox"]["w"] == pytest.approx(80, rel=0.02)   # width_mm 生效


def test_add_tikz_compile_error_is_tool_error(tools):
    from writerstudio.content.tikz import tikz_available
    if not tikz_available():
        pytest.skip("TeX/TikZ 不可用")
    with pytest.raises(ToolError):
        tools.call("add_tikz", {"code": "\\thiscommanddoesnotexist{1}"})


# --------------------------------------------------------------- 几何编辑
def test_move_object_absolute_and_delta(tools, win):
    r = tools.call("add_text", {"text": "移动我", "size": 6})
    oid = r["id"]
    r1 = tools.call("move_object", {"object_id": oid, "x": 100, "y": 150})
    assert r1["bbox"]["x"] == pytest.approx(100, abs=0.5)
    assert r1["bbox"]["y"] == pytest.approx(150, abs=0.5)
    r2 = tools.call("move_object", {"object_id": oid, "dx": 5, "dy": -8})
    assert r2["bbox"]["x"] == pytest.approx(105, abs=0.5)
    assert r2["bbox"]["y"] == pytest.approx(142, abs=0.5)
    with pytest.raises(ToolError):
        tools.call("move_object", {"object_id": "obj-9999", "x": 1, "y": 1})


def test_transform_object_scale_rotate(tools, win):
    r = tools.call("add_text", {"text": "缩放旋转", "size": 6, "x": 40, "y": 40})
    oid = r["id"]
    r1 = tools.call("transform_object", {"object_id": oid, "scale": 2.0})
    assert r1["bbox"]["w"] == pytest.approx(r["bbox"]["w"] * 2, rel=0.02)
    r2 = tools.call("transform_object", {"object_id": oid, "rotate_deg": 90})
    assert r2["bbox"]["h"] == pytest.approx(r["bbox"]["w"] * 2, rel=0.05)
    with pytest.raises(ToolError):
        tools.call("transform_object", {"object_id": oid})


def test_remove_and_clear_undo(tools, win):
    tools.call("add_text", {"text": "甲", "size": 6})
    r2 = tools.call("add_text", {"text": "乙", "size": 6})
    tools.call("remove_object", {"object_id": r2["id"]})
    assert len(win.controller.doc.objects) == 1
    win.controller.undo()
    assert len(win.controller.doc.objects) == 2
    tools.call("clear_page", {})
    assert len(win.controller.doc.objects) == 0
    win.controller.undo()
    assert len(win.controller.doc.objects) == 2


# --------------------------------------------------------------- 布局检查
def test_check_layout_out_of_page(tools):
    tools.call("add_text", {"text": "出界文字", "size": 6, "x": 280, "y": 200})
    r = tools.call("check_layout", {})
    assert r["ok"] is False
    types = [i["type"] for i in r["issues"]]
    assert "out_of_page" in types


def test_check_layout_overlap_and_margin(tools, win):
    tools.call("add_text", {"text": "重叠测试内容甲", "size": 6, "x": 50, "y": 50})
    tools.call("add_text", {"text": "重叠测试内容乙", "size": 6, "x": 52, "y": 51})
    r = tools.call("check_layout", {})
    types = [i["type"] for i in r["issues"]]
    assert "overlap" in types
    # 贴到页顶但不越出页面 → crosses_margin 警告（边距 10mm，不算 error）
    tools.call("move_object", {"object_id": win.controller.doc.objects[-1].id,
                               "x": 52, "y": 2})
    r2 = tools.call("check_layout", {})
    assert any(i["type"] == "crosses_margin" for i in r2["issues"])
    assert r2["ok"] is True                # 警告不算 error


# --------------------------------------------------------------- 预览/存盘
def test_render_preview_png(tools):
    tools.call("add_text", {"text": "预览渲染", "size": 8, "x": 40, "y": 40})
    r = tools.call("render_preview", {"width_px": 800})
    import base64
    raw = base64.b64decode(r["png_base64"])
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(raw) > 2000
    assert r["height_px"] == pytest.approx(800 * 210 / 297, rel=0.01)


def test_save_and_open_project_roundtrip(tools, win, tmp_path):
    tools.call("add_text", {"text": "存盘往返", "size": 6, "x": 30, "y": 30})
    p = tmp_path / "roundtrip.wsproj"
    r = tools.call("save_project", {"path": str(p)})
    assert r["ok"] is True
    assert p.exists()
    assert win.project_path == str(p)
    tools.call("clear_page", {})
    r2 = tools.call("open_project", {"path": str(p)})
    assert r2["object_count"] == 1
    obj = win.controller.doc.objects[0]
    assert obj.source.data["text"] == "存盘往返"


def test_save_without_path_rejected(tools, win, monkeypatch):
    monkeypatch.setattr(win, "project_path", None)
    with pytest.raises(ToolError):
        tools.call("save_project", {})


def test_export_gcode(tools, tmp_path):
    tools.call("add_text", {"text": "G代码导出", "size": 6, "x": 30, "y": 30})
    p = tmp_path / "out.gcode"
    r = tools.call("export_gcode", {"path": str(p)})
    assert r["strokes"] > 0
    text = p.read_text()
    assert "G21" in text
    with pytest.raises(ToolError):
        tools.call("export_gcode", {"path": ""})


# --------------------------------------------------------------- 扰动透传
def test_content_tools_perturb_changes_output(tools, win):
    """markdown/公式接受 perturb+seed：不同种子产出不同笔画（抖动生效）。"""
    pytest.importorskip("matplotlib")
    from writerstudio.content.equation import mathtext_available
    if not mathtext_available():
        pytest.skip("mathtext 不可用")
    p = {"enabled": True, "size_sigma": 0.05, "stroke_x_sigma": 0.3}
    r1 = tools.call("add_equation", {"latex": "$E = mc^2$", "seed": 1,
                                     "perturb": p})
    r2 = tools.call("add_equation", {"latex": "$E = mc^2$", "seed": 2,
                                     "perturb": p})
    o1 = win.controller.doc.find(r1["id"])
    o2 = win.controller.doc.find(r2["id"])
    s1 = [tuple(round(v, 2) for pt in s.points for v in pt)
          for s in o1.local_strokes]
    s2 = [tuple(round(v, 2) for pt in s.points for v in pt)
          for s in o2.local_strokes]
    assert s1 != s2                       # 种子不同 → 笔画不同

    m1 = tools.call("add_markdown", {"markdown": "# 抖动\n**测试**段落",
                                     "perturb": p, "seed": 3})
    om = win.controller.doc.find(m1["id"])
    assert om.source.data["perturb"]["enabled"] is True


def test_add_text_direction_vertical(tools, win):
    r = tools.call("add_text", {"text": "床前明月光\n疑是地上霜",
                                "direction": "v-rl", "size": 8})
    obj = win.controller.doc.find(r["id"])
    assert obj.source.data["direction"] == "v-rl"
    assert r["bbox"]["w"] > 0 and r["bbox"]["h"] > 0
    with pytest.raises(ToolError):
        tools.call("add_text", {"text": "x", "direction": "斜排"})


# --------------------------------------------------------- 锚点与干跑测量
def test_add_text_anchor_bottom_left(tools, win):
    """bottom-left：包围盒左下角落到 (x,y)——往格子里写字时贴线用。"""
    r = tools.call("add_text", {"text": "ABC", "size": 8.0, "x": 50, "y": 60,
                                "anchor": "bottom-left",
                                "font_names": ["futural"]})
    b = r["bbox"]
    assert b["x"] == pytest.approx(50.0, abs=0.01)
    assert b["y"] + b["h"] == pytest.approx(60.0, abs=0.01)   # 下沿贴到 y


def test_add_text_anchor_baseline_left(tools, win):
    """baseline-left：首行基线左端落到 (x,y)（比 bottom-left 更精确贴线）。"""
    r = tools.call("add_text", {"text": "ABC", "size": 10.0, "x": 40, "y": 80,
                                "anchor": "baseline-left",
                                "font_names": ["futural"]})
    b = r["bbox"]
    assert b["x"] == pytest.approx(40.0, abs=0.01)
    # 基线在包围盒内（字形主体在基线上方、下缘略低于基线）
    assert b["y"] + b["h"] <= 80.0 + 0.01


def test_move_object_with_anchor(tools, win):
    r = tools.call("add_text", {"text": "ABC", "size": 8.0, "x": 20, "y": 20,
                                "font_names": ["futural"]})
    oid = r["id"]
    m = tools.call("move_object", {"object_id": oid, "x": 100, "y": 150,
                                   "anchor": "bottom-left"})
    b = m["bbox"]
    assert b["x"] == pytest.approx(100.0, abs=0.01)
    assert b["y"] + b["h"] == pytest.approx(150.0, abs=0.01)


def test_add_text_rejects_bad_anchor(tools):
    with pytest.raises(ToolError) as ei:
        tools.call("add_text", {"text": "A", "anchor": "middle"})
    assert "anchor" in str(ei.value)


def test_measure_text_does_not_add_object(tools, win):
    before = len(win.controller.doc.objects)
    r = tools.call("measure_text", {"text": "床前明月光", "size": 8.0,
                                    "font_names": ["STRK-Kaiti"]})
    assert len(win.controller.doc.objects) == before      # 干跑，不改文档
    assert r["width_mm"] > 0 and r["height_mm"] > 0
    assert r["line_count"] == 1
    assert 0 <= r["first_baseline_from_top_mm"] <= r["height_mm"]


def test_measure_text_reports_missing(tools):
    # Ω 由内置单线符号补上（不再整字丢失），真正画不出的才进 missing
    r = tools.call("measure_text", {"text": "kΩ☃", "size": 6.0,
                                    "font_names": ["STRK-Kaiti"]})
    assert "☃" in r["missing"] and "Ω" not in r["missing"]
    assert "warning" in r


# ------------------------------------------------------------- 参考图层
def _form_image(tmp_path):
    from PIL import Image, ImageDraw
    p = tmp_path / "form.png"
    im = Image.new("RGB", (600, 300), "white")
    ImageDraw.Draw(im).rectangle([10, 10, 590, 290], outline="black", width=2)
    im.save(p)
    return p


def test_reference_crud_and_preview(tools, win, tmp_path):
    img = _form_image(tmp_path)
    r = tools.call("add_reference_image", {"path": str(img), "opacity": 0.5})
    ref_id = r["id"]
    assert r["bbox"]["w"] > 0
    listed = tools.call("list_references", {})["references"]
    assert [x["id"] for x in listed] == [ref_id]
    assert "不会写进 G-code" in tools.call("list_references", {})["note"]

    # 更新：改透明度 + 用锚点重新落点
    u = tools.call("update_reference", {"reference_id": ref_id, "opacity": 0.2,
                                        "x": 30, "y": 40,
                                        "anchor": "bottom-left"})
    assert u["bbox"]["x"] == pytest.approx(30.0, abs=0.05)
    assert u["bbox"]["y"] + u["bbox"]["h"] == pytest.approx(40.0, abs=0.05)
    assert tools.call("list_references", {})["references"][0]["opacity"] == \
        pytest.approx(0.2)

    # 预览：include_references 会计入绘制（且不影响内容渲染）
    p1 = tools.call("render_preview", {"width_px": 600,
                                       "include_references": True})
    p2 = tools.call("render_preview", {"width_px": 600})
    assert p1["references_drawn"] == 1
    assert p2["references_drawn"] == 0
    assert p1["png_base64"] != p2["png_base64"]

    # 删除（可撤销）
    d = tools.call("remove_reference", {"reference_id": ref_id})
    assert d["removed"] == 1
    assert tools.call("list_references", {})["count"] == 0
    win.controller.undo_stack.undo()
    assert tools.call("list_references", {})["count"] == 1


def test_add_reference_missing_file(tools, tmp_path):
    with pytest.raises(ToolError) as ei:
        tools.call("add_reference_image",
                   {"path": str(tmp_path / "nope.png")})
    assert "不存在" in str(ei.value)


def test_remove_all_references(tools, win, tmp_path):
    img = _form_image(tmp_path)
    tools.call("add_reference_image", {"path": str(img)})
    tools.call("add_reference_image", {"path": str(img)})
    assert tools.call("remove_reference", {})["removed"] == 2
    assert tools.call("list_references", {})["count"] == 0


# --------------------------------------------------- 字体过滤 / 布局检查
def test_list_fonts_filter_and_kind(tools):
    all_fonts = tools.call("list_fonts", {})
    assert all_fonts["total"] >= 1
    one = all_fonts["fonts"][0]["name"]
    f = tools.call("list_fonts", {"filter": one})
    assert f["matched"] >= 1
    assert all(one.lower() in x["name"].lower()
               or one.lower() in (x["display_name"] or "").lower()
               for x in f["fonts"])
    k = tools.call("list_fonts", {"kind": "hershey"})
    assert k["fonts"] and all(x["kind"] == "hershey" for x in k["fonts"])


def test_check_layout_overlap_has_bbox(tools):
    tools.call("add_text", {"text": "AAAA", "size": 10.0, "x": 40, "y": 60,
                            "font_names": ["futural"]})
    tools.call("add_text", {"text": "BBBB", "size": 10.0, "x": 42, "y": 62,
                            "font_names": ["futural"]})
    r = tools.call("check_layout", {})
    overlaps = [i for i in r["issues"] if i["type"] == "overlap"]
    assert overlaps
    ov = overlaps[0]
    # 相交矩形与双方 bbox 都在，程序化修版不必自己再算
    assert ov["overlap_bbox"]["w"] > 0 and ov["overlap_bbox"]["h"] > 0
    assert len(ov["bbox"]) == 2
    assert ov["overlap_area_mm2"] > 0


def test_check_tex_reports_environment(tools):
    r = tools.call("check_tex", {})
    assert set(r) >= {"ok", "engine", "converter", "notes", "texmf"}
    # texmf 诊断必须包含隔离 HOME 场景下的关键路径
    assert "TEXMFHOME" in r["texmf"] and "xelatex_fmt" in r["texmf"]


def test_markdown_reports_missing_chars(tools):
    """Markdown 的缺字不再静默消失（此前只有文本对象才上报）。

    Ω 走内置单线符号兜底，画得出；真正没有字形来源的 ☃ 必须上报。
    """
    r = tools.call("add_markdown", {
        "markdown": "| 电阻 | 值 |\n|---|---|\n| R1 | 10kΩ |\n",
        "size": 4.0, "font_names": ["STRK-Kaiti"]})
    assert "Ω" not in (r.get("missing") or []), r
    r2 = tools.call("add_markdown", {
        "markdown": "| 电阻 | 值 |\n|---|---|\n| R1 | 10k☃ |\n",
        "size": 4.0, "font_names": ["STRK-Kaiti"]})
    assert "☃" in (r2.get("missing") or []), r2
    assert "无法绘制" in r2.get("warning", "")


# --------------------------------------------------- Issue #2 参考图预览方向
def test_render_preview_reference_image_upright_and_matches_canvas(
        tools, win, tmp_path):
    """render_preview 参考图必须正向（上红下蓝），与主画布及旋转后方向一致。"""
    import base64
    from PIL import Image, ImageDraw
    from PySide6.QtCore import QByteArray
    from PySide6.QtGui import QImage
    from writerstudio.core.document import ROTATE_CW

    p = tmp_path / "asym.png"
    im = Image.new("RGB", (200, 200))
    draw = ImageDraw.Draw(im)
    draw.rectangle([0, 0, 199, 99], fill=(220, 20, 20))      # 上半纯红
    draw.rectangle([0, 100, 199, 199], fill=(20, 20, 220))   # 下半纯蓝
    im.save(p)

    tools.call("add_reference_image", {
        "path": str(p), "x": 0, "y": 0, "anchor": "top-left",
        "width_mm": 297.0, "opacity": 1.0,
    })

    # 1) 正常放置：预览图上半为红、下半为蓝（此前被垂直翻转成上蓝下红）
    res = tools.call("render_preview", {
        "width_px": 400, "include_references": True,
    })
    out_img = QImage.fromData(
        QByteArray(base64.b64decode(res["png_base64"])), "PNG")
    top_c = out_img.pixelColor(out_img.width() // 2, out_img.height() // 4)
    bot_c = out_img.pixelColor(out_img.width() // 2, out_img.height() * 3 // 4)
    assert top_c.red() > 200 and top_c.blue() < 40
    assert bot_c.blue() > 200 and bot_c.red() < 40

    # 2) 与主画布 ReferenceGraphicsItem 实际渲染方向对照：画面同样上红下蓝
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QPainter
    page = win.controller.doc.page
    canvas_img = QImage(400, int(round(400 * page.height / page.width)),
                        QImage.Format_RGB32)
    canvas_img.fill(0xFFFFFF)
    painter = QPainter(canvas_img)
    # CanvasView 视口是 Y 向下，场景是 Y 向上：与 CanvasView 相同做一次视口翻转
    painter.translate(0.0, float(canvas_img.height()))
    painter.scale(1.0, -1.0)
    win.canvas.scene().render(
        painter,
        QRectF(0.0, 0.0, canvas_img.width(), canvas_img.height()),
        QRectF(0.0, 0.0, page.width, page.height),
    )
    painter.end()
    cv_top = canvas_img.pixelColor(canvas_img.width() // 2,
                                   canvas_img.height() // 4)
    cv_bot = canvas_img.pixelColor(canvas_img.width() // 2,
                                   canvas_img.height() * 3 // 4)
    assert cv_top.red() > 200 and cv_top.blue() < 40
    assert cv_bot.blue() > 200 and cv_bot.red() < 40

    # 3) 顺时针旋转页面 90° 后：原上红转到右侧、原下蓝转到左侧
    win._rotate_page(ROTATE_CW)
    res_rot = tools.call("render_preview", {
        "width_px": 400, "include_references": True,
    })
    rot_img = QImage.fromData(
        QByteArray(base64.b64decode(res_rot["png_base64"])), "PNG")
    left_c = rot_img.pixelColor(rot_img.width() // 4, rot_img.height() // 2)
    right_c = rot_img.pixelColor(rot_img.width() * 3 // 4, rot_img.height() // 2)
    assert left_c.blue() > 200 and left_c.red() < 40
    assert right_c.red() > 200 and right_c.blue() < 40


def test_render_preview_reference_svg_upright(tools, tmp_path):
    """SVG 参考图在 render_preview 中同样正向（上红下蓝）。"""
    import base64
    from PySide6.QtCore import QByteArray
    from PySide6.QtGui import QImage

    svg = tmp_path / "asym.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200"'
        ' viewBox="0 0 200 200">'
        '<rect x="0" y="0" width="200" height="100" fill="#dc1414"/>'
        '<rect x="0" y="100" width="200" height="100" fill="#1414dc"/>'
        '</svg>',
        encoding="utf-8",
    )
    tools.call("add_reference_image", {
        "path": str(svg), "x": 0, "y": 0, "anchor": "top-left",
        "width_mm": 297.0, "opacity": 1.0,
    })
    res = tools.call("render_preview", {
        "width_px": 400, "include_references": True,
    })
    out_img = QImage.fromData(
        QByteArray(base64.b64decode(res["png_base64"])), "PNG")
    top_c = out_img.pixelColor(out_img.width() // 2, out_img.height() // 4)
    bot_c = out_img.pixelColor(out_img.width() // 2, out_img.height() * 3 // 4)
    assert top_c.red() > 200 and top_c.blue() < 40
    assert bot_c.blue() > 200 and bot_c.red() < 40


# --------------------------------------------------- Issue #3 MCP 标定闭环工具
def test_ai_pen_test_and_set_start_origin(tools, win, qapp):
    """MCP 新增 pen_test 与 set_start_origin：支持深度测试写回与参考点校准。"""
    import time
    from writerstudio.machine.serial_link import FakeSerial
    from writerstudio.machine.start_point import MODE_CANVAS, MODE_REGISTERED

    # 未连接时返回可读错误
    with pytest.raises(ToolError, match="未连接"):
        tools.call("pen_test", {})
    with pytest.raises(ToolError, match="未连接"):
        tools.call("set_start_origin", {})

    fake = FakeSerial(initial_pos=(42.5, 18.0, 0.0))
    mp = win.machine_panel
    mp.pen_mode.setCurrentIndex(mp.pen_mode.findData("z"))
    mp.pen_up_z.setValue(0.0)
    mp.pen_down_z.setValue(-2.0)
    mp.pen_z_feed.setValue(3000.0)
    mp.link._greeting = False
    mp.link.connect_backend(fake)
    try:
        # 等待状态回报填充机械坐标
        mp.link.request_status()
        end = time.time() + 2.0
        while time.time() < end and mp.machine_pos() is None:
            qapp.processEvents()
            time.sleep(0.01)

        # 1) pen_test tap + 临时深度 + 写回 pen_down_z
        r = tools.call("pen_test", {
            "action": "tap", "z": -3.2, "hold_ms": 100, "apply_z": True,
        })
        assert r["ok"] is True
        assert r["commands"] == ["G1 G90 Z-3.2 F3000"]
        assert r["applied_z"] is True
        assert mp.pen_down_z.value() == pytest.approx(-3.2)
        end = time.time() + 1.0
        while time.time() < end and mp._pen_test_timer.isActive():
            qapp.processEvents()
            time.sleep(0.01)
        qapp.processEvents()
        assert fake.out_lines[-1] == "G1 G90 Z0 F3000"

        # 2) pen_test down / up 配对
        r_down = tools.call("pen_test", {"action": "down"})
        assert r_down["commands"] == ["G1 G90 Z-3.2 F3000"]
        assert not mp._pen_test_timer.isActive()
        r_up = tools.call("pen_test", {"action": "up"})
        assert r_up["commands"] == ["G1 G90 Z0 F3000"]

        # 3) set_start_origin canvas 模式
        r_c = tools.call("set_start_origin", {"mode": "canvas"})
        assert r_c["mode"] == MODE_CANVAS
        assert r_c["machine_xy"] == pytest.approx([42.5, 18.0])

        # 4) set_start_origin register 模式（按页面 AI 坐标放参考标记并校准）
        r_reg = tools.call("set_start_origin", {
            "mode": "register", "page_x": 20.0, "page_y": 30.0,
        })
        assert r_reg["mode"] == MODE_REGISTERED
        assert r_reg["machine_xy"] == pytest.approx([42.5, 18.0])
        assert r_reg["marker_page_ai"]["x"] == pytest.approx(20.0)
        assert r_reg["marker_page_ai"]["y"] == pytest.approx(30.0)
        s_page, _off = win._start_anchor()
        assert s_page == pytest.approx((20.0, win.controller.doc.page.height - 30.0))

        # 5) 清除起点标记
        r_clr = tools.call("set_start_origin", {"clear": True})
        assert r_clr["cleared"] is True
        assert mp.start_point.pen_marker is None
    finally:
        mp.link.disconnect()


# --------------------------------------------------- Issue #5 字库热重载工具
def test_rescan_fonts_hot_reload_and_regenerate(tools, win, tmp_path):
    """rescan_fonts：感知新增/覆盖/删除字库，清空旧缓存，同步面板并支持可撤销重排。"""
    import json

    fm = win.font_manager
    orig_user_dir = fm.user_dir
    stroke_dir = tmp_path / "stroke-json"
    stroke_dir.mkdir(parents=True)
    font_file = stroke_dir / "STRK-DynamicTest.json"

    try:
        fm.user_dir = tmp_path
        # 初始重扫：尚无自定义字体
        r0 = tools.call("rescan_fonts", {})
        assert r0["ok"] is True
        assert r0["user_font_dir"] == str(tmp_path)
        assert not any(f["name"] == "STRK-DynamicTest" for f in r0["fonts"])
        v0 = r0["version"]

        # 1) 外部脚本写入新单线字库（仅含「一」1 条笔画）
        font_file.write_text(json.dumps({
            "U+4E00": [[[0.1, 0.5], [0.9, 0.5]]],
        }), encoding="utf-8")

        # 模拟面板里存在过期内存缓存，确认重扫会清空
        win.font_panel._counts["STRK-DynamicTest"] = 999

        r1 = tools.call("rescan_fonts", {})
        assert r1["ok"] is True
        assert r1["version"] == v0 + 1
        assert r1["before"] == r0["total"] or r1["before"] >= 0
        assert r1["total"] == r0["total"] + 1
        assert "STRK-DynamicTest" in r1["added"]
        assert r1["removed"] == []
        assert any(
            f["name"] == "STRK-DynamicTest" and f["kind"] == "stroke-json"
            for f in r1["fonts"]
        )
        assert "STRK-DynamicTest" not in win.font_panel._counts
        # 左侧字体面板同步刷新
        panel_names = [
            win.font_panel.list.item(i).data(0x0100)
            for i in range(win.font_panel.list.count())
        ]
        assert "STRK-DynamicTest" in panel_names

        # 支持 filter / kind 过滤返回清单
        rf = tools.call("rescan_fonts", {
            "filter": "DynamicTest", "kind": "stroke-json",
        })
        assert rf["matched"] == 1
        assert [f["name"] for f in rf["fonts"]] == ["STRK-DynamicTest"]

        # 用新字库写「一」（1 条笔画）
        added = tools.call("add_text", {
            "text": "一", "font_names": ["STRK-DynamicTest"],
            "x": 20, "y": 20, "size": 10,
        })
        obj = win.controller.doc.find(added["id"])
        assert obj is not None and len(obj.local_strokes) == 1

        # 2) 磁盘原地覆盖同名字体：「一」改为 2 条笔画，并新增「二」
        font_file.write_text(json.dumps({
            "U+4E00": [
                [[0.1, 0.4], [0.9, 0.4]],
                [[0.1, 0.6], [0.9, 0.6]],
            ],
            "U+4E8C": [
                [[0.2, 0.3], [0.8, 0.3]],
                [[0.1, 0.7], [0.9, 0.7]],
            ],
        }), encoding="utf-8")

        # 热重载 + regenerate=True：同步更新画布上已有对象且可撤销
        r2 = tools.call("rescan_fonts", {"regenerate": True})
        assert r2["ok"] is True
        assert r2["version"] > r1["version"]
        assert r2["regenerated"] == 1
        assert len(obj.local_strokes) == 2

        # 撤销重排应还原为旧笔画，重做再回到新笔画
        win.controller.undo()
        assert len(obj.local_strokes) == 1
        win.controller.redo()
        assert len(obj.local_strokes) == 2

        # 新增字「二」可直接使用且无缺字
        added2 = tools.call("add_text", {
            "text": "二", "font_names": ["STRK-DynamicTest"],
            "x": 40, "y": 20, "size": 10,
        })
        assert not added2.get("missing")

        # 3) 删除该字体文件后再次重扫，removed 正确报告
        font_file.unlink()
        r3 = tools.call("rescan_fonts", {})
        assert "STRK-DynamicTest" in r3["removed"]
        assert not any(f["name"] == "STRK-DynamicTest" for f in r3["fonts"])
    finally:
        fm.user_dir = orig_user_dir
        win.font_panel._rescan()


def test_ai_multipage_paginate_and_batch_export(tools, win, tmp_path):
    # 1. 多页基础操作：list_pages / add_page / switch_page / remove_page
    lp0 = tools.call("list_pages", {})
    assert lp0["page_count"] == 1
    assert lp0["current_page_index"] == 0

    ap = tools.call("add_page", {"name": "附页", "width": 148.0, "height": 210.0})
    assert ap["ok"] is True
    assert ap["page_count"] == 2
    assert ap["current_page_index"] == 1

    sp = tools.call("switch_page", {"page_index": 0})
    assert sp["ok"] is True
    assert sp["current_page_index"] == 0

    rp = tools.call("remove_page", {"page_index": 1})
    assert rp["ok"] is True
    assert rp["page_count"] == 1

    # 单页不能再删除
    with pytest.raises(ToolError):
        tools.call("remove_page", {})

    # 2. set_page 支持设置辅助线与多页书写模式
    sp_res = tools.call("set_page", {
        "width": 148.0,
        "height": 210.0,
        "margin": 12.0,
        "duplex_rotate_mode": "even",
        "guide": {
            "style": "lines",
            "line_spacing": 8.0,
            "top_margin": 18.0,
            "bottom_margin": 14.0,
            "left_margin": 10.0,
            "right_margin": 10.0,
        },
    })
    assert sp_res["duplex_rotate_mode"] == "even"
    assert sp_res["guide"]["style"] == "lines"

    # 3. measure_text 支持 fixed_line_height 与 frame_height 并返回溢出切片
    long_txt = "\n".join(f"Line {i:02d} hello world" for i in range(1, 45))
    mt = tools.call("measure_text", {
        "text": long_txt,
        "size": 4.8,
        "frame_width": 120.0,
        "fixed_line_height": 8.0,
        "frame_height": 24.0,
    })
    assert mt["has_overflow"] is True
    assert mt["overflow_index"] > 0
    assert mt["overflow_count"] > 0
    assert mt["overflow_text"]

    # 4. paginate_text 自动结合横线辅助线分多页生成串联文档
    pg = tools.call("paginate_text", {
        "text": long_txt,
        "size": 4.8,
    })
    assert pg["ok"] is True
    assert pg["page_count"] >= 2
    assert pg["added_pages"] == pg["page_count"]
    assert pg["duplex_rotate_mode"] == "even"
    first_oid = pg["pages"][0]["object_id"]

    # update_text 支持 sync_flow_style=True 同步全链字号
    up = tools.call("update_text", {
        "object_id": first_oid,
        "size": 5.2,
        "sync_flow_style": True,
    })
    assert up["ok"] is True
    assert win.controller.doc.pages[1].objects[0].source.data["size"] == pytest.approx(5.2)

    # 5. export_gcode 支持 page_index / duplex_mode；export_pages_gcode 批量导出多页 G-code
    out_g2 = tmp_path / "p2.gcode"
    eg = tools.call("export_gcode", {"path": str(out_g2), "page_index": 1, "duplex_mode": "follow"})
    assert eg["ok"] is True
    assert eg["rotated_180"] is True
    assert out_g2.exists()

    batch_dir = tmp_path / "batch_gcode"
    bg = tools.call("export_pages_gcode", {"out_dir": str(batch_dir), "prefix": "note"})
    assert bg["ok"] is True
    assert bg["exported_count"] == pg["page_count"]
    assert bg["rotated_count"] >= 1
    assert (batch_dir / "note_001.gcode").exists()
    assert (batch_dir / "note_002.gcode").exists()

    # 6. export_pdf 支持 all_pages=True 导出合并多页矢量 PDF
    pdf_all = tmp_path / "all_pages.pdf"
    ep = tools.call("export_pdf", {"path": str(pdf_all), "all_pages": True})
    assert ep["ok"] is True
    assert ep["page_count"] == pg["page_count"]
    assert f"/Count {pg['page_count']}".encode("ascii") in pdf_all.read_bytes()

    # 7. remove_page / remove_object 删除末尾接力页/框后，前一页应立刻恢复 has_overflow=True
    last_idx = pg["page_count"] - 1
    tools.call("remove_page", {"page_index": last_idx})
    prev_tail = win.controller.doc.pages[last_idx - 1].objects[0]
    assert prev_tail.meta.get("has_overflow") is True

    win.controller.undo()
    tools.call("switch_page", {"page_index": last_idx})
    last_obj_id = win.controller.doc.pages[last_idx].objects[0].id
    tools.call("remove_object", {"object_id": last_obj_id})
    assert win.controller.doc.pages[last_idx - 1].objects[0].meta.get("has_overflow") is True
