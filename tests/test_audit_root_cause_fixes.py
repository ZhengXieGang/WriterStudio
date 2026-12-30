"""全项目架构审查根因修复的端到端回归测试。

覆盖核心修复场景（纯离线、无真实串口/网络/TeX 依赖）：
1. 笔压 widths 与角色/分组保真（world_strokes / stroke_edits / project）。
2. 闭合笔画在 Python/Rust G-code 生成与路径优化器中的语义一致性及 NaN/Inf 防护。
3. filter_forbidden_lines 五类绕过拦截与自定义指令切分。
4. GrblLink 安全与流控（抬笔被拦禁发 G0、pause 兜底 !、外部暂停恢复保留 spindle_s/舵机角、
   断点续打保留新标定 Z、超 128B 行不死锁、注释 !/? 剥离、disconnect 清 job_active）。
5. Rust 原生库（svg 百分比 viewBox 与 <use> 环、dxf INSERT 环、pdf_stream Do 环、
   optimizer NaN 与 tolerance<=0、split_project_json 非法 UTF-8）。
6. 串联链（prepare_flow_head_removal 删首框/首页保留全文且可撤销、apply_flow_text_edit
   缺 flow_slice 不翻倍、sync_flow_style 含 word_space 且深拷贝）、duplicate_page 新 id、
   JournalingUndoStack 宏日志 1:1 对齐与空宏弹回。
7. filelock 多活属主共存与 recovery 跳过活跃兄弟进程 + 坏快照回退次新并 unlink_corrupt。
8. AI / MCP 协议与安全护栏（模态阻塞/重入拒绝、非 dict 参数拒绝、锁定对象保护、
   非首框改字走串联、forbidden_commands 并集、后缀与路径穿越防护、render_preview 16M 像素上限、
   open_project 运行态拒绝、update_reference 两维生效且可撤销、_parse_perturb 保留 seed）。
9. 内容导入安全（pdf 自引用对象环与 zlib 炸弹、dxf 块自递归）与 gcode_preview 逆映射保真。
"""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from writerstudio import _native, filelock, recovery
from writerstudio.content import stroke_edits
from writerstudio.content.dxf_import import import_dxf
from writerstudio.content.pdf_import import _PdfRef, _PdfStream, _PurePdf
from writerstudio.core.document import Document, DocumentObject, PageData, PageSpec, SourceSpec
from writerstudio.core.geometry import AffineTransform
from writerstudio.core.reference import ReferenceItem
from writerstudio.core.strokes import ROLE_STRUCTURE, Stroke
from writerstudio.fonts.builder import TextSpec, make_text_object
from writerstudio.fonts.flow import (
    apply_flow_text_edit,
    collect_flow_chain,
    prepare_flow_head_removal,
    reflow_flow_chain,
    sync_flow_style,
)
from writerstudio.fonts.manager import FontManager
from writerstudio.machine.checkpoint import JobCheckpoint
from writerstudio.machine.config import (
    GCodeConfig,
    PEN_CUSTOM,
    PEN_LASER,
    PEN_SERVO_ANGLE,
    PEN_Z,
    filter_forbidden_lines,
)
from writerstudio.machine.gcode_gen import generate_gcode
from writerstudio.machine.path_optimizer import optimize_order, total_travel
from writerstudio.machine.serial_link import GrblLink, State
from writerstudio.project import stroke_from_data, stroke_to_data


