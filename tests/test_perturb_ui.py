"""P3 UI 冒烟测试：扰动面板、预设、重摇、应用到对象。"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from writerstudio.fonts.builder import TextSpec  # noqa: E402
from writerstudio.perturb.params import PerturbParams  # noqa: E402
from writerstudio.ui.main_window import MainWindow  # noqa: E402
from writerstudio.ui.perturb_panel import PerturbPanel  # noqa: E402
from writerstudio.ui.text_dialog import TextEditDialog  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def test_panel_loads_and_reports_params(qapp):
    p = PerturbParams.natural(11.0)
    panel = PerturbPanel(p, size_hint=11.0)
    out = panel.params()
    assert out.enabled
    assert out.sine_amplitude == pytest.approx(p.sine_amplitude)
    assert panel.preset_combo.currentText() == "自然"


def test_panel_preset_applies(qapp):
    panel = PerturbPanel(PerturbParams(), size_hint=10.0)
    panel.preset_combo.setCurrentText("强烈")
    out = panel.params()
    assert out.enabled
    assert out.size_sigma == pytest.approx(PerturbParams.strong(10.0).size_sigma)
    panel.preset_combo.setCurrentText("关闭")
    assert not panel.params().enabled


def test_panel_reseed_changes_seed_keeps_params(qapp):
    p = PerturbParams.natural(10.0)
    panel = PerturbPanel(p, size_hint=10.0)
    old_seed = panel.params().seed
    amp = panel.params().sine_amplitude
    panel._on_reseed()
    assert panel.params().seed != old_seed
    assert panel.params().sine_amplitude == pytest.approx(amp)


def test_panel_manual_edit_marks_custom(qapp):
    panel = PerturbPanel(PerturbParams.natural(10.0), size_hint=10.0)
    panel.enable_check.setChecked(True)
    panel._spin["char_x_sigma"].setValue(9.99)
    assert panel.preset_combo.currentText() == "自定义"
    assert panel.params().char_x_sigma == pytest.approx(9.99)


def test_text_dialog_has_perturb_tab(qapp):
    win = MainWindow()
    dlg = TextEditDialog(TextSpec(text="AB", font_names=["futural"]),
                         win.font_manager)
    assert dlg.tabs.count() == 4
    assert dlg.tabs.tabText(0) == "内容"
    assert dlg.tabs.tabText(1) == "字体"
    assert dlg.tabs.tabText(2) == "排版"
    assert dlg.tabs.tabText(3) == "手写扰动"
    # 切到扰动页、启用并设参数，结果 spec 应携带
    dlg.tabs.setCurrentWidget(dlg.perturb_panel)
    dlg.perturb_panel.enable_check.setChecked(True)
    dlg.perturb_panel._spin["size_sigma"].setValue(0.05)
    out = dlg.result_spec()
    assert out.perturb.enabled
    assert out.perturb.size_sigma == pytest.approx(0.05)
    dlg.close()
    win.close()


def test_main_window_reseed_and_clear(qapp, monkeypatch):
    win = MainWindow()

    def fake_exec(self):
        self.text_edit.setPlainText("ABCD ABCD")
        return TextEditDialog.Accepted

    monkeypatch.setattr(TextEditDialog, "exec", fake_exec)
    win._new_text()
    obj = win.controller.doc.objects[-1]

    # 给它加扰动
    win.canvas.select_object(obj)
    win._reseed_selected()
    spec = TextSpec.from_data(obj.source.data)
    assert spec.perturb.enabled
    seed1 = spec.perturb.seed
    strokes1 = [s.points for s in obj.local_strokes]

    # 重摇换种子
    win._reseed_selected()
    spec2 = TextSpec.from_data(obj.source.data)
    assert spec2.perturb.seed != seed1
    assert [s.points for s in obj.local_strokes] != strokes1

    # 清除扰动
    win._clear_perturb()
    spec3 = TextSpec.from_data(obj.source.data)
    assert not spec3.perturb.enabled
    win.close()


def test_main_window_global_panel_applies_live(qapp, monkeypatch):
    win = MainWindow()

    def fake_exec(self):
        self.text_edit.setPlainText("Live 实时")
        return TextEditDialog.Accepted

    monkeypatch.setattr(TextEditDialog, "exec", fake_exec)
    win._new_text()
    obj = win.controller.doc.objects[-1]
    win.canvas.select_object(obj)
    plain = [s.points for s in obj.local_strokes]

    # 全局面板启用并改参数，应实时应用到选中对象
    win.global_perturb.enable_check.setChecked(True)
    win.global_perturb.preset_combo.setCurrentText("自然")
    assert [s.points for s in obj.local_strokes] != plain
    spec = TextSpec.from_data(obj.source.data)
    assert spec.perturb.enabled
    win.close()


def test_panel_drops_hand_drawn_preset_and_line_preset_independent(qapp):
    """面板顶层不再出现「手绘线条」预设；线条档位可独立切换且不覆盖文字参数。"""
    panel = PerturbPanel(PerturbParams(), size_hint=5.0, mode="all")
    items = [panel.preset_combo.itemData(i)
             for i in range(panel.preset_combo.count())]
    assert "手绘线条" not in items
    assert items == ["关闭", "轻微", "自然", "强烈", "自定义"]

    # 先选整体「自然」：文字与线条同步为自然
    panel.preset_combo.setCurrentText("自然")
    assert panel.line_preset_combo.currentData() == "自然"
    p1 = panel.params()
    assert p1.line_wobble == pytest.approx(0.35)
    assert p1.char_rot_sigma == pytest.approx(PerturbParams.natural(5.0).char_rot_sigma)

    # 独立将线条切为「关闭（直尺）」：表格线归零，文字参数丝毫不变
    idx_off = panel.line_preset_combo.findData("关闭")
    panel.line_preset_combo.setCurrentIndex(idx_off)
    p2 = panel.params()
    assert p2.enabled
    assert p2.line_wobble == pytest.approx(0.0)
    assert p2.line_tremor == pytest.approx(0.0)
    assert p2.char_rot_sigma == pytest.approx(p1.char_rot_sigma)
    assert p2.size_sigma == pytest.approx(p1.size_sigma)
    assert p2.char_x_sigma == pytest.approx(p1.char_x_sigma)

    # 在整体关闭状态下直接选线条「自然」：自动启用总开关，仅线条手绘、文字保持 0
    panel.preset_combo.setCurrentText("关闭")
    assert not panel.params().enabled
    idx_nat = panel.line_preset_combo.findData("自然")
    panel.line_preset_combo.setCurrentIndex(idx_nat)
    p3 = panel.params()
    assert p3.enabled
    assert p3.line_wobble == pytest.approx(0.35)
    assert p3.size_sigma == pytest.approx(0.0)
    assert p3.char_rot_sigma == pytest.approx(0.0)


def test_main_window_global_panel_switches_mode_and_uses_table_font_size(qapp):
    """主窗口选中不同类型对象时，全局扰动面板自动切换模式并按正确字号套用预设。"""
    from writerstudio.content.builder import make_markdown_object
    from writerstudio.content.markdown import MarkdownStyle
    from writerstudio.core.document import make_static_object
    from writerstudio.core.sample import make_rect
    from writerstudio.fonts.builder import make_text_object

    win = MainWindow()
    text_obj = make_text_object(
        TextSpec(text="Hello", font_names=["futural"], size=8.0),
        win.font_manager,
    )
    md = "\n".join([
        "| A | B |",
        "| --- | --- |",
        "| 1 | 2 |",
        "| 3 | 4 |",
        "| 5 | 6 |",
    ])
    table_obj = make_markdown_object(
        md, win.font_manager, font_names=["futural"],
        style=MarkdownStyle(size=4.0, table_end_jitter=0.0, table_overshoot=0.0),
    )
    rect_obj = make_static_object([make_rect(0, 0, 50, 30)], name="框")
    for o in (text_obj, table_obj, rect_obj):
        win.controller.add_object(o)
    win.canvas.sync_scene()

    # 1) 纯文本：隐藏线条手绘分组
    win.canvas.select_object(text_obj)
    win.controller.selectionChanged.emit()
    assert win.global_perturb.mode == "text"
    assert win.global_perturb._g_wobble.isHidden()
    assert not win.global_perturb._g_char.isHidden()

    # 2) 纯矢量：隐藏字符/行分组，显示线条分组并隐藏重复的线条档位行
    win.canvas.select_object(rect_obj)
    win.controller.selectionChanged.emit()
    assert win.global_perturb.mode == "vector"
    assert win.global_perturb._g_char.isHidden()
    assert not win.global_perturb._g_wobble.isHidden()
    assert win.global_perturb.line_preset_combo.isHidden()

    # 3) Markdown 表格：混合模式，全部显示，按 4mm 字号而非整张表高度应用「自然」
    win.canvas.select_object(table_obj)
    win.controller.selectionChanged.emit()
    assert win.global_perturb.mode == "all"
    assert not win.global_perturb._g_char.isHidden()
    assert not win.global_perturb._g_wobble.isHidden()
    assert not win.global_perturb.line_preset_combo.isHidden()

    win.global_perturb.preset_combo.setCurrentText("自然")
    win.global_perturb.flush()
    applied = PerturbParams.from_data(table_obj.source.data["perturb"])
    expected = PerturbParams.natural(4.0)
    assert applied.char_x_sigma == pytest.approx(expected.char_x_sigma)
    assert applied.stroke_trim_mm == pytest.approx(expected.stroke_trim_mm)
    assert applied.line_wobble == pytest.approx(0.35)

    # 单独关闭表格线手绘：文字参数保持 4mm 自然预设，线条归零
    idx_off = win.global_perturb.line_preset_combo.findData("关闭")
    win.global_perturb.line_preset_combo.setCurrentIndex(idx_off)
    win.global_perturb.flush()
    applied2 = PerturbParams.from_data(table_obj.source.data["perturb"])
    assert applied2.line_wobble == pytest.approx(0.0)
    assert applied2.char_x_sigma == pytest.approx(expected.char_x_sigma)
    win._dirty = False
    win.close()


def test_strokes_mode_hides_char_groups_keeps_line_preset_and_undo_syncs_panel(qapp):
    """strokes 模式（公式等）隐藏无效字符/行分组但保留线条档位；撤销后全局面板同步回显。"""
    from writerstudio.content.builder import make_equation_object

    win = MainWindow()
    eq_obj = make_equation_object(r"x^2 + 1", 6.0, font_names=["futural"], manager=win.font_manager)
    win.controller.add_object(eq_obj)
    win.canvas.sync_scene()
    win.controller.undo_stack.clear()

    win.canvas.select_object(eq_obj)
    win.controller.selectionChanged.emit()
    assert win.global_perturb.mode == "strokes"
    assert win.global_perturb._g_char.isHidden()
    assert win.global_perturb._g_line.isHidden()
    assert win.global_perturb._g_sine.isHidden()
    assert not win.global_perturb._g_wobble.isHidden()
    assert not win.global_perturb.line_preset_combo.isHidden()
    assert not win.global_perturb.params().enabled

    # 套用「强烈」后撤销：对象与全局面板必须同步回到未启用态
    win.global_perturb.preset_combo.setCurrentText("强烈")
    win.global_perturb.flush()
    assert PerturbParams.from_data(eq_obj.source.data["perturb"]).enabled is True
    assert win.global_perturb.params().enabled is True

    win.controller.undo()
    assert PerturbParams.from_data(eq_obj.source.data["perturb"]).enabled is False
    assert win.global_perturb.params().enabled is False
    win._dirty = False
    win.close()


def test_wobble_group_positioned_above_stroke_group_and_insert_menu_icons(qapp):
    """线条手绘分组位于笔画级扰动正上方，且插入菜单全部动作具备图标。"""
    # 1) 单栏与双栏 all 模式：_g_wobble 紧邻位于 _g_stroke 之前
    p1 = PerturbPanel(PerturbParams(), columns=1, mode="all")
    order1 = [p1._single_col.itemAt(i).widget()
              for i in range(p1._single_col.count())
              if p1._single_col.itemAt(i).widget() is not None]
    assert order1.index(p1._g_wobble) + 1 == order1.index(p1._g_stroke)

    p2 = PerturbPanel(PerturbParams(), columns=2, mode="all")
    left2 = [p2._left_col.itemAt(i).widget()
             for i in range(p2._left_col.count())
             if p2._left_col.itemAt(i).widget() is not None]
    assert left2.index(p2._g_wobble) + 1 == left2.index(p2._g_stroke)

    # 2) 插入菜单全部动作均配有图标
    win = MainWindow()
    for act in (
        win.act_new_text, win.act_edit_text, win.act_import_font,
        win.act_insert_md, win.act_insert_eq, win.act_insert_tex,
        win.act_insert_tikz, win.act_import_svg, win.act_import_pdf,
        win.act_import_dxf, win.act_add_ref_image, win.act_add_ref_svg,
        win.act_add_ref_pdf,
    ):
        assert not act.icon().isNull(), act.text()
    win._dirty = False
    win.close()


def test_perturb_panel_wobble_group_no_crush_on_mode_switch(qapp):
    """切换对象模式（3 行 ↔ 4 行）后，线条手绘分组不得挤压或重叠。"""
    from writerstudio.ui.theme import apply_theme

    apply_theme(qapp, "dark")
    win = MainWindow()
    win.resize(1200, 800)
    win.show()
    qapp.processEvents()
    win.perturb_dock.raise_()
    qapp.processEvents()

    def _assert_no_crush(panel: PerturbPanel, label: str) -> None:
        qapp.processEvents()
        gb = panel._g_wobble
        assert gb.height() >= gb.sizeHint().height(), (
            f"{label}: wobble 高度被压缩 {gb.height()} < {gb.sizeHint().height()}"
        )
        items = [
            panel.line_preset_combo,
            panel._spin["line_wobble"],
            panel._spin["line_wobble_wavelength"],
            panel._spin["line_tremor"],
        ]
        for i in range(len(items) - 1):
            gap = items[i + 1].geometry().y() - (
                items[i].geometry().y() + items[i].geometry().height()
            )
            assert gap >= 4, f"{label}: 行 {i}->{i + 1} 间距异常 gap={gap}"

    # 1) 主窗口单列面板（嵌入 QScrollArea）
    gp = win.global_perturb
    for mode in ("all", "text", "all", "vector", "strokes", "all"):
        gp.set_mode(mode)
        if mode in ("all", "strokes"):
            _assert_no_crush(gp, f"single:{mode}")

    # 2) 双列模式独立面板
    p2 = PerturbPanel(PerturbParams(), columns=2, mode="all")
    p2.resize(680, 560)
    p2.show()
    for mode in ("all", "text", "all", "vector", "strokes", "all"):
        p2.set_mode(mode)
        if mode in ("all", "strokes"):
            _assert_no_crush(p2, f"double:{mode}")
    p2.close()

    win._dirty = False
    win.close()
