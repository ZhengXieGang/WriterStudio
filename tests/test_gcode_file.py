"""外部 G-code 文件解析、读写与可编辑预览窗口测试。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from writerstudio.machine.config import (
    PEN_LASER,
    PEN_M3M5,
    PEN_M7M9,
    PEN_SERVO_ANGLE,
    PEN_Z,
)
from writerstudio.machine.gcode_parser import (
    is_gcode_path,
    load_gcode_file,
    parse_gcode,
    save_gcode_file,
)
from writerstudio.machine.serial_link import FakeSerial


# ---------------------------------------------------------------------------
# parse_gcode 与文件读写单元测试
# ---------------------------------------------------------------------------
def test_is_gcode_path():
    assert is_gcode_path("a/b/test.gcode")
    assert is_gcode_path("TEST.NC")
    assert is_gcode_path("foo.ngc")
    assert not is_gcode_path("proj.wsproj")
    assert not is_gcode_path("noext")


def test_parse_gcode_spring_z_with_taper_and_comments():
    """本软件风格弹簧 Z 笔架（抬笔 Z3 < 落笔 Z6，含斜坡复合段与行末注释）。"""
    gcode = """
    (header comment)
    G21
    G90
    G1 Z3 F7000 ; 初始抬笔
    G0 X0 Y0
    G0 X10 Y20
    G1 Z5.6 F7000
    G1 X15 Y20 Z6 F4400
    G1 X25 Y20 F4400
    G1 X28 Y20 Z4.5 F4400
    G1 Z3 F7000
    (draw 18.0mm, travel 22.4mm)
    """
    res = parse_gcode(gcode)
    assert res.inferred_pen_mode == PEN_Z
    assert res.inferred_pen_up_z == pytest.approx(3.0)
    assert res.inferred_pen_down_z == pytest.approx(6.0)
    assert res.z_range == pytest.approx((3.0, 6.0))
    assert res.stroke_count == 1
    assert res.strokes[0].points[0] == pytest.approx((10.0, 20.0))
    assert res.strokes[0].points[-1] == pytest.approx((28.0, 20.0))
    assert res.draw_length == pytest.approx(18.0, abs=1e-4)
    assert res.travel_length == pytest.approx(22.360679, abs=1e-3)


def test_parse_gcode_traditional_cnc_z_up_higher_than_down():
    """传统 CNC（Z抬=5 > Z落=-0.5）也必须准确识别抬落笔。"""
    gcode = """
    N10 G21 G90
    N20 G0 Z5
    N30 G0 X10 Y10
    N40 G1 Z-0.5 F600
    N50 G1 X30 Y10 F1200
    N60 G0 Z5
    N70 G0 X0 Y0
    """
    res = parse_gcode(gcode)
    assert res.inferred_pen_mode == PEN_Z
    assert res.inferred_pen_up_z == pytest.approx(5.0)
    assert res.inferred_pen_down_z == pytest.approx(-0.5)
    assert res.stroke_count == 1
    assert res.draw_length == pytest.approx(20.0)
    assert res.strokes[0].points == [(10.0, 10.0), (30.0, 10.0)]


def test_parse_gcode_servo_m3m5_m7m9_and_arcs_units():
    """覆盖舵机多 S 值、M3/M5、M7/M9、G2/G3 圆弧与 G20/G91。"""
    servo = parse_gcode("""
    G90
    M3 S50
    G0 X0 Y0
    M3 S10
    G1 X10 Y0 F2000
    M3 S50
    G0 X20 Y0
    """)
    assert servo.inferred_pen_mode == PEN_SERVO_ANGLE
    assert servo.inferred_pen_up_s == pytest.approx(50.0)
    assert servo.stroke_count == 1
    assert servo.draw_length == pytest.approx(10.0)

    laser = parse_gcode("G0 X0 Y0\nM3 S800\nG1 X5 Y0 F1000\nM5\nG0 X10 Y0\n")
    assert laser.inferred_pen_mode == PEN_M3M5
    assert laser.stroke_count == 1
    assert laser.draw_length == pytest.approx(5.0)
    assert len(laser.travels) == 1

    coolant = parse_gcode("G0 X0 Y0\nM7\nG1 X0 Y10 F1000\nM9\n")
    assert coolant.inferred_pen_mode == PEN_M7M9
    assert coolant.stroke_count == 1
    assert coolant.draw_length == pytest.approx(10.0)

    # G20 英寸 + G91 相对坐标 + G3 逆时针半圆（R5：直径 10 mm）
    arc = parse_gcode("""
    G20 G90
    G0 X0 Y0
    G21 G91
    G1 X10 Y0 F1500
    G3 X10 Y0 R5
    """)
    assert arc.stroke_count == 1
    assert arc.draw_length == pytest.approx(10.0 + 3.14159 * 5.0, abs=0.2)

    # 校验 PEN_LASER 枚举常量可正常导入
    assert PEN_LASER == "laser"


def test_save_and_load_gcode_file_roundtrip_and_gbk(tmp_path):
    p = tmp_path / "sample.gcode"
    save_gcode_file(p, "G21\r\nG0 X1 Y2")
    assert load_gcode_file(p) == "G21\nG0 X1 Y2\n"

    # 测试非 UTF-8 编码文件（GB18030 中文注释）兼容读取
    gb_path = tmp_path / "gbk.nc"
    gb_path.write_bytes("(测试路径)\nG0 X0 Y0\n".encode("gb18030"))
    loaded = load_gcode_file(gb_path)
    assert "测试路径" in loaded


def test_parse_gcode_preserves_system_lines_and_preview_keeps_original_result(qapp):
    """含 $H 系统指令行不丢失；未编辑 GCodePreviewDialog 发送沿用原结果而不重解析。"""
    from writerstudio.core.strokes import Stroke
    from writerstudio.machine.gcode_gen import GCodeResult
    from writerstudio.ui.gcode_preview import GCodePreviewDialog

    parsed = parse_gcode("$H\n$X\nG21\nG90\nG0 X0 Y0\nG1 X15 Y0 F2000\n")
    assert parsed.lines[:2] == ["$H", "$X"]
    assert parsed.draw_length == pytest.approx(15.0)

    res = GCodeResult(
        lines=["$H", "G21", "G90", "G0 X10 Y20", "G1 X30 Y20 F4400"],
        draw_length=20.0,
        travel_length=22.4,
        estimated_seconds=1.2,
        stroke_count=1,
        point_count=2,
    )
    doc_strokes = [Stroke([(10.0, 20.0), (30.0, 20.0)])]
    sent = []
    dlg = GCodePreviewDialog(
        res,
        doc_strokes,
        [],
        send_callback=lambda lines, dl, src, hint: (sent.append((lines, dl, hint)) or True),
    )
    dlg.confirm_on_close = False
    dlg.send_btn.click()
    assert len(sent) == 1
    assert sent[0][0] == res.lines
    assert sent[0][1] == pytest.approx(20.0)
    assert sent[0][2] is None
    # 左侧文档坐标笔画未被机器坐标重解析替换
    assert dlg.preview.strokes is doc_strokes
    dlg.close()


# ---------------------------------------------------------------------------
# UI：GCodeEditorDialog 与 MainWindow 集成测试
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def test_gcode_editor_dialog_edit_reparse_save_and_send(qapp, tmp_path):
    from writerstudio.ui.gcode_preview import GCodeEditorDialog
    from writerstudio.ui.machine_panel import MachinePanel

    gfile = tmp_path / "edit_me.gcode"
    save_gcode_file(gfile, "G21\nG90\nG0 X0 Y0\nG1 X10 Y0 F2000\n")

    mp = MachinePanel(persist_checkpoint=False)
    mp.link._greeting = False
    fake = FakeSerial()
    mp.link.connect_backend(fake)

    sent_records = []

    def on_send(lines, draw_len, src, hint):
        sent_records.append((list(lines), draw_len, src, hint))
        mp.link.load_job(lines, source_name=src, draw_length=draw_len, pen_hint=hint)
        return True

    try:
        dlg = GCodeEditorDialog(
            text=load_gcode_file(gfile),
            file_path=str(gfile),
            send_callback=on_send,
            machine_panel=mp,
        )
        dlg.confirm_on_close = False
        assert dlg.preview.strokes
        assert dlg.current_parsed().draw_length == pytest.approx(10.0)

        # 编辑 G-code 增加一段 20mm 线段 → 重解析更新路径与长度
        dlg.text.setPlainText("G21\nG90\nG0 X0 Y0\nG1 X10 Y0 F2000\nG1 X10 Y20\n")
        assert dlg._dirty
        parsed = dlg.current_parsed()
        assert parsed.draw_length == pytest.approx(30.0)
        assert dlg.save_file()
        assert not dlg._dirty
        assert "G1 X10 Y20" in Path(gfile).read_text(encoding="utf-8")

        # 翻转 Y 轴预览开关正常切换
        dlg.invert_y_check.setChecked(True)
        assert dlg.preview._invert_y_display is True

        # 点击发送到机器 → 通过 FakeSerial 发出清理后的行
        dlg.send_btn.click()
        assert len(sent_records) == 1
        assert sent_records[0][1] == pytest.approx(30.0)
        assert sent_records[0][2] == "edit_me.gcode"

        import time
        end = time.time() + 2.0
        while time.time() < end and mp.link.progress()[0] < mp.link.progress()[1]:
            qapp.processEvents()
            time.sleep(0.01)
        assert "G1 X10 Y20" in fake.out_lines
        dlg.close()
    finally:
        mp.link.disconnect()
        mp.close()


def test_main_window_open_gcode_keeps_project_and_records_recent(qapp, tmp_path):
    from writerstudio.core.document import Document, PageSpec
    from writerstudio.core.strokes import Stroke
    from writerstudio.core.document import DocumentObject, SourceSpec
    from writerstudio.settings import K_AI_ENABLED, Settings, _MemoryBackend
    from writerstudio.ui.main_window import MainWindow

    s = Settings(_MemoryBackend())
    s.set(K_AI_ENABLED, False)
    win = MainWindow(settings=s)
    win.confirm_on_close = False
    try:
        doc = Document(page=PageSpec(200.0, 150.0))
        obj = DocumentObject(
            name="保留对象",
            source=SourceSpec(kind="static", data={}),
            local_strokes=[Stroke([(10, 10), (30, 10)])],
        )
        doc.add(obj)
        win.controller.set_document(doc)

        gp = tmp_path / "demo_path.gcode"
        save_gcode_file(gp, "G21\nG90\nG0 X0 Y0\nG1 X25 Y0 F3000\n")

        assert win._open_gcode_path(str(gp), show_dialog=False)
        # 当前画布项目不得被覆盖或清空
        assert len(win.controller.doc.objects) == 1
        assert win.controller.doc.objects[0].name == "保留对象"
        # 已加入最近文件，且可通过 _open_recent 路由重新打开
        assert str(gp) in win.settings.recent_files()
        assert len(win._gcode_editors) == 1
        win._gcode_editors[0].confirm_on_close = False
        win._gcode_editors[0].close()
    finally:
        win.close()