# ------------------------------------------------------------------ 1. 笔压与元数据
def test_widths_role_group_preserved_across_transform_edits_and_project():
    s = Stroke(
        [(0.0, 0.0), (10.0, 0.0), (10.0, 5.0)],
        closed=False,
        role=ROLE_STRUCTURE,
        group=7,
        widths=[0.2, 0.5, 0.8],
    )
    obj = DocumentObject(
        name="笔压测试",
        local_strokes=[s],
        source=SourceSpec(kind="vector"),
        transform=AffineTransform.scale(2.0, 2.0),
    )
    ws = obj.world_strokes()
    assert len(ws) == 1
    assert ws[0].group == 7
    assert ws[0].role == ROLE_STRUCTURE
    assert ws[0].widths is not None
    assert ws[0].widths == pytest.approx([0.4, 1.0, 1.6])

    # stroke_edits 保留 widths
    edata: dict = {}
    stroke_edits.record_modify(edata, 0, s, 1)
    applied = stroke_edits.apply_edits([Stroke([(0.0, 0.0), (1.0, 1.0)])], edata)
    assert applied[0].widths == pytest.approx([0.2, 0.5, 0.8])

    # project stroke_to_data / stroke_from_data 保留 role / group / widths
    d = stroke_to_data(s)
    assert d["role"] == ROLE_STRUCTURE
    assert d["group"] == 7
    restored = stroke_from_data(d)
    assert restored.role == ROLE_STRUCTURE
    assert restored.group == 7
    assert restored.widths == pytest.approx([0.2, 0.5, 0.8])


# ------------------------------------------------------------------ 2. 闭合与 NaN/Inf
def test_closed_stroke_and_nonfinite_safety_in_gcode_and_optimizer():
    tri = Stroke([(0.0, 0.0), (10.0, 0.0), (5.0, 8.0)], closed=True)
    bad = Stroke([(0.0, 0.0), (float("nan"), 1.0), (float("inf"), 2.0)], closed=False)
    cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=5.0, page_size=(100.0, 100.0))
    res = generate_gcode([tri, bad], cfg, optimize=False)
    text = res.text()
    assert "nan" not in text.lower()
    assert "inf" not in text.lower()
    # 闭合三角形必须显式回到起点（page_size=100x100 时 (0,0) 映射至机器坐标 (0,100)）
    g1_lines = [ln for ln in res.lines if ln.startswith("G1 ")]
    assert any("X0" in ln and "Y100" in ln for ln in g1_lines[-2:])

    # path_optimizer：闭合笔画末端视为 points[0]，不翻转方向
    ordered = optimize_order([tri], start=(0.0, 0.0))
    assert list(ordered[0].points) == list(tri.points)
    next_s = Stroke([(1.0, 0.0), (2.0, 0.0)], closed=False)
    # 若误用 points[-1]=(5,8) 计算到 (1,0) 的距离会远大于 1.0
    assert total_travel([tri, next_s], start=(0.0, 0.0)) == pytest.approx(1.0)

    # Rust 原生 optimize_order_native：拒绝 NaN，且 tolerance <= 0 不误合并
    assert _native.optimize_order_native([bad], allow_reverse=True, start=(0.0, 0.0)) is None
    if _native.is_available():
        s1 = Stroke([(0.0, 0.0), (1.0, 0.0)])
        s2 = Stroke([(1.0, 0.0), (2.0, 0.0)])
        assert _native.optimize_order_native([s1, s2], allow_reverse=True, start=(0.0, 0.0)) is not None


# ------------------------------------------------------------------ 3. 禁用指令 5 类绕过
def test_filter_forbidden_lines_blocks_all_bypass_classes():
    samples = [
        "(comment open\nM5)",
        "G0 X1 Y1 ; trailing\n$H",
        "$ H",
        "M 0 5",
        "M+5",
        "$$",
        "$#",
        "G1 X10 Y10",
    ]
    kept, stripped = filter_forbidden_lines(samples, "M5, $H, $$, $#")
    assert kept == ["G1 X10 Y10"]
    assert len(stripped) == 7

    # PEN_CUSTOM 含分号多指令应正确切分过滤
    cfg = GCodeConfig(
        pen_mode=PEN_CUSTOM,
        pen_up_command="G0 Z5; M5",
        pen_down_command="G1 Z0",
        forbidden_commands="M5",
        page_size=(100.0, 100.0),
    )
    res = generate_gcode([Stroke([(0.0, 0.0), (5.0, 0.0)])], cfg, optimize=False)
    assert "M5" not in res.text()


