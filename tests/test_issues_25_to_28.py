"""Issue #21（预览纸框/旋转提示）及 #25–#28 回归测试。"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from PySide6.QtCore import QPointF
from PySide6.QtGui import QTransform
from PySide6.QtWidgets import QApplication, QLabel

from writerstudio.ai.tools import AiTools
from writerstudio.core.document import DUPLEX_EVEN, DocumentObject, SourceSpec
from writerstudio.core.strokes import Stroke
from writerstudio.fonts.builder import TextSpec
from writerstudio.machine.config import (
    PEN_CUSTOM,
    PEN_LASER,
    PEN_M3M5,
    PEN_M7M9,
    PEN_SERVO_ANGLE,
    PEN_Z,
    GCodeConfig,
    filter_forbidden_lines,
    merge_forbidden_commands,
    normalize_gcode_command,
    parse_forbidden_commands,
)
from writerstudio.machine.gcode_gen import generate_gcode
from writerstudio.settings import Settings, _MemoryBackend
from writerstudio.ui.gcode_preview import GCodeEditorDialog, GCodePreview, GCodePreviewDialog
from writerstudio.ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def _make_window(qapp) -> MainWindow:
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    return win


def _sample_strokes(count: int = 2) -> list[Stroke]:
    return [Stroke([(i * 2.0, 0.0), (i * 2.0 + 1.0, 4.0)]) for i in range(count)]


# ---------------------------------------------------------------- #21 & #26
def test_gcode_preview_transform_matches_qtransform_all_combos(qapp):
    """invert_x / invert_y / swap_xy 全部 8 种组合下矩阵映射与 QTransform 严格一致。"""
    w = GCodePreview()
    w.resize(480, 360)
    w.set_paths([Stroke([(10.0, 20.0), (90.0, 60.0)])], travels=[((0.0, 0.0), (10.0, 20.0))], start_pos=(0.0, 0.0))
    w.set_page_overlay((0.0, 0.0, 120.0, 80.0), "已旋转 180°（机台倒放视角）")
    box = w._content_rect()
    assert box.x0 == 0.0 and box.y0 == 0.0 and box.x1 == 120.0 and box.y1 == 80.0

    pts = [(0.0, 0.0), (120.0, 80.0), (37.5, 19.25), (90.0, 60.0)]
    for ix, iy, sw in itertools.product((False, True), repeat=3):
        w.set_invert_x_display(ix)
        w.set_invert_y_display(iy)
        w.set_swap_xy_display(sw)
        a, b, c, d, tx, ty = w._compute_transform(box)
        qt_xf = QTransform(a, c, b, d, tx, ty)
        for x, y in pts:
            mapped = qt_xf.map(QPointF(x, y))
            assert abs(mapped.x() - (a * x + b * y + tx)) < 1e-6
            assert abs(mapped.y() - (c * x + d * y + ty)) < 1e-6
        # 验证翻转确实改变方向
        if not sw:
            assert (a < 0) == ix
            assert (d > 0) == iy
        else:
            assert a == 0.0 and d == 0.0
            assert (b < 0) == ix
            assert (c > 0) == iy
        # 触发一次重绘确保不抛异常
        w.grab()


def test_gcode_preview_page_overlay_and_clear_on_reparse(qapp, monkeypatch):
    """生成预览携带纸框与 180° 提示；右侧编辑重解析后清除旧纸框与旋转提示。"""
    win = _make_window(qapp)
    captured = {}
    try:
        win.controller.doc.duplex_rotate_mode = DUPLEX_EVEN
        win.controller.add_page()
        win.controller.switch_page(1)
        obj = DocumentObject(
            name="线段",
            local_strokes=_sample_strokes(2),
            source=SourceSpec(kind="vector"),
        )
        win.controller.add_object(obj)
        assert win.controller.doc.should_rotate_page_180() is True

        def _fake_exec(dlg):
            captured["page_rect"] = dlg.preview._page_rect
            captured["badge"] = dlg.preview._rotation_badge
            captured["info"] = dlg.info_label.text()
            dlg.invert_x_check.setChecked(True)
            dlg.swap_xy_check.setChecked(True)
            captured["ix"] = dlg.preview._invert_x_display
            captured["sw"] = dlg.preview._swap_xy_display
            dlg._reparse_from_text()
            captured["page_rect_after"] = dlg.preview._page_rect
            captured["badge_after"] = dlg.preview._rotation_badge
            return 0

        monkeypatch.setattr(GCodePreviewDialog, "exec", _fake_exec)
        win._generate_preview()

        pg = win.controller.doc.page
        assert captured["page_rect"] == (0.0, 0.0, float(pg.width), float(pg.height))
        assert "180°" in captured["badge"]
        assert "180°" in captured["info"]
        assert captured["ix"] is True and captured["sw"] is True
        assert captured["page_rect_after"] is None
        assert captured["badge_after"] == ""
    finally:
        win.close()


# ---------------------------------------------------------------- #25
def test_canvas_rulers_toggle_persist_and_drag_guides(qapp):
    """标尺显隐开关持久化，拖动辅助垂线可设置、渲染与清除。"""
    backend = _MemoryBackend()
    win = MainWindow(settings=Settings(backend=backend))
    win.confirm_on_close = False
    try:
        win.resize(1100, 700)
        win.show()
        qapp.processEvents()
        assert win.canvas.show_rulers is True
        assert win.canvas._h_ruler.isVisible()
        assert win.canvas._v_ruler.isVisible()
        assert win.canvas._ruler_corner.isVisible()

        win.canvas.set_drag_guide_point((42.5, 180.0))
        assert win.canvas._h_ruler._guide_mm == 42.5
        assert win.canvas._v_ruler._guide_mm == 180.0
        win.canvas.grab()
        win.canvas.set_drag_guide_point(None)
        assert win.canvas._h_ruler._guide_mm is None
        assert win.canvas._v_ruler._guide_mm is None

        win.act_toggle_rulers.trigger()
        assert win.canvas.show_rulers is False
        assert Settings(backend=backend).show_rulers(True) is False
        assert not win.canvas._h_ruler.isVisible()
    finally:
        win.close()

    # 新窗口应恢复关闭标尺状态
    win2 = MainWindow(settings=Settings(backend=backend))
    win2.confirm_on_close = False
    try:
        assert win2.canvas.show_rulers is False
        assert win2.act_toggle_rulers.isChecked() is False
    finally:
        win2.close()


def test_text_props_position_move_undo_and_sync(qapp):
    """手动输入 X/Y：单轴平移不漂移未动轴、连续改动合并撤销、锁定对象禁用且不可移。"""
    from writerstudio.core.geometry import AffineTransform

    win = _make_window(qapp)
    try:
        spec = TextSpec(text="位置测试", font_names=["default"], size=10.0)
        obj = DocumentObject(
            name="文本",
            local_strokes=[Stroke([(0.0, 0.0), (20.0, 0.0), (20.0, 10.0)])],
            transform=AffineTransform.translate(12.34, 50.0),
            source=SourceSpec(kind="text", data=spec.to_data()),
        )
        win.controller.add_object(obj)
        win.canvas.sync_scene()
        win.canvas.select_object(obj)
        win._sync_text_props()
        qapp.processEvents()

        x0_orig, y1_orig = win._text_object_top_left(obj)
        assert abs(x0_orig - 12.34) < 1e-6
        assert abs(win.text_props.pos_x_spin.value() - x0_orig) < 0.05
        assert abs(win.text_props.pos_y_spin.value() - y1_orig) < 0.05
        strokes_before = [list(s.points) for s in obj.local_strokes]

        # 仅修改 Y 时，带两位小数的 X=12.34 不得被输入框 1 位小数截断挪歪
        win.text_props.pos_y_spin.setValue(y1_orig - 8.5)
        qapp.processEvents()
        nx, ny = win._text_object_top_left(obj)
        assert abs(nx - 12.34) < 1e-6
        assert abs(ny - (y1_orig - 8.5)) < 0.05

        # 紧接着修改 X，应与上一次 Y 改动合并为同一步撤销
        win.text_props.pos_x_spin.setValue(27.5)
        qapp.processEvents()
        nx2, ny2 = win._text_object_top_left(obj)
        assert abs(nx2 - 27.5) < 0.05
        assert abs(ny2 - (y1_orig - 8.5)) < 0.05
        assert [list(s.points) for s in obj.local_strokes] == strokes_before

        # 一次 undo() 即回到最初位置
        win.controller.undo_stack.undo()
        ux, uy = win._text_object_top_left(obj)
        assert abs(ux - x0_orig) < 1e-6
        assert abs(uy - y1_orig) < 1e-6

        # 锁定对象：坐标输入框禁用，且直接改值触发槽也不得移动对象
        obj.locked = True
        win._sync_text_props()
        assert not win.text_props.pos_x_spin.isEnabled()
        assert not win.text_props.pos_y_spin.isEnabled()
        win.text_props.pos_y_spin.setValue(y1_orig + 20.0)
        lx, ly = win._text_object_top_left(obj)
        assert abs(lx - x0_orig) < 1e-6
        assert abs(ly - y1_orig) < 1e-6
    finally:
        win.close()


# ---------------------------------------------------------------- #27
def test_runtime_progress_label_wraps_and_syncs_preview(qapp):
    """底部进度/错误提示自动换行并同步 tooltip；预览弹窗可展示完整运行时提示。"""
    win = _make_window(qapp)
    try:
        win.resize(1200, 720)
        win.show()
        win.machine_dock.raise_()
        qapp.processEvents()
        qapp.processEvents()

        mp = win.machine_panel
        assert isinstance(mp.progress_label, QLabel)
        assert mp.progress_label.wordWrap() is True
        mp.set_progress("就绪")
        qapp.processEvents()
        w_before = win.machine_dock.width()

        long_msg = "发送失败：串口写入超时，设备未响应 ok（请检查 USB 连接线、波特率与固件状态）"
        mp.set_progress(long_msg)
        qapp.processEvents()
        assert mp.progress_label.text() == long_msg
        assert mp.progress_label.toolTip() == long_msg
        assert win.machine_dock.width() == w_before

        # 状态栏同步 tooltip
        win.statusBar().showMessage(long_msg, 1000)
        assert win.statusBar().toolTip() == long_msg

        # 预览/编辑器弹窗同步展示运行状态
        dlg = GCodeEditorDialog(
            text="G21\nG90\n",
            machine_panel=mp,
            parent=win,
        )
        assert dlg.runtime_label.wordWrap() is True
        assert dlg.runtime_label.text() == long_msg
        assert dlg.runtime_label.toolTip() == long_msg
        assert not dlg.runtime_label.isHidden()
        dlg.close()
    finally:
        win.close()


# ---------------------------------------------------------------- #28
def test_z_mode_omits_default_m5_while_laser_m3m5_keep_it():
    """步进 Z 轴默认及历史遗留 footer=['M5'] 均不输出 M5；激光/主轴模式保留 M5。"""
    strokes = _sample_strokes(2)

    cfg_z = GCodeConfig(pen_mode=PEN_Z, page_size=(100.0, 80.0))
    res_z = generate_gcode(strokes, cfg_z, optimize=False)
    assert "M5" not in res_z.lines

    # 兼容旧配置：footer 仍残留 ["M5"] 时，所有非激光/非主轴模式均自动跳过
    for non_spindle_mode in (PEN_Z, PEN_SERVO_ANGLE, PEN_M7M9, PEN_CUSTOM):
        kw = {"pen_mode": non_spindle_mode, "footer": ["M5"], "page_size": (100.0, 80.0)}
        if non_spindle_mode == PEN_CUSTOM:
            kw["pen_up_command"] = "M9"
            kw["pen_down_command"] = "M8"
        cfg_legacy = GCodeConfig(**kw)
        assert cfg_legacy.effective_footer_lines() == []
        res_legacy = generate_gcode(strokes, cfg_legacy, optimize=False)
        assert "M5" not in res_legacy.lines, f"{non_spindle_mode} 不应输出历史残留 M5"

    cfg_laser = GCodeConfig(pen_mode=PEN_LASER, page_size=(100.0, 80.0))
    assert "M5" in generate_gcode(strokes, cfg_laser, optimize=False).lines

    cfg_m3m5 = GCodeConfig(pen_mode=PEN_M3M5, page_size=(100.0, 80.0))
    assert "M5" in generate_gcode(strokes, cfg_m3m5, optimize=False).lines


def test_filter_forbidden_lines_precision_and_all_paths():
    """禁用指令词精准匹配（M05 归 M5，不误伤 M50/注释/坐标），覆盖空/Python/native 三路径。"""
    assert normalize_gcode_command("m05") == "M5"
    assert normalize_gcode_command("G00") == "G0"
    assert normalize_gcode_command("G38.2") == "G38.2"
    assert parse_forbidden_commands("m05, G28；M5\nM3") == ["M5", "G28", "M3"]

    raw = [
        "G21",
        "M05",
        "M50",
        "G1 X5 Y5 (M5 comment)",
        "G0 X1 Y1 ; G28 note",
        "G28 X0 Y0",
    ]
    kept, removed = filter_forbidden_lines(raw, "M5, G28")
    assert kept == ["G21", "M50", "G1 X5 Y5 (M5 comment)", "G0 X1 Y1 ; G28 note"]
    assert [(idx, cmd) for idx, _, cmd in removed] == [(2, "M5"), (6, "G28")]

    # 空笔画路径
    cfg_empty = GCodeConfig(
        pen_mode=PEN_Z,
        custom_start_gcode="M5;G4 P0.1",
        custom_end_gcode="G28",
        forbidden_commands="M5, G28",
    )
    r_empty = generate_gcode([], cfg_empty)
    assert "M5" not in r_empty.lines and "G28" not in r_empty.lines
    assert r_empty.stripped_forbidden_count == 2
    assert r_empty.stripped_forbidden_commands == ["M5", "G28"]

    # Python 主路径（<16 笔画）
    cfg_py = GCodeConfig(
        pen_mode=PEN_Z,
        page_size=(100.0, 80.0),
        custom_end_gcode="M05",
        forbidden_commands="M5",
    )
    r_py = generate_gcode(_sample_strokes(2), cfg_py, optimize=False)
    assert "M05" not in r_py.lines
    assert r_py.stripped_forbidden_count == 1
    assert r_py.stripped_forbidden_commands == ["M5"]

    # Native 快路径（>=16 笔画）
    cfg_nat = GCodeConfig(
        pen_mode=PEN_Z,
        page_size=(100.0, 80.0),
        custom_start_gcode="M5",
        custom_end_gcode="G28",
        forbidden_commands="M5, G28",
    )
    r_nat = generate_gcode(_sample_strokes(20), cfg_nat, optimize=False)
    assert "M5" not in r_nat.lines and "G28" not in r_nat.lines
    assert r_nat.stripped_forbidden_count == 2
    assert r_nat.stripped_forbidden_commands == ["M5", "G28"]


def test_send_raw_gcode_and_mcp_forbidden_commands(qapp, tmp_path: Path):
    """发送前拦截禁用指令，且 MCP get/set/export 完整支持 forbidden_commands。"""
    win = _make_window(qapp)
    try:
        win.machine_panel.forbidden_cmds_edit.setText("M5, G28")
        assert win.machine_panel.current_config().forbidden_commands == "M5, G28"

        # 伪造已连接串口记录实际入队指令
        loaded: dict = {}

        class _FakeLink:
            connected = True
            from writerstudio.machine.serial_link import State as _S
            state = _S.IDLE

            def load_job(self, lines, **_kw):
                loaded["lines"] = list(lines)

        orig_link = win.machine_panel.link
        win.machine_panel.link = _FakeLink()
        try:
            ok = win._send_raw_gcode(["G21", "M5", "G1 X5 Y5", "G28"], draw_length=5.0)
            assert ok is True
            assert loaded["lines"] == ["G21", "G1 X5 Y5"]
            assert "M5" in win.machine_panel.progress_label.text()
        finally:
            win.machine_panel.link = orig_link

        # MCP 往返与导出报告
        win.controller.add_object(
            DocumentObject(
                name="测试笔画",
                local_strokes=_sample_strokes(2),
                source=SourceSpec(kind="vector"),
            )
        )
        tools = AiTools(win)
        res_set = tools.tool_set_machine_settings({
            "custom_end_gcode": "M05",
            "forbidden_commands": "M5",
            "persist": False,
        })
        assert res_set["ok"] is True
        info = tools.tool_get_machine_settings({})
        assert info["forbidden_commands"] == "M5"

        out_file = tmp_path / "filtered.gcode"
        exp = tools.tool_export_gcode({"path": str(out_file)})
        assert exp["stripped_forbidden_count"] == 1
        assert exp["stripped_forbidden_commands"] == ["M5"]
        assert "M05" not in out_file.read_text(encoding="utf-8")

        # MCP 批量导出全部页也应返回禁用指令剔除汇总
        batch_dir = tmp_path / "batch"
        exp_batch = tools.tool_export_pages_gcode({"out_dir": str(batch_dir), "all_pages": True})
        assert exp_batch["stripped_forbidden_count"] == 1
        assert exp_batch["stripped_forbidden_commands"] == ["M5"]
        assert exp_batch["files"][0]["stripped_forbidden_count"] == 1
    finally:
        win.close()


def test_blast_radius_fixes_system_cmd_project_merge_checkpoint_and_canvas(qapp, tmp_path: Path):
    """blast-radius 回归：$H/$X 过滤、打开旧项目保留本机禁令、断点续写过滤、局部脏区与高度上限。"""
    from writerstudio.core.document import Document
    from writerstudio.machine.checkpoint import JobCheckpoint
    from writerstudio.machine.serial_link import FakeSerial, GrblLink
    from writerstudio.project import ProjectData, save_project
    from writerstudio.settings import PARAM_MODE_FILE
    from writerstudio.ui.canvas import CanvasView
    from writerstudio.ui.controller import DocumentController

    # 1) 系统指令 $H/$X 归一化与精确过滤
    assert normalize_gcode_command("$h") == "$H"
    assert merge_forbidden_commands("M5, $h", "G28, m05") == "M5, $H, G28"
    kept, rem = filter_forbidden_lines(["$H", "$X", "G1 X1 Y1 ($H comment)", "G21"], "$h, $X")
    assert kept == ["G1 X1 Y1 ($H comment)", "G21"]
    assert [(i, c) for i, _, c in rem] == [(1, "$H"), (2, "$X")]

    # 2) from_file 模式打开老项目及手动「从文件载入参数」均不清空本机 forbidden_commands
    win = _make_window(qapp)
    try:
        win.resize(1200, 720)
        win.show()
        win.machine_dock.raise_()
        qapp.processEvents()

        mp = win.machine_panel
        mp.forbidden_cmds_edit.setText("M5, G28")
        mp.set_param_load_mode(PARAM_MODE_FILE)
        proj_path = tmp_path / "legacy.wsproj"
        legacy_proj = ProjectData(document=Document())
        legacy_proj.machine_config.forbidden_commands = "$H"
        save_project(str(proj_path), legacy_proj)
        assert win._load_project_path(str(proj_path)) is True
        assert mp.current_config().forbidden_commands == "M5, G28, $H"

        mp.forbidden_cmds_edit.setText("M5")
        win._apply_loaded_file_machine_params()
        assert mp.current_config().forbidden_commands == "M5, $H"

        # 3) 超长报错在 progress_label 中受最大高度限制且 tooltip 保留全文
        huge_err = "发送失败：" + "串口通信异常详情与错误堆栈 " * 30
        mp.set_progress(huge_err)
        qapp.processEvents()
        qapp.processEvents()
        assert mp.progress_label.height() <= 96
        assert mp.progress_label.toolTip() == huge_err

        # 4) 未 show() 的新 CanvasView 构造后标尺与角标几何不重叠
        cv_fresh = CanvasView(DocumentController(Document()))
        assert not cv_fresh._h_ruler.geometry().intersects(cv_fresh._ruler_corner.geometry())
        assert not cv_fresh._v_ruler.geometry().intersects(cv_fresh._ruler_corner.geometry())

        # 5) set_drag_guide_point 仅局部更新脏区而非整屏重绘（检查 PaintEvent.region 实际面积）
        from PySide6.QtCore import QEvent, QObject

        c = win.canvas
        c.fit_page()
        qapp.processEvents()
        vp_area = float(c.viewport().width() * c.viewport().height())
        paint_areas: list[float] = []

        class _PaintSpy(QObject):
            def eventFilter(self, _obj, event):
                if event.type() == QEvent.Type.Paint:
                    area = sum(float(r.width() * r.height()) for r in event.region())
                    paint_areas.append(area)
                return False

        spy = _PaintSpy(c.viewport())
        c.viewport().installEventFilter(spy)
        try:
            c.set_drag_guide_point((40.0, 120.0))
            qapp.processEvents()
        finally:
            c.viewport().removeEventFilter(spy)
        assert paint_areas, "应至少触发一次局部重绘"
        assert sum(paint_areas) < vp_area * 0.35, f"脏区面积过大: {paint_areas} / {vp_area}"
    finally:
        win.close()

    # 6) 断点续写同样过滤本机禁用指令
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    try:
        cp = JobCheckpoint(
            lines=["G21", "G90", "G1 X1 Y1", "M5", "G28", "G1 X2 Y2"],
            next_index=2,
            total_lines=6,
            xy=(1.0, 1.0),
            z=0.0,
            pen_down=False,
            units_mm=True,
        )
        cfg = GCodeConfig(pen_mode=PEN_Z, forbidden_commands="M5, G28")
        link.resume_from_checkpoint(cp, pen_cfg=cfg)
        import time
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not any("G1 X2 Y2" in ln for ln in fake.out_lines):
            time.sleep(0.02)
        assert any("G1 X2 Y2" in ln for ln in fake.out_lines)
        assert not any(ln.strip() in ("M5", "G28") for ln in fake.out_lines)
    finally:
        link.disconnect()
