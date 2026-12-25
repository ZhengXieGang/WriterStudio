"""Issue #21 与 Issue #22 专项回归测试。

覆盖范围：
* Issue #21：双面 180° 旋转起笔点/回位点守恒、画布原点/红点自动对齐、
  多页批量导出逐页锚点、G-code 预览初始空程与真实起点绿点、发送前自动校准笔位。
* Issue #22：连续短微线段高速流控零饥饿卡顿（支持 Bf 与无 Bf 两种固件）、
  长线段仍维持低规划器深度与低延迟、MachinePanel 拦截高频无用 sent/ok 信号。
"""

from __future__ import annotations

import collections
import math
import re
import time

import pytest
from PySide6.QtWidgets import QApplication

from writerstudio.core.document import (
    DUPLEX_EVEN,
    DUPLEX_NONE,
    Document,
    PageData,
    PageSpec,
    make_static_object,
)
from writerstudio.core.strokes import Stroke
from writerstudio.machine.config import page_to_machine
from writerstudio.machine.gcode_gen import generate_from_document
from writerstudio.machine.gcode_parser import parse_gcode
from writerstudio.machine.profile import MachineProfile
from writerstudio.machine.serial_link import FakeSerial, GrblLink, LinkEvent, State
from writerstudio.machine.start_point import MODE_CANVAS, MODE_REGISTERED, StartPoint
from writerstudio.settings import Settings, _MemoryBackend
from writerstudio.ui.gcode_preview import GCodePreviewDialog
from writerstudio.ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def _wait(pred, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _parse_xy_cmds(lines: list[str], prefix: str) -> list[tuple[float, float]]:
    pat = re.compile(rf"^(?:G90\s+)?{prefix}\s+X([+-]?\d+(?:\.\d+)?)\s+Y([+-]?\d+(?:\.\d+)?)")
    out: list[tuple[float, float]] = []
    for ln in lines:
        m = pat.match(ln.strip())
        if m:
            out.append((float(m.group(1)), float(m.group(2))))
    return out


def _make_issue21_doc() -> Document:
    """构造用户复现规格（121×168 mm，双面偶数页 180° 旋转）。"""
    p1 = PageData(
        page=PageSpec(121.0, 168.0, 10.0),
        objects=[
            make_static_object(
                [Stroke([(10.0, 140.0), (50.0, 140.0), (50.0, 120.0)])],
                name="p1_text",
            )
        ],
    )
    p2 = PageData(
        page=PageSpec(121.0, 168.0, 10.0),
        objects=[
            make_static_object(
                [Stroke([(15.0, 130.0), (65.0, 130.0), (65.0, 100.0)])],
                name="p2_text",
            )
        ],
    )
    return Document(pages=[p1, p2], current_page_index=0, duplex_rotate_mode=DUPLEX_EVEN)


def test_issue21_duplex_180_keeps_start_return_and_bounds(qapp):
    """偶数页 180° 旋转后首条 G0、结束回位与中止回位均保持在标定起点，笔画落在物理纸框内。"""
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        doc = _make_issue21_doc()
        win.controller.set_document(doc)
        win.machine_panel.config.swap_xy = True
        win.machine_panel.config.invert_x = True
        win.machine_panel.config.invert_y = False
        win.machine_panel._apply_config_to_ui()
        # 同步轴基线（_apply_config_to_ui 屏蔽复选框信号，模拟设置恢复后的基线对齐）
        win._axis_state = win._axis_opts()

        # 物理纸框（swap_xy=True, invert_x=True, page=121x168，左上角校准到 M=(-26.5, 134.6)）
        target_m = (-26.5, 134.6)
        win.machine_panel.start_point = StartPoint(
            mode=MODE_REGISTERED, point=target_m, pen_marker=(0.0, 0.0)
        )
        win._on_machine_config_changed()

        # 1) 第 1 页（不旋转）
        res1 = win._build_gcode(optimize=False)
        g0_1 = _parse_xy_cmds(res1.lines, "G0")
        assert g0_1[0] == pytest.approx(target_m, abs=1e-2)
        assert g0_1[-1] == pytest.approx(target_m, abs=1e-2)

        # 2) 切到第 2 页（旋转 180°），不重校准直接生成
        win.controller.switch_page(1)
        # 画布视角下蓝色机械原点与红点自动切到页面右下角 (121, 0)，轴箭头反向
        origin_pos, xd, yd = win.canvas.machine_origin()
        assert origin_pos == pytest.approx((121.0, 0.0), abs=1e-6)
        assert win.canvas.pen_marker() == pytest.approx((121.0, 0.0), abs=1e-6)
        # 未旋转时（swap_xy=True, invert_x=True）：machine(1,0)->page(0,169) 即 xd=(0,1)，machine(0,1)->page(1,168) 即 yd=(1,0)
        # 旋转 180° 后两个方向向量同时取反：xd=(0,-1), yd=(-1,0)
        assert xd == pytest.approx((0.0, -1.0), abs=1e-6)
        assert yd == pytest.approx((-1.0, 0.0), abs=1e-6)

        res2 = win._build_gcode(optimize=False)
        g0_2 = _parse_xy_cmds(res2.lines, "G0")
        g1_2 = _parse_xy_cmds(res2.lines, "G1")
        assert g0_2[0] == pytest.approx(target_m, abs=1e-2)
        assert g0_2[-1] == pytest.approx(target_m, abs=1e-2)
        # 所有绘制点必须在物理纸框内：[-168 - 26.5, -26.5] × [134.6, 121 + 134.6]
        assert all(-194.6 <= x <= -26.4 and 134.5 <= y <= 255.7 for x, y in g1_2)

        # 中止时 _job_home 同样精确等于标定起点
        fake = FakeSerial()
        win.machine_panel.link._greeting = False
        win.machine_panel.link.connect_backend(fake)
        try:
            win.machine_panel.link.load_job(res2.lines)
            assert win.machine_panel.link._job_home == pytest.approx(target_m, abs=1e-2)
            win.machine_panel.link.abort(return_start=True)
            assert _parse_xy_cmds(fake.out_lines, "G0")[-1] == pytest.approx(target_m, abs=1e-2)
        finally:
            win.machine_panel.link.disconnect()

        # 关闭双面模式后，原点与红点立即还原到左上角 (0, 168)
        win.controller.set_duplex_rotate_mode(DUPLEX_NONE)
        assert win.canvas.machine_origin()[0] == pytest.approx((0.0, 168.0), abs=1e-6)
        assert win.canvas.pen_marker() == pytest.approx((0.0, 168.0), abs=1e-6)
    finally:
        win.close()


def test_issue21_recalibrate_on_rotated_page_matches_canvas_topleft(qapp):
    """在第 2 页把红点放在画布左上角 (0, 168) 并以倒放左上机位校准，落纸与切回第 1 页均守恒。"""
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.set_document(_make_issue21_doc())
        win.machine_panel.config.swap_xy = True
        win.machine_panel.config.invert_x = True
        win.machine_panel.config.invert_y = False
        win.machine_panel._apply_config_to_ui()
        win._axis_state = win._axis_opts()

        win.controller.switch_page(1)
        # 模拟用户在第 2 页画布左上角单击放置起点标记
        win._on_start_marked(0.0, 168.0)
        assert win.canvas.pen_marker() == pytest.approx((0.0, 168.0), abs=1e-6)
        # 倒放本子后，画布左上角对应机器物理位 (-194.5, 255.6)
        m_tl = (-194.5, 255.6)
        win._register_pen_at(m_tl)

        res2 = win._build_gcode(optimize=False)
        g0_2 = _parse_xy_cmds(res2.lines, "G0")
        g1_2 = _parse_xy_cmds(res2.lines, "G1")
        assert g0_2[0] == pytest.approx(m_tl, abs=1e-2)
        assert g0_2[-1] == pytest.approx(m_tl, abs=1e-2)
        assert all(-194.6 <= x <= -26.4 and 134.5 <= y <= 255.7 for x, y in g1_2)

        # 切回第 1 页，验证物理纸框左上角 (0, 168) 仍映射回 (-26.5, 134.6)
        win.controller.switch_page(0)
        s1, off1 = win._start_anchor()
        mx, my = page_to_machine((0.0, 168.0), 168.0, True, True, False)
        assert (mx + off1[0], my + off1[1]) == pytest.approx((-26.5, 134.6), abs=1e-2)
        assert s1 == pytest.approx((121.0, 0.0), abs=1e-2)
    finally:
        win.close()


def test_issue21_canvas_mode_multi_page_and_mcp_anchors(qapp, tmp_path):
    """MODE_CANVAS 下奇偶页包围盒不同，逐页导出与 MCP 导出均各自对齐目标起点。"""
    from writerstudio.ai.tools import AiTools

    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.set_document(_make_issue21_doc())
        win.machine_panel.config.swap_xy = False
        win.machine_panel.config.invert_x = False
        win.machine_panel.config.invert_y = False
        win.machine_panel._apply_config_to_ui()

        target_m = (20.0, 30.0)
        win.machine_panel.start_point = StartPoint(
            mode=MODE_CANVAS, point=target_m, pen_marker=target_m
        )
        # 逐页 _start_anchor 应各自对齐到 target_m
        for idx, rot in ((0, False), (1, True)):
            start, off = win._start_anchor(page_index=idx, rotate_180=rot)
            res = generate_from_document(
                win.controller.doc,
                win._machine_config(),
                optimize=False,
                start_point=start,
                start_offset=off,
                rotate_180=rot,
                page_index=idx,
            )
            g0 = _parse_xy_cmds(res.lines, "G0")
            assert g0[0] == pytest.approx(target_m, abs=1e-2)
            assert g0[-1] == pytest.approx(target_m, abs=1e-2)

        # 验证 MCP export_pages_gcode 对第 2 页同样使用正确锚点
        runner = AiTools(win)
        out_dir = tmp_path / "batch"
        ret = runner.call("export_pages_gcode", {"out_dir": str(out_dir), "pages": [0, 1]})
        assert ret["ok"] is True
        p2_lines = (out_dir / "page_002.gcode").read_text(encoding="utf-8").splitlines()
        g0_p2 = _parse_xy_cmds(p2_lines, "G0")
        assert g0_p2[0] == pytest.approx(target_m, abs=1e-2)
    finally:
        win.close()


def test_issue21_preview_includes_initial_and_return_travels(qapp, monkeypatch):
    """生成预览的空程线须包含起笔点到首笔、末笔到回起点，起点绿点位于真实起笔点。"""
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.set_document(_make_issue21_doc())
        win.machine_panel.config.swap_xy = False
        win.machine_panel.config.invert_x = False
        win.machine_panel.config.invert_y = False
        win.machine_panel.config.return_to_start = True
        win.machine_panel._apply_config_to_ui()

        # 把标记放在 (0, 168) 左上角并校准（与首笔 (10, 140) 明显分离）
        win.machine_panel.start_point = StartPoint(
            mode=MODE_REGISTERED, point=(5.0, 5.0), pen_marker=(0.0, 0.0)
        )
        captured = {}

        def _fake_exec(self):
            captured["start_pos"] = self.preview.start_pos
            captured["travels"] = list(self.preview.travels)
            captured["first_stroke"] = self.preview.strokes[0].points[0]
            return 0

        monkeypatch.setattr(GCodePreviewDialog, "exec", _fake_exec)
        win._generate_preview()

        assert captured["start_pos"] == pytest.approx((0.0, 168.0), abs=1e-6)
        assert captured["start_pos"] != captured["first_stroke"]
        # 第一条空程必须从起笔点出发前往首笔
        assert captured["travels"][0][0] == pytest.approx((0.0, 168.0), abs=1e-6)
        assert captured["travels"][0][1] == pytest.approx(captured["first_stroke"], abs=1e-6)
        # 开启完成后回起点时，最后一条空程必须回到起笔点
        assert captured["travels"][-1][1] == pytest.approx((0.0, 168.0), abs=1e-6)

        # 同时验证外部 G-code 解析也正确给出 initial start_pos
        parsed = parse_gcode("G21\nG90\nG0 X30 Y40\nG1 Z6 F1000\nG1 X50 Y40 F2000\n")
        assert parsed.start_pos == pytest.approx((0.0, 0.0), abs=1e-6)
    finally:
        win.close()


def test_issue21_auto_register_on_send_and_persistence(qapp):
    """开启发送前自动校准笔位后，点击发送先请求实时坐标校准再生成发送，且可持久化。"""
    backend = _MemoryBackend()
    s = Settings(backend=backend)
    win = MainWindow(settings=s)
    win.confirm_on_close = False
    fake = FakeSerial(initial_pos=(33.0, 44.0, 0.0))
    try:
        win.controller.set_document(_make_issue21_doc())
        win.machine_panel.config.swap_xy = False
        win.machine_panel.config.invert_x = False
        win.machine_panel.config.invert_y = False
        win.machine_panel._apply_config_to_ui()

        win.machine_panel.start_point = StartPoint(
            mode=MODE_REGISTERED, point=(1.0, 2.0), pen_marker=(0.0, 0.0)
        )
        win.machine_panel.auto_register_check.setChecked(True)
        win.machine_panel.link._greeting = False
        win.machine_panel.link.connect_backend(fake)

        # 触发发送：应先挂起等待实时笔位，校准到 (33, 44) 后再发送
        win._send_job()
        assert win._auto_register_send_pending is True
        # 处理状态事件并等待作业发送完成
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not _parse_xy_cmds(fake.out_lines, "G0"):
            qapp.processEvents()
            time.sleep(0.01)

        assert win._auto_register_send_pending is False
        assert win.machine_panel.start_point.point == pytest.approx((33.0, 44.0), abs=1e-3)
        g0 = _parse_xy_cmds(fake.out_lines, "G0")
        assert g0 and g0[0] == pytest.approx((33.0, 44.0), abs=1e-2)

        # 切页应清除挂起的自动校准标志，断连亦然
        win._auto_register_send_pending = True
        win.controller.switch_page(1)
        assert win._auto_register_send_pending is False
        win._auto_register_send_pending = True
        win.machine_panel.link.disconnect()
        qapp.processEvents()
        assert win._auto_register_send_pending is False

        # 验证 Settings 持久化 round-trip
        win._persist_settings()
        reloaded = Settings(backend=backend).panel_state()
        assert reloaded["auto_register_on_send"] is True
    finally:
        win.close()


class _ContinuousSpeedGrbl(FakeSerial):
    """按连续插补速度模拟 GRBL 1.1（16 槽规划器 + 128B RX）。"""

    def __init__(self, *, report_bf: bool, planner_cap: int = 16) -> None:
        super().__init__()
        self.report_bf = report_bf
        self.planner_cap = planner_cap
        self.planner: collections.deque[tuple[float, str]] = collections.deque()
        self.rx_hold: collections.deque[tuple[str, float]] = collections.deque()
        self.cur_x = self.cur_y = self.cur_z = 0.0
        self.idle_time = 0.0
        self.starves = 0
        self._was_run = False
        self._last_t = time.monotonic()

    def _seg_time(self, line: str) -> float:
        parts = line.split()
        nx, ny, nz = self.cur_x, self.cur_y, self.cur_z
        f = 8000.0
        for w in parts[1:]:
            if w.startswith("X"):
                nx = float(w[1:])
            elif w.startswith("Y"):
                ny = float(w[1:])
            elif w.startswith("Z"):
                nz = float(w[1:])
            elif w.startswith("F"):
                f = float(w[1:])
        dxy = math.hypot(nx - self.cur_x, ny - self.cur_y)
        dz = abs(nz - self.cur_z)
        self.cur_x, self.cur_y, self.cur_z = nx, ny, nz
        if dxy > 0:
            return max(0.0005, dxy / (f / 60.0))
        if dz > 0:
            return max(0.002, dz / (10000.0 / 60.0))
        return 0.0

    def _tick(self) -> None:
        now = time.monotonic()
        dt = now - self._last_t
        self._last_t = now
        while self.planner and self.planner[0][0] <= now:
            self.planner.popleft()
        while self.rx_hold and len(self.planner) < self.planner_cap:
            ln, st = self.rx_hold.popleft()
            end = max(now, self.planner[-1][0] if self.planner else now) + st
            self.planner.append((end, ln))
            self._in.extend(b"ok\n")
        if self.planner:
            self.state = "Run"
            self._was_run = True
        else:
            if self._was_run:
                self.idle_time += dt
                if self.state == "Run":
                    self.starves += 1
            self.state = "Idle"

    def read(self, size: int = 1) -> bytes:
        self._tick()
        return super().read(size)

    @property
    def in_waiting(self) -> int:
        self._tick()
        return super().in_waiting

    def _on_command(self, line: str) -> None:
        self._tick()
        self.out_lines.append(line)
        if line.startswith(("G0 ", "G1 ")):
            st = self._seg_time(line)
            if len(self.planner) < self.planner_cap:
                now = time.monotonic()
                end = max(now, self.planner[-1][0] if self.planner else now) + st
                self.planner.append((end, line))
                self._in.extend(b"ok\n")
            else:
                self.rx_hold.append((line, st))
        else:
            self._in.extend(b"ok\n")

    def _status_bytes(self) -> bytes:
        self._tick()
        bf = (
            f"|Bf:{max(0, self.planner_cap - len(self.planner))},128"
            if self.report_bf
            else ""
        )
        return (
            f"<{self.state}|MPos:{self.cur_x:.3f},{self.cur_y:.3f},{self.cur_z:.3f}"
            f"{bf}|FS:8000,0>"
        ).encode()


@pytest.mark.parametrize("report_bf", [True, False])
def test_issue22_dense_microsegments_high_throughput_without_starvation(report_bf: bool):
    """大量连续 0.025mm 微线段在 Bf 与无 Bf 固件下均高吞吐完成，不发生 5Hz 饥饿卡顿。"""
    # 模拟 svgbug 第 2 页特征：连续 0.025mm 微线段 @ F8000
    job = ["G21", "G90", "G1 Z5 F10000"] + [
        f"G1 X{i * 0.025:.3f} Y{(i % 2) * 0.015:.3f} F8000" for i in range(1, 501)
    ]
    sim = _ContinuousSpeedGrbl(report_bf=report_bf)
    link = GrblLink()
    link._greeting = False
    link.profile = MachineProfile(
        accel=[3000.0, 3000.0, 1000.0], max_rate=[8000.0, 8000.0, 10000.0]
    )
    link.connect_backend(sim)
    try:
        sim.feed(sim._status_bytes().decode() + "\n")
        assert _wait(lambda: link.status is not None)
        t0 = time.monotonic()
        link.load_job_lines(job)
        assert _wait(lambda: link.progress()[0] == len(job), timeout=2.5)
        elapsed = time.monotonic() - t0
        # 旧版在 report_bf=True 时仅约 72 行/秒（需 ~7s），无 Bf 态仅 20 行/秒（需 ~25s）
        assert elapsed < 1.5
        assert sim.idle_time < 0.2
    finally:
        link.disconnect()


def test_issue22_machine_panel_filters_sent_and_ok_signals(qapp):
    """MachinePanel 不向 Qt 主线程转发高频无用的 sent/ok 信号。"""
    from writerstudio.ui.machine_panel import MachinePanel

    panel = MachinePanel(persist_checkpoint=False)
    received: list[str] = []
    panel.linkEventReceived.connect(lambda ev: received.append(ev.kind))
    try:
        panel._on_link_event_bg(LinkEvent(kind="sent", text="G1 X1 Y1 F8000"))
        panel._on_link_event_bg(LinkEvent(kind="ok", text="ok"))
        panel._on_link_event_bg(LinkEvent(kind="state", text=State.RUNNING.value))
        qapp.processEvents()
        assert "sent" not in received
        assert "ok" not in received
        assert "state" in received
    finally:
        panel.close()


def test_blast_radius_large_bf_and_checkpoint_prologue_no_false_lock():
    """128 槽规划器与断点续写序言在收到 Bf 上报时不得误触发 _initial_unknown_slots。"""
    from writerstudio.machine.checkpoint import JobCheckpoint
    from writerstudio.machine.config import GCodeConfig

    class _BigBfGrbl(FakeSerial):
        def __init__(self, cap: int = 128) -> None:
            super().__init__()
            self.cap = cap
            self.used = 0

        def _status_bytes(self) -> bytes:
            return f"<Run|MPos:0,0,0|Bf:{self.cap - self.used},128|FS:8000,0>".encode()

    # 1) 128 槽规划器上报 used=70
    fake1 = _BigBfGrbl(128)
    link1 = GrblLink()
    link1._greeting = False
    link1.connect_backend(fake1)
    try:
        fake1.feed("<Run|MPos:0,0,0|Bf:128,128|FS:8000,0>\n")
        assert _wait(lambda: link1._planner_capacity == 128)
        link1.load_job_lines([f"G1 X{i * 0.025:.3f} Y0 F8000" for i in range(1, 200)])
        assert _wait(lambda: link1.progress()[0] >= 80, timeout=1.0)
        fake1.used = 70
        fake1.feed("<Run|MPos:0,0,0|Bf:58,128|FS:8000,0>\n")
        time.sleep(0.05)
        assert link1._initial_unknown_slots == 0
        assert _wait(lambda: link1.progress()[0] == 199, timeout=1.5)
    finally:
        link1.disconnect()

    # 2) resume_from_checkpoint 序言期间收到 Bf used=3
    fake2 = _BigBfGrbl(16)
    link2 = GrblLink()
    link2._greeting = False
    link2.connect_backend(fake2)
    try:
        fake2.feed("<Idle|MPos:0,0,0|Bf:16,128|FS:0,0>\n")
        assert _wait(lambda: link2._planner_capacity == 16)
        job_lines = ["G21", "G90", "G0 X10 Y10", "G1 Z5 F10000"] + [
            f"G1 X{10 + i * 0.025:.3f} Y10 F8000" for i in range(1, 50)
        ]
        cp = JobCheckpoint(
            source_name="t",
            lines=job_lines,
            next_index=4,
            total_lines=len(job_lines),
            xy=(10.0, 10.0),
            z=5.0,
            abs_mode=True,
            units_mm=True,
            pen_down=True,
            motion="G1",
            feed=8000.0,
        )
        link2.resume_from_checkpoint(cp, pen_cfg=GCodeConfig())
        fake2.used = 3
        fake2.feed("<Run|MPos:10,10,5|Bf:13,128|FS:8000,0>\n")
        time.sleep(0.05)
        assert link2._initial_unknown_slots == 0
        assert _wait(lambda: link2.progress()[0] == len(job_lines), timeout=1.5)
    finally:
        link2.disconnect()


def test_blast_radius_project_switch_clears_pending_send_flags(qapp):
    """新建或载入项目时必须清除挂起的自动校准与机械原点发送标记。"""
    from writerstudio.project import ProjectData

    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win._auto_register_send_pending = True
        win._origin_job_pending = True
        win._new_project()
        assert win._auto_register_send_pending is False
        assert win._origin_job_pending is False

        win._auto_register_send_pending = True
        win._origin_job_pending = True
        win._apply_project(ProjectData(document=_make_issue21_doc()))
        assert win._auto_register_send_pending is False
        assert win._origin_job_pending is False
    finally:
        win.close()