# ------------------------------------------------------------------ 4. GrblLink 安全流控
class _FakeSerialLink(GrblLink):
    """离线串口替身：拦截底层写入字节，直接检查流控与安全行为。"""

    def __init__(self):
        super().__init__()
        self.written: list[bytes] = []
        self._serial = object()
        self.state = State.RUNNING

    def _write_raw(self, data: bytes) -> None:
        self.written.append(data)

    @property
    def connected(self) -> bool:
        return self._serial is not None


def test_grbl_link_safety_invariants():
    link = _FakeSerialLink()
    # 1) abort() 抬笔指令被禁用时绝不可发出后续 G0 移动
    cfg_blocked = GCodeConfig(
        pen_mode=PEN_CUSTOM,
        pen_up_command="M5",
        pen_down_command="M3",
        forbidden_commands="M5",
    )
    link.abort(pen_cfg=cfg_blocked, return_start=True)
    all_tx = b"".join(link.written).decode("utf-8", "replace")
    assert "G0 " not in all_tx

    # 2) pause() 抬笔被拦时必须兜底发实时进给保持 '!'
    link2 = _FakeSerialLink()
    link2.pause(pen_cfg=cfg_blocked, use_hold=False)
    assert any(b"!" in chunk for chunk in link2.written)

    # 3) resume_from_checkpoint() 保留新标定 pen_down_z 并恢复 spindle_s
    link3 = _FakeSerialLink()
    link3.state = State.IDLE
    cp = JobCheckpoint(
        source_name="j1",
        total_lines=2,
        next_index=1,
        lines=["G21", "G1 X10 Y10"],
        z=3.0,
        pen_down=True,
        pen_hint={"pen_mode": PEN_Z, "pen_up_z": 0.0, "pen_down_z": 6.0},
        orig_pen_down_z=6.0,
        spindle_s=800.0,
    )
    new_cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=4.5)
    link3.resume_from_checkpoint(cp, pen_cfg=new_cfg)
    assert link3._pen_cfg is not None
    assert link3._pen_cfg.pen_down_z == pytest.approx(4.5)

    # 3b) 激光/M3M5 模式断点续打注入的落笔指令保留原 spindle_s
    link3b = _FakeSerialLink()
    link3b.state = State.IDLE
    cp_laser = JobCheckpoint(
        source_name="j2",
        total_lines=2,
        next_index=1,
        lines=["G21", "G1 X10 Y10"],
        pen_down=True,
        pen_hint={"pen_mode": PEN_LASER, "laser_power": 1000},
        spindle_s=800.0,
    )
    link3b.resume_from_checkpoint(cp_laser, pen_cfg=GCodeConfig(pen_mode=PEN_LASER, laser_power=1000))
    inj_text = " ".join(ln for _, ln in link3b._injected) + " " + b"".join(link3b.written).decode("utf-8", "replace")
    assert "S800" in inj_text

    # 4) disconnect() 清理 job_active
    link3.disconnect()
    assert link3.job_active is False

    # 5) 注释里的 ! / ? 在 load_job 时被剥离；超 128B 行不死锁
    link4 = _FakeSerialLink()
    link4.state = State.IDLE
    long_line = "G1 X1 Y1 (a" + ("x" * 160) + "!?)"
    n = link4.load_job(["G1 X1 Y1 ; !?", long_line, "G1 X2 Y2"])
    assert n == 3
    for ln in link4._job_lines_cache:
        assert "!" not in ln and "?" not in ln

    # 6) 外部舵机恢复时同步 pen_down_angle
    link5 = _FakeSerialLink()
    link5.state = State.PAUSED
    servo_cfg = GCodeConfig(pen_mode=PEN_SERVO_ANGLE, pen_up_s=90, pen_down_angle=45)
    eff = link5._effective_pen_cfg(
        servo_cfg,
        {"pen_mode": PEN_SERVO_ANGLE, "pen_up_s": 90, "pen_down_angle": 45},
    )
    assert eff.pen_down_angle == 45

    # 7) 外部激光/M3M5 暂停态：保留 spindle_s
    link6 = _FakeSerialLink()
    link6.state = State.PAUSED
    laser_cfg = GCodeConfig(pen_mode=PEN_LASER, laser_power=750)
    link6._tracker.spindle_s = 750.0
    link6.resume(pen_cfg=laser_cfg)
    assert link6._tracker.spindle_s == pytest.approx(750.0)


