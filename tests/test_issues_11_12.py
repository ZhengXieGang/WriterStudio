"""Issue #11 与 Issue #12 专项测试。

覆盖：
1. Issue #11：PerturbPanel 随机种子手动输入（且不破坏预设回显）、TextEditDialog 字体种子双向同步。
2. Issue #12：
   - 绝对固定行距（fixed_line_height）不随字号变化偏移；
   - 定高截断与精确溢出切片（不丢字、不重复字、末尾换行无虚假溢出）；
   - 同页与跨页多文本框串联重流（reflow_flow_chain）及任一节点编辑反向同步；
   - 多页 Document 与跨页撤销防护（切页后 undo 自动切回目标页）；
   - 多页与笔记本横线配置的 .wsproj + 池化历史序列化往返；
   - 双面奇偶页 180° G-code 自动旋转输出（源对象保持正向不变）；
   - 笔记本辅助横线视图绘制且永不进 G-code；
   - 笔记本长文向导自动分页构建与 MainWindow 页面管理/批量导出集成。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import QRectF  # noqa: E402
from PySide6.QtGui import QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from writerstudio.core.document import (  # noqa: E402
    DEFAULT_GUIDE_LINE_WIDTH,
    DUPLEX_EVEN,
    DUPLEX_NONE,
    DUPLEX_ODD,
    GUIDE_DOUBLE_LINES,
    GUIDE_GRID,
    GUIDE_LINES,
    GUIDE_NONE,
    Document,
    PageData,
    PageSpec,
    is_default_guide,
    make_static_object,
    normalized_guide,
)
from writerstudio.ai.tools import AiTools  # noqa: E402
from writerstudio.core.strokes import Stroke  # noqa: E402
from writerstudio.fonts.builder import (  # noqa: E402
    TextSpec,
    make_text_object,
)
from writerstudio.fonts.flow import (  # noqa: E402
    apply_flow_text_edit,
    collect_flow_chain,
    reflow_flow_chain,
)
from writerstudio.fonts.layout import TextStyle, layout_text  # noqa: E402
from writerstudio.fonts.manager import FontManager  # noqa: E402
from writerstudio.fonts.model import KIND_STROKE_JSON, FontFamily, Glyph  # noqa: E402
from writerstudio.machine.config import GCodeConfig  # noqa: E402
from writerstudio.machine.gcode_gen import generate_from_document  # noqa: E402
from writerstudio.machine.gcode_parser import parse_gcode  # noqa: E402
from writerstudio.page_presets import PagePresetStore  # noqa: E402
from writerstudio.perturb.params import PerturbParams  # noqa: E402
from writerstudio.project import (  # noqa: E402
    ProjectData,
    load_project,
    regenerate_all,
    save_project,
)
from writerstudio.settings import Settings, _MemoryBackend  # noqa: E402
from writerstudio.ui.controller import DocumentController  # noqa: E402
from writerstudio.ui.main_window import MainWindow  # noqa: E402
from writerstudio.ui.notebook_dialog import build_notebook_pages, compute_notebook_frame  # noqa: E402
from writerstudio.ui.page_dialog import PageSetupDialog  # noqa: E402
from writerstudio.ui.perturb_panel import PerturbPanel  # noqa: E402
from writerstudio.ui.text_dialog import TextEditDialog  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def _make_test_font(name: str = "test_mono") -> FontFamily:
    glyphs: dict[str, Glyph] = {}
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.,!?-+*/":
        glyphs[ch] = Glyph(
            char=ch,
            advance=0.6,
            strokes=[[(0.05, 0.0), (0.55, 0.8), (0.55, 0.0)]],
        )
    glyphs[" "] = Glyph(char=" ", advance=0.4, strokes=[])
    return FontFamily(
        name=name,
        kind=KIND_STROKE_JSON,
        display_name="Test Mono",
        ascent=0.8,
        descent=-0.2,
        units_per_em=1.0,
        default_advance=0.6,
        glyphs=glyphs,
    )


class _DummyFontManager:
    def __init__(self, font: FontFamily) -> None:
        self._font = font

    def get(self, name: str):
        return self._font if name == self._font.name else None

    def visible_entries(self):
        return []

    def get_entry(self, name: str):
        return None


# ---------------------------------------------------------------------------
# Issue #11：随机种子可手动编辑
# ---------------------------------------------------------------------------
def test_perturb_panel_seed_editable_preserves_preset(qapp):
    p = PerturbParams.natural(10.0, seed=42)
    panel = PerturbPanel(p, size_hint=10.0)
    assert panel.seed_spin.value() == 42
    assert panel.preset_combo.currentData() == "自然"

    panel.seed_spin.setValue(987654)
    out = panel.params()
    assert out.seed == 987654
    assert panel.preset_combo.currentData() == "自然"

    panel.reseed_btn.click()
    assert panel.seed_spin.value() != 987654
    assert panel.params().seed == panel.seed_spin.value()


def test_text_dialog_font_seed_editable_and_reseed_sync(qapp):
    fm = FontManager()
    entries = fm.visible_entries()
    fnames = [entries[0].name] if entries else []
    spec = TextSpec(text="Hello World", font_names=fnames, font_seed=12345)
    dlg = TextEditDialog(spec, fm)
    try:
        # 内容、字体、排版、手写扰动已拆分为 4 个独立 Tab
        assert [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())] == [
            "内容",
            "字体",
            "排版",
            "手写扰动",
        ]
        assert dlg.font_seed_spin.value() == 12345
        dlg.font_seed_spin.setValue(778899)
        assert dlg.result_spec().font_seed == 778899

        dlg.reseed_font_btn.click()
        new_seed = dlg.result_spec().font_seed
        assert new_seed != 778899
        assert dlg.font_seed_spin.value() == new_seed
    finally:
        dlg.close()

    # ContentDialog 的 Markdown 与公式页同样拆分为「内容」与「字体 / 排版」独立 Tab
    from PySide6.QtWidgets import QTabWidget
    from writerstudio.ui.content_dialog import ContentDialog, KIND_EQUATION, KIND_MARKDOWN
    cdlg = ContentDialog(fm, initial_kind=KIND_MARKDOWN)
    try:
        md_tabs = cdlg.stack.widget(0)
        assert isinstance(md_tabs, QTabWidget)
        assert [md_tabs.tabText(i) for i in range(md_tabs.count())] == [
            "内容",
            "字体 / 排版",
            "手写扰动",
        ]
        cdlg.kind_combo.setCurrentIndex(cdlg.kind_combo.findData(KIND_EQUATION))
        eq_tabs = cdlg.stack.widget(1)
        assert isinstance(eq_tabs, QTabWidget)
        assert [eq_tabs.tabText(i) for i in range(eq_tabs.count())] == [
            "内容",
            "字体 / 排版",
        ]
    finally:
        cdlg.close()


# ---------------------------------------------------------------------------
# Issue #12：固定行距、定高截断与串联接力排版
# ---------------------------------------------------------------------------
def test_fixed_line_height_independent_of_font_size():
    font = _make_test_font()
    text = "Line one\nLine two\nLine three\nLine four"
    s1 = TextStyle(size=4.0, fixed_line_height=8.0, line_spacing=1.4)
    s2 = TextStyle(size=6.5, fixed_line_height=8.0, line_spacing=2.2)

    lay1 = layout_text(text, [font], s1)
    lay2 = layout_text(text, [font], s2)
    ys1 = [ln.baseline_y for ln in lay1.lines]
    ys2 = [ln.baseline_y for ln in lay2.lines]
    assert ys1 == pytest.approx([0.0, -8.0, -16.0, -24.0])
    assert ys2 == pytest.approx([0.0, -8.0, -16.0, -24.0])


def test_frame_height_overflow_exact_roundtrip_no_char_loss():
    font = _make_test_font()
    # 构造带自动折行、显式换行和空行的长串，检查多块定高截断完全拼回原文
    text = (
        "Alpha beta gamma delta epsilon zeta.\n"
        "\n"
        "Second paragraph with more words to wrap across narrow box width.\n"
        "Third line ends cleanly.\n"
    )
    style = TextStyle(
        size=4.0,
        fixed_line_height=6.0,
        frame_width=32.0,
        frame_height=18.0,
    )
    chunks: list[str] = []
    rem = text
    for _ in range(20):
        lay = layout_text(rem, [font], style, with_strokes=False)
        if lay.overflow_index is None:
            chunks.append(rem)
            break
        chunks.append(rem[:lay.overflow_index])
        rem = lay.overflow_text
    assert "".join(chunks) == text
    assert all(len(c) > 0 for c in chunks)

    # 文本末尾带换行符但完全排得下时，不应触发虚假溢出页
    fit_text = "One\nTwo\n"
    fit_lay = layout_text(fit_text, [font], TextStyle(size=4.0, fixed_line_height=6.0, frame_height=30.0))
    assert fit_lay.overflow_index is None
    assert fit_lay.overflow_text == ""


def test_linked_flow_chain_reflow_and_back_edit():
    font = _make_test_font()
    mgr = _DummyFontManager(font)
    doc = Document()
    full = "Row1\nRow2\nRow3\nRow4\nRow5\nRow6"
    o0 = make_text_object(
        TextSpec(text=full, font_names=[font.name], size=4.0, fixed_line_height=6.0,
                 frame_width=40.0, frame_height=12.0, flow_id="chainA", flow_index=0),
        mgr,
    )
    o1 = make_text_object(
        TextSpec(text="", font_names=[font.name], size=4.0, fixed_line_height=6.0,
                 frame_width=40.0, frame_height=12.0, flow_id="chainA", flow_index=1),
        mgr,
    )
    doc.add(o0)
    doc.add(o1)
    # 加第 2 页放第 3 个接力框
    doc.add_page(switch=False)
    o2 = make_text_object(
        TextSpec(text="", font_names=[font.name], size=4.0, fixed_line_height=6.0,
                 frame_width=40.0, frame_height=18.0, flow_id="chainA", flow_index=2),
        mgr,
    )
    doc.pages[1].objects.append(o2)

    chain = collect_flow_chain(doc, "chainA")
    assert chain == [o0, o1, o2]
    reflow_flow_chain(doc, "chainA", mgr)

    assert o0.source.data["text"] == full
    assert o0.meta["has_overflow"] is False
    assert o1.meta["has_overflow"] is False
    assert o2.meta["has_overflow"] is False
    assert o1.source.data["text"] == "Row3\nRow4\n"
    assert o2.source.data["text"] == "Row5\nRow6"

    # 编辑第 2 框（o1）中的文字后同步回主全文并全链重流
    apply_flow_text_edit(doc, o1, "Edited3\nEdited4\n", mgr)
    assert "Edited3" in o0.source.data["text"]
    assert "Edited3" in o1.source.data["text"]
    assert "Row5" in o2.source.data["text"]


# ---------------------------------------------------------------------------
# Issue #12：多页模型、跨页撤销、持久化、双面旋转与笔记本向导
# ---------------------------------------------------------------------------
def test_multipage_cross_page_undo_safety(qapp):
    doc = Document()
    ctrl = DocumentController(doc)
    obj1 = make_static_object([Stroke.from_fast([(10, 10), (20, 10)], False)], name="Page1Obj")
    ctrl.add_object(obj1)
    ctrl.add_page()
    assert ctrl.doc.current_page_index == 1
    assert obj1 in ctrl.doc.pages[0].objects

    # 在第 2 页再添加一个对象，然后切回第 1 页再撤销，验证能切回第 2 页不抛异常
    obj2 = make_static_object([Stroke.from_fast([(30, 30), (40, 30)], False)], name="Page2Obj")
    ctrl.add_object(obj2)
    ctrl.switch_page(0)
    assert ctrl.doc.current_page_index == 0

    ctrl.undo()
    assert ctrl.doc.current_page_index == 1
    assert obj2 not in ctrl.doc.pages[1].objects

    # 继续撤销：删除第 2 页回到第 1 页；再撤销移除 obj1
    ctrl.undo()
    assert ctrl.doc.page_count == 1
    assert ctrl.doc.current_page_index == 0
    assert obj1 in ctrl.doc.pages[0].objects

    ctrl.undo()
    assert len(ctrl.doc.pages[0].objects) == 0
    ctrl.redo()
    assert len(ctrl.doc.pages[0].objects) == 1


def test_multipage_project_roundtrip_with_notebook_and_history(tmp_path: Path):
    font = _make_test_font()
    mgr = _DummyFontManager(font)
    pages, fid = build_notebook_pages(
        "\n".join(f"Line {i}" for i in range(1, 25)),
        [font.name],
        mgr,
        page_width=148.0,
        page_height=100.0,
        margin=10.0,
        nb_style="double",
        nb_line_spacing=8.0,
        top_margin=16.0,
        bottom_margin=12.0,
        font_size=4.5,
    )
    assert len(pages) >= 2
    doc = Document(pages=pages, duplex_rotate_mode=DUPLEX_EVEN)
    doc.switch_page(1)

    pfile = tmp_path / "notebook_test.wsproj"
    proj = ProjectData(document=doc)
    save_project(pfile, proj)

    loaded = load_project(pfile)
    assert loaded.document.page_count == len(pages)
    assert loaded.document.current_page_index == 1
    assert loaded.document.duplex_rotate_mode == DUPLEX_EVEN
    assert loaded.document.pages[0].page.guide["style"] == GUIDE_DOUBLE_LINES

    # 向下兼容旧版 "notebook" 存档键
    compat = PageSpec(200.0, 100.0, 10.0)
    from writerstudio.project import doc_from_data
    legacy_doc = doc_from_data({
        "page": {
            "width": 148.0, "height": 210.0, "margin": 12.0,
            "notebook": {"enabled": True, "style": "ruled", "line_spacing": 9.0},
        },
        "objects": [],
    })
    assert legacy_doc.page.guide["style"] == GUIDE_LINES
    assert legacy_doc.page.guide["line_spacing"] == pytest.approx(9.0)
    assert compat.guide is None

    regen_n = regenerate_all(loaded, mgr)
    assert regen_n == len(pages)
    assert len(collect_flow_chain(loaded.document, fid)) == len(pages)


def test_duplex_180_gcode_rotation_and_notebook_guides_not_exported():
    # 在 200x100 页面画一条非对称水平线 (10, 80) -> (40, 80)
    st = Stroke.from_fast([(10.0, 80.0), (40.0, 80.0)], False)
    o1 = make_static_object([st], name="Front")
    o2 = make_static_object([st.clone()], name="Back")
    p1 = PageData(
        page=PageSpec(200.0, 100.0, 10.0, guide={
            "style": GUIDE_LINES, "line_spacing": 8.0,
            "top_margin": 15.0, "bottom_margin": 10.0,
        }),
        objects=[o1],
    )
    p2 = PageData(page=PageSpec(200.0, 100.0, 10.0), objects=[o2])
    doc = Document(pages=[p1, p2], duplex_rotate_mode=DUPLEX_EVEN)

    cfg = GCodeConfig(page_size=(200.0, 100.0))
    res1 = generate_from_document(doc, cfg, optimize=False, page_index=0)
    res2 = generate_from_document(doc, cfg, optimize=False, page_index=1)

    # 笔记本辅助横线不进 G-code：页 1 与页 2 都只有 1 条笔画
    assert res1.stroke_count == 1
    assert res2.stroke_count == 1

    # 原对象坐标丝毫未变
    assert o2.local_strokes[0].points == [(10.0, 80.0), (40.0, 80.0)]

    # 偶数页（page_index=1）180° 旋转：页面 (10,80)->(40,80) 变为 (190,20)->(160,20)
    # 且 machine_y = page_h - page_y（100 - 80 = 20 -> 100 - 20 = 80）
    parsed1 = parse_gcode(res1.text())
    parsed2 = parse_gcode(res2.text())
    pts1 = parsed1.strokes[0].points
    pts2 = parsed2.strokes[0].points
    assert min(p[0] for p in pts1) == pytest.approx(10.0)
    assert max(p[0] for p in pts1) == pytest.approx(40.0)
    assert min(p[0] for p in pts2) == pytest.approx(160.0)
    assert max(p[0] for p in pts2) == pytest.approx(190.0)
    assert pts1[0][1] == pytest.approx(20.0)
    assert pts2[0][1] == pytest.approx(80.0)

    doc.duplex_rotate_mode = DUPLEX_ODD
    assert doc.should_rotate_page_180(0) is True
    assert doc.should_rotate_page_180(1) is False

    # 单页时即使设置为双面，也不应旋转生效
    single_doc = Document(pages=[PageData(page=PageSpec(200.0, 100.0, 10.0), objects=[o1.clone()])],
                          duplex_rotate_mode=DUPLEX_ODD)
    assert single_doc.should_rotate_page_180(0) is False
    single_doc.add_page()
    assert single_doc.should_rotate_page_180(0) is True
    assert single_doc.should_rotate_page_180(1) is False


def test_guide_styles_canvas_page_dialog_and_ai(qapp):
    doc = Document(page=PageSpec(148.0, 210.0, 12.0, guide={
        "style": GUIDE_GRID, "grid_x": 8.0, "grid_y": 12.0,
    }))
    dlg = PageSetupDialog(doc.page, PagePresetStore())
    try:
        assert dlg.guide_style_combo.currentData() == GUIDE_GRID
        assert dlg.grid_x_spin.value() == pytest.approx(8.0)
        assert dlg.grid_y_spin.value() == pytest.approx(12.0)
        assert not dlg._grid_row_widget.isHidden()
        assert dlg._lines_row_widget.isHidden()

        # 切换到双横线时显示行距/副线/上下及左右留白，隐藏网格间距
        dlg.guide_style_combo.setCurrentIndex(
            dlg.guide_style_combo.findData(GUIDE_DOUBLE_LINES)
        )
        assert dlg._grid_row_widget.isHidden()
        assert not dlg._lines_row_widget.isHidden()
        assert not dlg._margins_row_widget.isHidden()
        assert not dlg._lr_margins_row_widget.isHidden()
        assert not dlg.double_gap_spin.isHidden()
        # 默认左右留白 = 1cm (10mm)
        assert dlg.line_left_spin.value() == pytest.approx(10.0)
        assert dlg.line_right_spin.value() == pytest.approx(10.0)
        dlg.line_left_spin.setValue(0.0)
        dlg.line_right_spin.setValue(5.0)
        rg = dlg.result_guide()
        assert rg["style"] == GUIDE_DOUBLE_LINES
        assert rg["left_margin"] == pytest.approx(0.0)
        assert rg["right_margin"] == pytest.approx(5.0)

        # 切换到「无」时全部参数行隐藏
        dlg.guide_style_combo.setCurrentIndex(
            dlg.guide_style_combo.findData(GUIDE_NONE)
        )
        assert dlg._grid_row_widget.isHidden()
        assert dlg._lines_row_widget.isHidden()
        assert dlg._margins_row_widget.isHidden()
        assert dlg._lr_margins_row_widget.isHidden()
        assert dlg.result_guide()["style"] == GUIDE_NONE
    finally:
        dlg.close()

    # 离线绘制画布背景（自定义网格 / 横线 / 双横线 / 无）及验证横线可在页边距虚线框外显示
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        img = QImage(320, 420, QImage.Format_ARGB32)
        for g_cfg in (
            {"style": GUIDE_GRID, "grid_x": 7.5, "grid_y": 15.0},
            {"style": GUIDE_LINES, "line_spacing": 8.0, "top_margin": 18.0, "bottom_margin": 14.0},
            {"style": GUIDE_DOUBLE_LINES, "line_spacing": 8.0, "double_gap": 2.0},
            {"style": GUIDE_NONE},
        ):
            win.controller.set_document(
                Document(page=PageSpec(148.0, 210.0, 12.0, guide=g_cfg))
            )
            p = QPainter(img)
            win.canvas.drawBackground(p, win.canvas.sceneRect())
            p.end()

        # 验证虚线框 (margin=20) 外的左侧区域 (x=5) 当 left_margin=0 时确实画出横线
        win.controller.set_document(
            Document(page=PageSpec(100.0, 100.0, 20.0, guide={
                "style": GUIDE_LINES, "line_spacing": 10.0,
                "top_margin": 20.0, "bottom_margin": 10.0,
                "left_margin": 0.0, "right_margin": 0.0,
            }))
        )
        pimg = QImage(100, 100, QImage.Format_ARGB32)
        p = QPainter(pimg)
        win.canvas.drawBackground(p, QRectF(0, 0, 100, 100))
        p.end()
        # y=80 (top_margin=20 -> y_head=80) 处、虚线框左侧外 (x=5) 像素不再是纯白 (255, 255, 255)
        col = pimg.pixelColor(5, 80)
        assert (col.red(), col.green(), col.blue()) != (255, 255, 255)

        tools = AiTools(win)
        res = tools.tool_set_page({
            "width": 176.0, "height": 250.0, "margin": 14.0,
            "guide": {"style": GUIDE_GRID, "grid_x": 6.0, "grid_y": 9.0},
        })
        assert res["guide"]["grid_x"] == pytest.approx(6.0)
        assert res["guide"]["grid_y"] == pytest.approx(9.0)
        info = tools.tool_get_page_info({})
        assert info["guide"]["style"] == GUIDE_GRID
        assert info["guide"]["grid_x"] == pytest.approx(6.0)
        # 撤销页面设置，辅助线一并还原为之前的横线配置
        win.controller.undo()
        assert win.controller.doc.page.guide["style"] == GUIDE_LINES
    finally:
        win.close()


def test_main_window_page_bar_and_batch_export(qapp, tmp_path: Path, monkeypatch):
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        # 初始单页时底部页面栏完全隐藏
        assert win.controller.doc.page_count == 1
        assert win._page_bar.isHidden()

        entries = win.font_manager.visible_entries()
        assert entries
        fname = entries[0].name
        pages, fid = build_notebook_pages(
            "A\nB\nC\nD\nE\nF\nG\nH",
            [fname],
            win.font_manager,
            page_width=148.0,
            page_height=80.0,
            margin=10.0,
            nb_line_spacing=8.0,
            top_margin=16.0,
            bottom_margin=12.0,
            font_size=4.5,
        )
        assert len(pages) >= 2
        win.controller.replace_pages(pages, active_index=0, duplex_rotate_mode=DUPLEX_EVEN)
        qapp.processEvents()

        assert win._page_combo.count() == len(pages)
        assert win._page_combo.itemText(0) == f"1/{len(pages)}"
        assert not win._page_bar.isHidden()
        assert win._duplex_badge.parent() is win._page_bar
        assert win._duplex_badge.text() == "↻ 180°"
        assert win._duplex_badge.styleSheet() == ""
        assert win._duplex_badge.isHidden()

        win.show()
        qapp.processEvents()
        bar_rect = win._page_bar.contentsRect()
        cb_rect = win._page_combo.geometry()
        assert win._page_bar.height() >= win._page_bar.sizeHint().height()
        assert cb_rect.top() >= bar_rect.top()
        assert cb_rect.bottom() <= bar_rect.bottom()

        win._next_page()
        qapp.processEvents()
        assert win.controller.doc.current_page_index == 1
        assert not win._duplex_badge.isHidden()
        assert "此页面已被" in win._duplex_badge.toolTip()
        assert "180°" in win._duplex_badge.toolTip()

        # 验证批量导出写出多页 .gcode 文件
        monkeypatch.setattr(
            "writerstudio.ui.main_window.QFileDialog.getExistingDirectory",
            lambda *a, **k: str(tmp_path),
        )
        monkeypatch.setattr(
            "writerstudio.ui.main_window.QMessageBox.information",
            lambda *a, **k: None,
        )
        win._export_all_pages_gcode()
        exported_files = sorted(tmp_path.glob("page_*.gcode"))
        assert len(exported_files) == len(pages)

        # 验证新建页/复制页/删除页撤销
        cnt_before = win.controller.doc.page_count
        win._duplicate_page()
        assert win.controller.doc.page_count == cnt_before + 1
        win.controller.undo()
        assert win.controller.doc.page_count == cnt_before

        # 撤销多页替换回到初始单页后，底部页面栏恢复隐藏
        win.controller.undo()
        assert win.controller.doc.page_count == 1
        assert win._page_bar.isHidden()

        # 验证 compute_notebook_frame 整数行几何一致性
        x0, y0, fw, fh, n = compute_notebook_frame(148.0, 210.0, 12.0, 8.0, 18.0, 14.0)
        assert fw == pytest.approx(124.0)
        assert n == 22
        assert fh == pytest.approx(22 * 8.0)
        assert y0 == pytest.approx(210.0 - 18.0 - 8.0)
    finally:
        win.close()


def test_unified_export_dialog_and_multipage_exports(qapp, tmp_path: Path, monkeypatch):
    from writerstudio.ui.export_dialog import ExportDialog, ExportRequest, parse_page_range

    # 1. 页码范围解析
    assert parse_page_range("1, 3-5，2", 6) == [0, 1, 2, 3, 4]
    assert parse_page_range("2 ~ 4", 5) == [1, 2, 3]
    for bad in ("", "0", "6", "4-2", "1-3-4", "abc", "1,"):
        with pytest.raises(ValueError):
            parse_page_range(bad, 5)

    # 2. 单页隐藏页面范围，多页支持切换格式与校验自定义范围
    sdoc = Document()
    sdlg = ExportDialog(sdoc, initial_fmt="png")
    try:
        assert sdlg._range_row_widget.isHidden()
        assert sdlg._custom_range_widget.isHidden()
        assert not sdlg._dpi_widget.isHidden()
        sdlg.format_combo.setCurrentIndex(sdlg.format_combo.findData("dxf"))
        assert sdlg._param_box.isHidden()
    finally:
        sdlg.close()

    st = Stroke.from_fast([(10.0, 20.0), (40.0, 20.0)], False)
    mdoc = Document(
        pages=[
            PageData(page=PageSpec(148.0, 210.0, 10.0), objects=[make_static_object([st.clone()], name="P1")]),
            PageData(page=PageSpec(148.0, 210.0, 10.0), objects=[make_static_object([st.clone()], name="P2")]),
            PageData(page=PageSpec(148.0, 210.0, 10.0), objects=[make_static_object([st.clone()], name="P3")]),
        ],
        duplex_rotate_mode=DUPLEX_EVEN,
    )
    mdlg = ExportDialog(mdoc, initial_fmt="pdf")
    try:
        assert not mdlg._range_row_widget.isHidden()
        assert mdlg.selected_page_indices() == [0, 1, 2]
        assert not mdlg.merge_pdf_check.isHidden()

        mdlg.page_range_combo.setCurrentIndex(mdlg.page_range_combo.findData("custom"))
        assert not mdlg._custom_range_widget.isHidden()
        mdlg.page_range_edit.setText("1, 3")
        assert mdlg.selected_page_indices() == [0, 2]
        assert mdlg._ok_btn.isEnabled()

        mdlg.page_range_edit.setText("9-10")
        assert not mdlg._ok_btn.isEnabled()
        assert not mdlg._range_err_label.isHidden()
    finally:
        mdlg.close()

    # 3. 文件菜单已收拢为单个「导出为…」，端到端支持合并多页 PDF 与自定义页码范围批量导出
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.set_document(mdoc)
        file_menu_acts = [a for m in win.menuBar().actions() if m.menu() is not None
                          for a in m.menu().actions()]
        file_menu = win.menuBar().actions()[0].menu()
        export_acts = [a for a in file_menu.actions() if "导出" in a.text()]
        assert [a.text() for a in export_acts] == ["导出为…"]
        assert len(file_menu_acts) > 0

        monkeypatch.setattr("writerstudio.ui.main_window.QMessageBox.information", lambda *a, **k: None)

        # 导出选中页 1, 3 为合并 PDF
        pdf_out = tmp_path / "sel_1_3.pdf"
        monkeypatch.setattr("writerstudio.ui.main_window.QFileDialog.getSaveFileName",
                            lambda *a, **k: (str(pdf_out), ""))
        win._execute_export(ExportRequest(fmt="pdf", page_indices=[0, 2], merge_pdf=True))
        raw_pdf = pdf_out.read_bytes()
        assert b"/Count 2" in raw_pdf

        # 按指定页码范围 [1, 2] 批量导出 PNG 与 G-code
        dir_gcode = tmp_path / "gcodes"
        dir_gcode.mkdir()
        monkeypatch.setattr("writerstudio.ui.main_window.QFileDialog.getExistingDirectory",
                            lambda *a, **k: str(dir_gcode))
        win._execute_export(ExportRequest(fmt="gcode", page_indices=[1, 2], duplex_mode="follow"))
        assert sorted(p.name for p in dir_gcode.glob("*.gcode")) == ["page_002.gcode", "page_003.gcode"]

        dir_png = tmp_path / "pngs"
        dir_png.mkdir()
        monkeypatch.setattr("writerstudio.ui.main_window.QFileDialog.getExistingDirectory",
                            lambda *a, **k: str(dir_png))
        win._execute_export(ExportRequest(fmt="png", page_indices=[0, 2], dpi=120, stroke_width_mm=0.5))
        assert sorted(p.name for p in dir_png.glob("*.png")) == ["page_001.png", "page_003.png"]
    finally:
        win.close()


def test_page_setup_duplex_and_no_empty_gap(qapp, monkeypatch):
    from PySide6.QtWidgets import QWidget
    from writerstudio.ui.export_dialog import ExportDialog

    # 1. PageSetupDialog 切换辅助线样式时高度紧贴内容、不留多余空白
    dlg = PageSetupDialog(
        PageSpec(148.0, 210.0, 12.0),
        PagePresetStore(),
        duplex_mode=DUPLEX_EVEN,
    )
    try:
        assert dlg.result_duplex_mode() == DUPLEX_EVEN
        dlg.show()
        qapp.processEvents()
        for style in (GUIDE_LINES, GUIDE_DOUBLE_LINES, GUIDE_GRID, GUIDE_NONE, GUIDE_LINES, GUIDE_GRID):
            dlg.guide_style_combo.setCurrentIndex(dlg.guide_style_combo.findData(style))
            qapp.processEvents()
            vis_bottom = max(
                (w.geometry().bottom() for w in dlg._guide_box.children()
                 if isinstance(w, QWidget) and w.isVisible()),
                default=0,
            )
            assert abs(dlg.height() - dlg.sizeHint().height()) <= 2
            assert dlg._guide_box.height() - vis_bottom <= 24
    finally:
        dlg.close()

    # 2. ExportDialog 切换格式及页码范围时高度紧贴内容、不留多余空白
    mdoc = Document(pages=[PageData(), PageData()])
    edlg = ExportDialog(mdoc)
    try:
        edlg.show()
        qapp.processEvents()
        for fmt in ("gcode", "png", "svg", "pdf", "dxf", "gcode"):
            edlg.format_combo.setCurrentIndex(edlg.format_combo.findData(fmt))
            qapp.processEvents()
            assert abs(edlg.height() - edlg.sizeHint().height()) <= 2
            if edlg._param_box.isVisible():
                vis_b = max(
                    (w.geometry().bottom() for w in edlg._param_box.children()
                     if isinstance(w, QWidget) and w.isVisible()),
                    default=0,
                )
                assert edlg._param_box.height() - vis_b <= 24
        edlg.page_range_combo.setCurrentIndex(edlg.page_range_combo.findData("custom"))
        qapp.processEvents()
        assert abs(edlg.height() - edlg.sizeHint().height()) <= 2
        edlg.page_range_combo.setCurrentIndex(edlg.page_range_combo.findData("all"))
        qapp.processEvents()
        assert abs(edlg.height() - edlg.sizeHint().height()) <= 2
    finally:
        edlg.close()

    # 3. MainWindow 页面设置确认可修改多页书写模式并更新底部提示徽章（支持单步撤销）
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.set_document(Document(pages=[PageData(), PageData()]))
        orig_w = win.controller.doc.page.width
        assert not hasattr(win, "_duplex_combo")
        assert win._duplex_badge.isHidden()

        def _accept_even(self):
            idx = self.duplex_combo.findData(DUPLEX_EVEN)
            self.duplex_combo.setCurrentIndex(idx)
            self.width_spin.setValue(176.0)
            return PageSetupDialog.Accepted

        monkeypatch.setattr(PageSetupDialog, "exec", _accept_even)
        win._page_setup()
        qapp.processEvents()
        assert win.controller.doc.duplex_rotate_mode == DUPLEX_EVEN
        assert win.controller.doc.page.width == pytest.approx(176.0)

        win._next_page()
        qapp.processEvents()
        assert not win._duplex_badge.isHidden()

        # 在第 2 页上单步撤销页面设置改动（多页书写与第 1 页尺寸一并还原）
        win.controller.undo()
        qapp.processEvents()
        assert win.controller.doc.duplex_rotate_mode == DUPLEX_NONE
        assert win.controller.doc.pages[0].page.width == pytest.approx(orig_w)
        assert win._duplex_badge.isHidden()
    finally:
        win.close()


def test_text_dialog_advanced_options_and_empty_preview(qapp):
    fm = FontManager()
    entries = fm.visible_entries()
    assert len(entries) >= 1
    f1 = entries[0].name
    f2 = entries[1].name if len(entries) >= 2 else entries[0].name

    # 1. 空文本隐藏左下角「（无内容）」提示；输入文本后恢复显示
    empty_spec = TextSpec(text="", font_names=[f1])
    dlg = TextEditDialog(empty_spec, fm)
    try:
        assert not hasattr(dlg, "fallback_combo")
        assert dlg.preview_label.text() == ""
        assert dlg.preview_label.isHidden()
        assert dlg._random_params_box.isHidden()
        assert "×" not in dlg.chain_list.item(0).text()

        dlg.text_edit.setPlainText("Hello")
        qapp.processEvents()
        assert not dlg.preview_label.isHidden()
        assert "字体使用" in dlg.preview_label.text()

        # 2. 勾选随机混用字体：展开权重/种子两行并在列表显示权重
        dlg.random_check.setChecked(True)
        qapp.processEvents()
        assert not dlg._random_params_box.isHidden()
        assert "×1" in dlg.chain_list.item(0).text()
        dlg.weight_spin.setValue(2.5)
        assert dlg.result_spec().font_weights[f1] == pytest.approx(2.5)
        assert "×2.5" in dlg.chain_list.item(0).text()

        # 3. 指定字符字体不跨 Tab 读取，直接在输入框 + 独立下拉添加、回填、删除
        dlg.ov_chars_edit.setText("±×")
        fidx = dlg.ov_font_combo.findData(f2)
        dlg.ov_font_combo.setCurrentIndex(max(0, fidx))
        dlg.ov_scale_spin.setValue(1.2)
        dlg.ov_add_btn.click()
        qapp.processEvents()
        ov = dlg.result_spec().char_overrides
        assert set(ov.keys()) == {"±", "×"}
        assert ov["±"]["font"] == f2
        assert ov["±"]["scale"] == pytest.approx(1.2)
        assert dlg.ov_chars_edit.text() == ""

        dlg.ov_list.setCurrentRow(0)
        assert dlg.ov_chars_edit.text() in ("±", "×")
        assert dlg.ov_del_btn.isEnabled()
        dlg.ov_del_btn.click()
        assert len(dlg.result_spec().char_overrides) == 1
    finally:
        dlg.close()

    # 4. 向后兼容旧工程 fallback_font：加载时自动并入字体列表末尾且权重为 0（不参与随机）
    if f1 != f2:
        legacy_spec = TextSpec(text="AB", font_names=[f1], random_fonts=True, fallback_font=f2)
        ldlg = TextEditDialog(legacy_spec, fm)
        try:
            out = ldlg.result_spec()
            assert out.fallback_font == ""
            assert out.font_names == [f1, f2]
            assert out.font_weights[f2] == pytest.approx(0.0)
        finally:
            ldlg.close()


def test_red_plus_continue_style_sync_and_auto_prune_empty_tail(qapp):
    from PySide6.QtCore import QPointF

    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        # 1. 插入菜单与面板/弹窗精简检查
        insert_menu = win.menuBar().actions()[2].menu()
        insert_texts = [a.text() for a in insert_menu.actions() if a.text()]
        assert "笔记本长文排版…" not in insert_texts
        assert "添加串联接力文本框" not in insert_texts
        assert not hasattr(win.text_props, "flow_id_edit")
        assert not hasattr(win.text_props, "flow_idx_spin")

        entries = win.font_manager.visible_entries()
        assert entries
        fname = entries[0].name
        dlg = TextEditDialog(TextSpec(text="A", font_names=[fname]), win.font_manager)
        try:
            assert not hasattr(dlg, "flow_id_edit")
            assert not hasattr(dlg, "flow_idx_spin")
        finally:
            dlg.close()

        # 2. 构造两页可溢出定高文本框（第 1 页行高不够，溢出至第 2 页）
        full_txt = "\n".join(f"Line {i}" for i in range(1, 10))
        sp = TextSpec(
            text=full_txt,
            font_names=[fname],
            size=4.0,
            fixed_line_height=8.0,
            frame_width=60.0,
            frame_height=32.0,
        )
        obj1 = make_text_object(sp, win.font_manager)
        win.controller.add_object(obj1)
        win.canvas.sync_scene()
        qapp.processEvents()

        assert obj1.meta.get("has_overflow") is True
        item1 = win.canvas._items[obj1.id]
        anchor = item1._overflow_btn_anchor_local()
        assert anchor is not None
        # 验证红 '+' 按钮外侧命中点精准有效，文本框中央不误命中
        px = item1._scene_per_px()
        assert item1._hit_overflow_btn(QPointF(anchor.x() + 12.0 * px, anchor.y() + 8.0 * px))
        assert not item1._hit_overflow_btn(QPointF(10.0, 0.0))

        # 3. 模拟点击红 '+'：自动建第 2 页、自动翻页并把溢出文本接过去
        win._continue_overflow_text(obj1, same_page=False)
        qapp.processEvents()
        assert win.controller.doc.page_count == 2
        assert win.controller.doc.current_page_index == 1
        fid = str(obj1.source.data.get("flow_id") or "")
        assert fid
        chain = collect_flow_chain(win.controller.doc, fid)
        assert len(chain) == 2
        obj2 = chain[1]
        assert str(obj2.source.data.get("text") or "").strip() != ""
        assert obj2.transform == obj1.transform

        # Shift+点击红 '+' 语义（same_page=True）：支持在当前页同页分栏续写
        win.controller.switch_page(0)
        qapp.processEvents()
        col_before = win.controller.doc.page_count
        win._continue_overflow_text(obj1, same_page=True)
        qapp.processEvents()
        assert win.controller.doc.page_count == col_before
        assert win.controller.doc.current_page_index == 0
        # 撤销刚才的同页续写框，恢复为纯粹的两页 2 框测试态
        win.controller.undo()
        qapp.processEvents()
        assert len(collect_flow_chain(win.controller.doc, fid)) == 2

        # 4. 选中第 1 页框改字号/行距，第 2 页接力框样式同步联动
        win.canvas.select_object(obj1)
        qapp.processEvents()
        win.text_props.size_spin.setValue(5.5)
        qapp.processEvents()
        assert obj2.source.data["size"] == pytest.approx(5.5)

        # 5. 增大框高使全部文字在第 1 页装下 -> 第 2 页接力框变空 -> 第 2 页空白页自动清理（单步可撤销）
        win.text_props.fh_spin.setValue(120.0)
        qapp.processEvents()
        assert win.controller.doc.page_count == 1
        assert obj1.meta.get("has_overflow") is False

        win.controller.undo()
        qapp.processEvents()
        assert win.controller.doc.page_count == 2
        assert len(collect_flow_chain(win.controller.doc, fid)) == 2

        # 6. 若第 2 页还有其他对象，即使接力框被清空，也绝不误删第 2 页
        extra = make_static_object([Stroke.from_fast([(10.0, 10.0), (20.0, 10.0)], False)], name="Keep")
        win.controller.switch_page(1)
        win.controller.add_object(extra)
        win.controller.switch_page(0)
        win.canvas.select_object(obj1)
        qapp.processEvents()
        win.text_props.fh_spin.setValue(120.0)
        qapp.processEvents()
        assert win.controller.doc.page_count == 2
        assert extra in win.controller.doc.pages[1].objects
    finally:
        win.close()


def test_blast_radius_flow_clone_delete_and_reload_undo(qapp, tmp_path: Path):
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        entries = win.font_manager.visible_entries()
        assert entries
        fname = entries[0].name
        full_txt = "\n".join(f"Line {i}" for i in range(1, 10))
        sp = TextSpec(
            text=full_txt,
            font_names=[fname],
            size=4.0,
            fixed_line_height=8.0,
            frame_width=60.0,
            frame_height=32.0,
        )
        obj1 = make_text_object(sp, win.font_manager)
        win.controller.add_object(obj1)
        win._continue_overflow_text(obj1, same_page=False)
        qapp.processEvents()
        fid = str(obj1.source.data["flow_id"])
        assert len(collect_flow_chain(win.controller.doc, fid)) == 2
        assert obj1.meta.get("has_overflow") is False

        # 1. 复制串联框 & 复制页面：副本应剥离 flow_id，且链首副本截断为自身切片
        win.controller.switch_page(0)
        win.canvas.select_object(obj1)
        win._duplicate_selected()
        qapp.processEvents()
        assert len(collect_flow_chain(win.controller.doc, fid)) == 2
        dup_obj = win.controller.doc.pages[0].objects[-1]
        assert dup_obj is not obj1
        assert dup_obj.source.data.get("flow_id") == ""
        assert "Line 9" not in str(dup_obj.source.data.get("text") or "")
        win.controller.undo()
        qapp.processEvents()

        win.controller.switch_page(1)
        win._duplicate_page()
        qapp.processEvents()
        assert win.controller.doc.page_count == 3
        assert len(collect_flow_chain(win.controller.doc, fid)) == 2
        win.controller.undo()
        qapp.processEvents()
        assert win.controller.doc.page_count == 2

        # 2. Delete 删掉第 2 页接力框：第 1 框立刻恢复 has_overflow=True，单步撤销恢复
        win.controller.switch_page(1)
        obj2 = win.controller.doc.pages[1].objects[0]
        win.canvas.select_object(obj2)
        win._delete_selected()
        qapp.processEvents()
        assert obj1.meta.get("has_overflow") is True
        win.controller.undo()
        qapp.processEvents()
        assert obj1.meta.get("has_overflow") is False

        # 3. 删除第 2 页：第 1 框同样恢复 has_overflow=True，单步撤销恢复第 2 页
        win.controller.switch_page(1)
        win._delete_page()
        qapp.processEvents()
        assert win.controller.doc.page_count == 1
        assert obj1.meta.get("has_overflow") is True
        win.controller.undo()
        qapp.processEvents()
        assert win.controller.doc.page_count == 2
        assert obj1.meta.get("has_overflow") is False

        # 4. 保存多页工程含历史 -> 重新打开 -> undo/redo 后恢复精确 flow_slice 与 has_overflow
        pfile = tmp_path / "reload_undo.wsproj"
        proj = ProjectData(
            document=win.controller.doc,
            history=win.controller.saved_history(),
            history_pool=win.controller.saved_history_pool(),
        )
        save_project(pfile, proj)
        loaded = load_project(pfile)
        regenerate_all(loaded, win.font_manager)
        win.controller.set_document(loaded.document)
        win.controller.rebuild_history(loaded.history, loaded.history_pool)
        qapp.processEvents()
        win.controller.undo()
        qapp.processEvents()
        win.controller.redo()
        qapp.processEvents()
        p0_o = win.controller.doc.pages[0].objects[0]
        p1_o = win.controller.doc.pages[1].objects[0]
        assert p0_o.meta.get("has_overflow") is False
        assert isinstance(p1_o.meta.get("flow_slice"), (tuple, list))
        apply_flow_text_edit(win.controller.doc, p1_o, "Line 5 edited\nLine 6", win.font_manager)
        assert "Line 5 edited" in str(p0_o.source.data["text"])
        assert str(p0_o.source.data["text"]).count("Line 1") == 1
    finally:
        win.close()


def test_guide_line_width_and_color_issue_15(qapp, tmp_path: Path):
    # 1. 数据规范化与默认判断（仅改粗细或颜色也必须判定为非默认，避免存盘丢失）
    g_short = normalized_guide({"style": GUIDE_GRID, "line_width": 9.9, "color": "#F0a"})
    assert g_short["line_width"] == pytest.approx(6.0)
    assert g_short["color"] == "#ff00aa"
    assert not is_default_guide(g_short)

    g_low = normalized_guide({"style": GUIDE_GRID, "line_width": 0.1, "color": "not-a-color"})
    assert g_low["line_width"] == pytest.approx(0.5)
    assert g_low["color"] == ""
    assert not is_default_guide(g_low)

    assert is_default_guide({"style": GUIDE_GRID, "grid_x": 10.0, "grid_y": 10.0})
    assert not is_default_guide({"style": GUIDE_GRID, "grid_x": 10.0, "grid_y": 10.0, "color": "#224466"})
    assert not is_default_guide({
        "style": GUIDE_GRID, "grid_x": 10.0, "grid_y": 10.0,
        "line_width": DEFAULT_GUIDE_LINE_WIDTH + 0.8,
    })

    # 仅修改颜色的默认网格也必须通过 .wsproj 持久化往返
    pfile = tmp_path / "guide_style.wsproj"
    doc = Document(page=PageSpec(148.0, 210.0, 12.0, guide={
        "style": GUIDE_GRID, "grid_x": 10.0, "grid_y": 10.0,
        "line_width": 2.4, "color": "#1155aa",
    }))
    save_project(pfile, ProjectData(document=doc))
    loaded = load_project(pfile)
    lg = loaded.document.page.guide
    assert lg is not None
    assert lg["line_width"] == pytest.approx(2.4)
    assert lg["color"] == "#1155aa"

    # 2. PageSetupDialog 读写粗细与颜色、重置按钮、切至「无」自动隐藏
    dlg = PageSetupDialog(doc.page, PagePresetStore())
    try:
        assert not dlg._appearance_row_widget.isHidden()
        assert dlg.guide_width_spin.value() == pytest.approx(2.4)
        assert dlg.guide_color_btn.text() == "#1155aa"
        assert dlg.guide_color_reset_btn.isEnabled()

        dlg.guide_width_spin.setValue(3.2)
        dlg.set_guide_color("#CC3300")
        rg = dlg.result_guide()
        assert rg["line_width"] == pytest.approx(3.2)
        assert rg["color"] == "#cc3300"

        dlg.guide_color_reset_btn.click()
        assert dlg.result_guide()["color"] == ""
        assert not dlg.guide_color_reset_btn.isEnabled()

        dlg.guide_style_combo.setCurrentIndex(dlg.guide_style_combo.findData(GUIDE_NONE))
        assert dlg._appearance_row_widget.isHidden()
    finally:
        dlg.close()

    # 3. 画布离屏绘制验证：自定义颜色生效、线宽加粗生效、仅改 guide 时缓存键更新
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.set_document(Document(page=PageSpec(100.0, 100.0, 0.0, guide={
            "style": GUIDE_LINES, "line_spacing": 20.0,
            "top_margin": 50.0, "bottom_margin": 40.0,
            "left_margin": 0.0, "right_margin": 0.0,
            "line_width": 1.0, "color": "#ff0000",
        })))
        key_thin = win.canvas._bg_page_key
        img_thin = QImage(100, 100, QImage.Format_ARGB32)
        p = QPainter(img_thin)
        win.canvas.drawBackground(p, QRectF(0, 0, 100, 100))
        p.end()
        col = img_thin.pixelColor(50, 50)
        assert col.red() > col.blue() + 100 and col.red() > col.green() + 100
        non_white_thin = sum(
            1 for y in range(44, 57)
            if img_thin.pixelColor(50, y).rgb() != 0xFFFFFFFF
        )

        # 仅改线宽与颜色（尺寸/边距完全不变）-> 背景缓存键必须更新
        old_page = win.controller.doc.page.clone()
        new_page = PageSpec(100.0, 100.0, 0.0, guide={
            "style": GUIDE_LINES, "line_spacing": 20.0,
            "top_margin": 50.0, "bottom_margin": 40.0,
            "left_margin": 0.0, "right_margin": 0.0,
            "line_width": 4.0, "color": "#ff0000",
        })
        win.controller.set_page(old_page, new_page)
        assert win.canvas._bg_page_key != key_thin
        img_thick = QImage(100, 100, QImage.Format_ARGB32)
        p = QPainter(img_thick)
        win.canvas.drawBackground(p, QRectF(0, 0, 100, 100))
        p.end()
        non_white_thick = sum(
            1 for y in range(44, 57)
            if img_thick.pixelColor(50, y).rgb() != 0xFFFFFFFF
        )
        assert non_white_thick > non_white_thin

        # 网格自定义颜色验证（x=20 为垂直网格线）
        win.controller.set_document(Document(page=PageSpec(100.0, 100.0, 0.0, guide={
            "style": GUIDE_GRID, "grid_x": 20.0, "grid_y": 20.0,
            "line_width": 2.0, "color": "#ff0000",
        })))
        img_grid = QImage(100, 100, QImage.Format_ARGB32)
        p = QPainter(img_grid)
        win.canvas.drawBackground(p, QRectF(0, 0, 100, 100))
        p.end()
        gcol = img_grid.pixelColor(20, 50)
        assert gcol.red() > gcol.blue() + 50 and gcol.red() > gcol.green() + 50

        # 4. AI 工具往返验证
        tools = AiTools(win)
        res = tools.tool_set_page({
            "guide": {
                "style": GUIDE_GRID, "grid_x": 10.0, "grid_y": 10.0,
                "line_width": 2.6, "color": "#0088cc",
            }
        })
        assert res["guide"]["line_width"] == pytest.approx(2.6)
        assert res["guide"]["color"] == "#0088cc"
        info = tools.tool_get_page_info({})
        assert info["guide"]["line_width"] == pytest.approx(2.6)
        assert info["guide"]["color"] == "#0088cc"
    finally:
        win.close()


def test_duplex_rotate_180_with_start_point_issue_17(qapp):
    """Issue #17：双面奇数页 180° 旋转配合非空 start_point 导出与预览不再抛 TypeError。"""
    import re
    from writerstudio.machine.config import GCodeConfig
    from writerstudio.machine.gcode_gen import generate_from_document
    from writerstudio.machine.start_point import MODE_REGISTERED, StartPoint
    from writerstudio.ui.main_window import MainWindow
    from writerstudio.settings import Settings, _MemoryBackend

    stroke_obj = make_static_object(
        [Stroke([(10.0, 20.0), (30.0, 20.0)])],
        name="s1",
    )
    doc = Document(
        pages=[
            PageData(page=PageSpec(121.0, 168.0, 0.0), objects=[stroke_obj]),
            PageData(page=PageSpec(121.0, 168.0, 0.0), objects=[make_static_object([Stroke([(5.0, 5.0), (15.0, 5.0)])], name="s2")]),
        ],
        current_page_index=0,
        duplex_rotate_mode=DUPLEX_ODD,
    )
    cfg = GCodeConfig(swap_xy=False, invert_x=False, invert_y=False)
    # 旋转 180° 后笔画 (10,20)->(30,20) 转到 (111,148)->(91,148)（机器坐标 (111,20)->(91,20)），
    # 台面起点 start_point=(10,20) 不随笔画翻转，保持在机器坐标 (10,148)
    res = generate_from_document(doc, cfg, start_point=(10.0, 20.0), rotate_180=True, page_index=0)
    g0_coords = [
        (float(m.group(1)), float(m.group(2)))
        for ln in res.lines
        if (m := re.match(r"^G0\s+X([+-]?\d+(?:\.\d+)?)\s+Y([+-]?\d+(?:\.\d+)?)", ln))
    ]
    g1_coords = [
        (float(m.group(1)), float(m.group(2)))
        for ln in res.lines
        if (m := re.match(r"^G1\s+X([+-]?\d+(?:\.\d+)?)\s+Y([+-]?\d+(?:\.\d+)?)", ln))
    ]
    assert g0_coords
    assert g1_coords
    assert g0_coords[0] == pytest.approx((10.0, 148.0), abs=1e-2)
    assert all(90.0 <= x <= 112.0 and 19.0 <= y <= 21.0 for x, y in g1_coords)
    assert "G90 G0 X10 Y148" in res.lines

    # 验证 MainWindow._build_gcode 配合注册起点同样不报错且输出对齐
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.set_document(doc)
        win.machine_panel.start_point = StartPoint(
            mode=MODE_REGISTERED, point=(-50.0, 10.0), pen_marker=(0.0, 0.0)
        )
        res_ui = win._build_gcode(optimize=True)
        assert len(res_ui.lines) > 5
    finally:
        win.close()