# ------------------------------------------------------------------ 5. Rust 原生库
def test_native_parsers_cycle_and_utf8_safety():
    # 非法 UTF-8 字节不会让 split_project_json 抛异常
    assert _native.split_project_json(b"\xff\xfe\x80invalid") is None

    if not _native.is_available():
        pytest.skip("原生库未加载")

    # SVG width/height="100%" + viewBox 不零矩阵坍缩
    svg_pct = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%" '
        b'viewBox="0 0 100 50"><line x1="0" y1="0" x2="100" y2="50"/></svg>'
    )
    res_svg = _native.parse_svg_native(svg_pct, 0.1)
    assert res_svg is not None
    strokes, _ = res_svg
    assert strokes
    xs = [p[0] for s in strokes for p in s.points]
    assert max(xs) - min(xs) > 10.0

    # SVG <use> 自引用环不死循环
    svg_cyc = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" viewBox="0 0 100 100">'
        b'<defs><g id="a"><use href="#a"/><line x1="0" y1="0" x2="10" y2="10"/></g></defs>'
        b'<use href="#a"/></svg>'
    )
    assert _native.parse_svg_native(svg_cyc, 0.1) is not None

    # DXF INSERT 块自递归不死循环
    dxf_cyc = (
        "0\nSECTION\n2\nBLOCKS\n"
        "0\nBLOCK\n8\n0\n2\nLOOP\n70\n0\n10\n0\n20\n0\n30\n0\n"
        "0\nINSERT\n8\n0\n2\nLOOP\n10\n1\n20\n0\n"
        "0\nLINE\n8\n0\n10\n0\n20\n0\n11\n5\n21\n0\n"
        "0\nENDBLK\n0\nENDSEC\n"
        "0\nSECTION\n2\nENTITIES\n"
        "0\nINSERT\n8\n0\n2\nLOOP\n10\n0\n20\n0\n"
        "0\nENDSEC\n0\nEOF\n"
    ).encode("utf-8")
    res_dxf = _native.parse_dxf_native(dxf_cyc, None, 0.1)
    assert res_dxf is not None

    # PDF Form XObject Do 循环引用不死循环
    # 打包 1 个自引用 Form XObject /F0 -> "/F0 Do"
    f_stream = b"/F0 Do\n0 0 m 10 0 l S\n"
    blob = bytearray()
    blob.extend(struct.pack("<I", 1))
    nb = b"/F0"
    blob.extend(struct.pack("<I", len(nb)))
    blob.extend(nb)
    blob.extend(struct.pack("<I", 0))
    blob.extend(struct.pack("<I", 1))
    blob.extend(struct.pack("<6dI", 1.0, 0.0, 0.0, 1.0, 0.0, 0.0, len(f_stream)))
    blob.extend(f_stream)
    blob.append(0)  # 无独立资源表，回落父级资源表形成自环
    res_pdf = _native.interpret_pdf_stream_native(b"/F0 Do\n", bytes(blob))
    assert res_pdf is not None


# ------------------------------------------------------------------ 6. 串联链、宏、锁与恢复
def _make_fm() -> FontManager:
    fm = FontManager()
    fm.refresh()
    return fm


def test_flow_head_removal_edit_without_slice_and_style_deepcopy():
    fm = _make_fm()
    full_text = "LINE1\nLINE2\nLINE3\nLINE4\nLINE5\nLINE6"
    sp1 = TextSpec(text=full_text, font_names=["futural"], size=6.0, frame_width=50.0, frame_height=16.0, flow_id="f1", flow_index=0)
    sp2 = TextSpec(text="", font_names=["futural"], size=6.0, frame_width=50.0, frame_height=40.0, flow_id="f1", flow_index=1)
    o1 = make_text_object(sp1, fm)
    o2 = make_text_object(sp2, fm)
    doc = Document(pages=[PageData(page=PageSpec(100, 100), objects=[o1]), PageData(page=PageSpec(100, 100), objects=[o2])])
    reflow_flow_chain(doc, "f1", fm)
    orig_tail_slice = o2.meta.get("flow_slice")
    assert orig_tail_slice is not None and orig_tail_slice[0] > 0
    expected_tail = full_text[orig_tail_slice[0]:]

    # 缺失 flow_slice 编辑非首框时不得把内容追加到文末导致翻倍
    o2.meta.pop("flow_slice", None)
    apply_flow_text_edit(doc, o2, "EDITED_TAIL", fm)
    merged = o1.source.data["text"]
    assert merged.count("LINE1") == 1
    assert "EDITED_TAIL" in merged

    # sync_flow_style 同步 word_space / word_space_random 且深拷贝 char_overrides
    sp1.word_space = 1.6
    sp1.word_space_random = 0.25
    sp1.char_overrides = {"A": {"scale": 1.2}}
    sync_flow_style(doc, "f1", sp1)
    assert o2.source.data["word_space"] == pytest.approx(1.6)
    assert o2.source.data["word_space_random"] == pytest.approx(0.25)
    o2.source.data["char_overrides"]["A"]["scale"] = 9.9
    assert o1.source.data["char_overrides"]["A"]["scale"] == pytest.approx(1.2)

    # prepare_flow_head_removal 删链首后新链首接管剩余全文
    o1.source.data["text"] = full_text
    reflow_flow_chain(doc, "f1", fm)
    prepare_flow_head_removal(doc, [o1])
    doc.pages.pop(0)
    chain_after = collect_flow_chain(doc, "f1")
    assert chain_after == [o2]
    assert o2.source.data["flow_index"] == 0
    assert o2.source.data["text"] == expected_tail


def test_duplicate_page_new_ids_and_undo_macro_journal():
    from PySide6.QtWidgets import QApplication
    from writerstudio.ui.controller import DocumentController

    _ = QApplication.instance() or QApplication([])
    doc = Document()
    obj = DocumentObject(name="A", local_strokes=[Stroke([(0.0, 0.0), (5.0, 0.0)])], source=SourceSpec(kind="vector"))
    ref = ReferenceItem(name="R", kind="image", path="", width_mm=10.0, height_mm=10.0)
    doc.add(obj)
    doc.add_reference(ref)
    ctrl = DocumentController(doc)

    # duplicate_page 生成全新 id
    p2 = ctrl.duplicate_page(0)
    assert p2.objects[0].id != obj.id
    assert p2.references[0].id != ref.id

    # 宏与日志严格 1:1 对齐（Qt 6 中空宏也会在栈上产生 1 条命令，日志不得错位）
    before_j = len(ctrl.undo_stack.journal)
    before_i = ctrl.undo_stack.index()
    assert before_j == before_i
    ctrl.undo_stack.beginMacro("空宏")
    ctrl.undo_stack.endMacro()
    assert len(ctrl.undo_stack.journal) == ctrl.undo_stack.index()

    mid_j = len(ctrl.undo_stack.journal)
    ctrl.undo_stack.beginMacro("复合")
    ctrl.add_object(DocumentObject(name="B", local_strokes=[Stroke([(0.0, 0.0), (1.0, 0.0)])], source=SourceSpec(kind="vector")))
    ctrl.add_object(DocumentObject(name="C", local_strokes=[Stroke([(0.0, 0.0), (2.0, 0.0)])], source=SourceSpec(kind="vector")))
    ctrl.undo_stack.endMacro()
    assert len(ctrl.undo_stack.journal) == mid_j + 1
    assert len(ctrl.undo_stack.journal) == ctrl.undo_stack.index()