def test_rotate_page_preserves_and_rotates_guide_issue_18(qapp, tmp_path):
    """Issue #18：旋转页面方向后保留并同步旋转辅助线，撤销可还原且像素方向正确。"""
    from writerstudio.core.document import ROTATE_180, ROTATE_CCW, ROTATE_CW, rotated_guide
    from writerstudio.project import ProjectData, load_project, save_project
    from writerstudio.ui.main_window import MainWindow
    from writerstudio.ui.page_dialog import PageSetupDialog
    from writerstudio.page_presets import PagePresetStore
    from writerstudio.settings import Settings, _MemoryBackend

    # 1. 纯模型旋转逻辑：四次 CW 归零、CCW/180 角度正确、默认对称网格保持 None
    assert rotated_guide(None, ROTATE_CW) is None
    assert rotated_guide({"style": GUIDE_GRID, "grid_x": 10.0, "grid_y": 10.0}, ROTATE_CW) is None
    g_none = rotated_guide({"style": GUIDE_NONE}, ROTATE_CW)
    assert g_none is not None and g_none["style"] == GUIDE_NONE and g_none["rotation"] == 0

    g0 = {
        "style": GUIDE_LINES, "line_spacing": 8.4,
        "top_margin": 5.0, "bottom_margin": 80.0,
        "left_margin": 0.0, "right_margin": 0.0,
        "line_width": 2.0, "color": "#ff0000",
    }
    p = PageSpec(100.0, 120.0, 0.0, guide=g0)
    p1 = p.rotated(ROTATE_CW)
    assert (p1.width, p1.height) == (120.0, 100.0)
    assert p1.guide["rotation"] == 90
    assert p1.guide["color"] == "#ff0000" and p1.guide["line_width"] == pytest.approx(2.0)
    p2 = p1.rotated(ROTATE_180)
    assert p2.guide["rotation"] == 270
    p3 = p2.rotated(ROTATE_CCW)
    assert p3.guide["rotation"] == 180
    p4 = p3.rotated(ROTATE_180)
    assert p4.guide["rotation"] == 0 and (p4.width, p4.height) == (100.0, 120.0)

    # 2. .wsproj 持久化往返（仅旋转角非零的默认网格也不能丢）
    proj_file = tmp_path / "rotated_guide.wsproj"
    save_project(proj_file, ProjectData(document=Document(page=p1)))
    loaded = load_project(proj_file)
    assert loaded.document.page.guide["rotation"] == 90
    assert loaded.document.page.guide["style"] == GUIDE_LINES

    # 3. MainWindow 旋转、撤销、对话框联动与离屏像素方向校验
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.set_document(Document(page=PageSpec(100.0, 100.0, 0.0, guide={
            "style": GUIDE_LINES, "line_spacing": 10.0,
            "top_margin": 5.0, "bottom_margin": 75.0,
            "left_margin": 0.0, "right_margin": 0.0,
            "line_width": 2.0, "color": "#ff0000",
        })))

        def _count_red(img: QImage, x0: int, x1: int, y0: int, y1: int) -> int:
            cnt = 0
            for y in range(y0, y1):
                for x in range(x0, x1):
                    c = img.pixelColor(x, y)
                    if c.red() > c.blue() + 60 and c.red() > c.green() + 60:
                        cnt += 1
            return cnt

        # 0°：横线集中在页面上半部 (y 属于 [50, 100))
        img0 = QImage(100, 100, QImage.Format_ARGB32)
        pa = QPainter(img0)
        win.canvas.drawBackground(pa, QRectF(0, 0, 100, 100))
        pa.end()
        assert _count_red(img0, 0, 100, 50, 100) > 200
        assert _count_red(img0, 0, 100, 0, 50) == 0

        # 顺时针 90°：线条随页面转到右半部 (x 属于 [50, 100))
        win._rotate_page(ROTATE_CW)
        assert win.controller.doc.page.guide["rotation"] == 90
        img90 = QImage(100, 100, QImage.Format_ARGB32)
        pa = QPainter(img90)
        win.canvas.drawBackground(pa, QRectF(0, 0, 100, 100))
        pa.end()
        assert _count_red(img90, 50, 100, 0, 100) > 200
        assert _count_red(img90, 0, 50, 0, 100) == 0

        # 撤销应完整还原 0° 辅助线
        win.controller.undo_stack.undo()
        assert (win.controller.doc.page.guide or {}).get("rotation", 0) == 0
        assert win.controller.doc.page.guide["style"] == GUIDE_LINES
        assert win.controller.doc.page.guide["color"] == "#ff0000"

        # PageSetupDialog 内点击旋转应保留新角度，切换样式时归零
        dlg = PageSetupDialog(win.controller.doc.page, PagePresetStore(), on_rotate=win._rotate_page)
        try:
            dlg._rotate(ROTATE_CW)
            assert dlg.result_guide()["rotation"] == 90
            dlg.guide_style_combo.setCurrentIndex(dlg.guide_style_combo.findData(GUIDE_DOUBLE_LINES))
            assert dlg.result_guide()["rotation"] == 0
        finally:
            dlg.close()
    finally:
        win.close()