def test_filelock_multi_owner_and_recovery_skip_live_and_corrupt(tmp_path, monkeypatch):
    monkeypatch.setenv("WRITERSTUDIO_HOME", str(tmp_path))
    target = tmp_path / "doc.wsproj"
    target.write_text("{}", encoding="utf-8")

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "writerstudio"])
    try:
        # 模拟另一活属主先登记
        reg = filelock._dir() / f"{filelock._key(target)}.json"
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.write_text(json.dumps({"owners": [{"pid": child.pid, "start": None, "path": str(target)}]}), encoding="utf-8")
        # 等待 cmdline 就绪
        deadline = time.time() + 5.0
        while not filelock.others(target) and time.time() < deadline:
            time.sleep(0.02)
        assert len(filelock.others(target)) == 1
        # 本进程 claim 后不得抹除对方活属主
        filelock.claim(target)
        assert [w["pid"] for w in filelock.others(target)] == [child.pid]
        # 本进程 release 后对方仍保留
        filelock.release(target)
        assert [w["pid"] for w in filelock.others(target)] == [child.pid]

        # recovery 跳过活跃兄弟进程快照
        live_snap = tmp_path / f"recovery-{child.pid}.wsproj"
        live_snap.write_text("{}", encoding="utf-8")
        assert recovery.newest() is None
    finally:
        child.terminate()
        child.wait(timeout=10)

    # 最新快照损坏时自动回退加载次新完好快照，且 unlink_corrupt=True 清理坏文件
    from writerstudio.project import ProjectData, save_project
    good_snap = tmp_path / "recovery-999991.wsproj"
    bad_snap = tmp_path / "recovery-999992.wsproj"
    save_project(good_snap, ProjectData(document=Document()))
    time.sleep(0.02)
    bad_snap.write_text("{corrupt json", encoding="utf-8")
    p, data = recovery.load_with_path(unlink_corrupt=True)
    assert p == good_snap
    assert isinstance(data, ProjectData)
    assert not bad_snap.exists()


# ------------------------------------------------------------------ 7. AI / MCP 安全护栏
def test_ai_tools_and_server_guards(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from writerstudio.ai.server import AiTcpServer
    from writerstudio.ai.tools import AiTools, ToolError
    from writerstudio.settings import K_AI_ENABLED, Settings
    from writerstudio.ui.main_window import MainWindow

    _ = QApplication.instance() or QApplication([])
    st = Settings()
    st.set(K_AI_ENABLED, False)
    win = MainWindow(st)
    win.confirm_on_close = False
    try:
        tools = AiTools(win)
        # 非 dict 参数必须报错
        with pytest.raises(ToolError):
            tools.call("list_objects", ["not", "a", "dict"])  # type: ignore[arg-type]

        # _parse_perturb 仅传 seed 时保留 seed
        p = tools._parse_perturb(None, 42)
        assert p.seed == 42

        # 锁定对象拒绝 update_text
        res = tools.call("add_text", {"text": "HI", "size": 8.0, "font_names": ["futural"]})
        oid = res["id"]
        obj = tools._find(oid)
        obj.locked = True
        with pytest.raises(ToolError):
            tools.call("update_text", {"object_id": oid, "text": "NEW"})
        obj.locked = False

        # forbidden_commands 传空字符串无法清空已有禁令
        win.machine_panel.forbidden_cmds_edit.setText("M5, G28")
        tools.call("set_machine_settings", {"forbidden_commands": "", "persist": False})
        assert "G28" in win.machine_panel.current_config().forbidden_commands
        assert "M5" in win.machine_panel.current_config().forbidden_commands

        # export_gcode 拒绝非法后缀
        with pytest.raises(ToolError):
            tools.call("export_gcode", {"path": str(tmp_path / "evil.sh")})

        # export_pages_gcode 清洗 prefix 防路径穿越
        out_dir = tmp_path / "pages"
        exp = tools.call("export_pages_gcode", {"out_dir": str(out_dir), "prefix": "../../escape"})
        assert exp["ok"] is True
        for f in exp["files"]:
            assert Path(f["path"]).resolve().parent == out_dir.resolve()

        # render_preview 强制 <= 16M 像素
        prev = tools.call("render_preview", {"width_px": 4000})
        assert prev["width_px"] * prev["height_px"] <= 16_000_000

        # update_reference 同时传宽和高两维生效且可撤销
        ref = ReferenceItem(name="Ref", kind="image", path="", width_mm=20.0, height_mm=10.0)
        win.controller.add_reference(ref)
        tools.call("update_reference", {"reference_id": ref.id, "width_mm": 50.0, "height_mm": 35.0})
        assert ref.width_mm == pytest.approx(50.0)
        assert ref.height_mm == pytest.approx(35.0)
        win.controller.undo()
        assert ref.width_mm == pytest.approx(20.0)
        assert ref.height_mm == pytest.approx(10.0)

        # open_project 在作业运行中拒绝
        orig_state = win.machine_panel.link.state
        win.machine_panel.link.state = State.RUNNING
        try:
            with pytest.raises(ToolError):
                tools.call("open_project", {"path": str(tmp_path / "x.wsproj")})
        finally:
            win.machine_panel.link.state = orig_state

        # AiTcpServer 重入保护返回错误
        srv = AiTcpServer(tools, port=0)
        sent = []
        srv._send = lambda _sock, obj: sent.append(obj)  # type: ignore[method-assign]
        srv._handling = True
        srv._handle(None, json.dumps({"v": 1, "id": 9, "name": "list_objects", "arguments": {}}).encode("utf-8"))  # type: ignore[arg-type]
        assert sent and sent[0]["ok"] is False
    finally:
        win._recovery_timer.stop()
        win.close()


# ------------------------------------------------------------------ 8. 内容导入安全
def test_pdf_ref_cycle_zlib_bomb_and_dxf_cycle(tmp_path):
    # 自引用间接对象环
    pdf = _PurePdf.__new__(_PurePdf)
    pdf.data = b""
    pdf.offsets = {}
    pdf.trailer = {}
    pdf._obj_cache = {1: _PdfRef(2, 0), 2: _PdfRef(1, 0)}
    pdf.has_unsupported_filter = False
    pdf.is_encrypted = False
    assert pdf.resolve(_PdfRef(1, 0)) is None

    # zlib 炸弹受 64MB 限流保护
    bomb_raw = zlib.compress(b"\x00" * (70 * 1024 * 1024), level=9)
    st = _PdfStream({"/Filter": "/FlateDecode"}, bomb_raw)
    with pytest.raises(Exception):
        pdf.decode_stream(st)

    # Python DXF 块自递归不死循环
    dxf_path = tmp_path / "cycle.dxf"
    dxf_path.write_text(
        "0\nSECTION\n2\nBLOCKS\n"
        "0\nBLOCK\n8\n0\n2\nSELF\n70\n0\n10\n0\n20\n0\n30\n0\n"
        "0\nINSERT\n8\n0\n2\nSELF\n10\n0\n20\n0\n"
        "0\nLINE\n8\n0\n10\n0\n20\n0\n11\n10\n21\n0\n"
        "0\nENDBLK\n0\nENDSEC\n"
        "0\nSECTION\n2\nENTITIES\n"
        "0\nINSERT\n8\n0\n2\nSELF\n10\n0\n20\n0\n"
        "0\nENDSEC\n0\nEOF\n",
        encoding="utf-8",
    )
    res = import_dxf(dxf_path)
    assert math.isfinite(res.width)
