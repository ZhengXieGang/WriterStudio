"""P5 机器控制测试：G-code 生成、笔序优化、GRBL 协议、串口流控。"""

from __future__ import annotations

import math
import random
import threading
import time

import pytest

from writerstudio.core.document import Document, PageSpec
from writerstudio.core.sample import make_rect
from writerstudio.core.strokes import Stroke
from writerstudio.core.document import make_static_object
from writerstudio.machine import grbl
from writerstudio.machine.config import (
    PEN_M3M5,
    PEN_M7M9,
    PEN_Z,
    GCodeConfig,
)
from writerstudio.machine.gcode_gen import (
    format_duration,
    generate_from_document,
    generate_gcode,
)
from writerstudio.machine.path_optimizer import (
    draw_length,
    optimize_order,
    total_travel,
)
from writerstudio.machine.serial_link import FakeSerial, GrblLink, State


# ===================================================== GCodeConfig
def test_config_feed_formatting_not_truncated():
    c = GCodeConfig(draw_feed=1500.0, travel_feed=3000.0, pen_z_feed=500.0)
    assert c._ff(1500.0) == "1500"      # 回归：曾误截为 "15"
    assert c._ff(500.0) == "500"


def test_config_coord_formatting():
    c = GCodeConfig(decimals=3)
    assert c._f(1.5) == "1.5"
    assert c._f(2.0) == "2"
    assert c._f(-0.25) == "-0.25"


def test_config_pen_modes():
    # Z 抬笔亦为受控进给（Z 速度升降通用），非 G0 最高速
    assert GCodeConfig(pen_mode=PEN_Z, pen_up_z=0, pen_down_z=2,
                       pen_z_feed=3000).pen_up_lines() == ["G1 Z0 F3000"]
    assert GCodeConfig(pen_mode=PEN_M3M5).pen_up_lines() == ["M5"]
    assert GCodeConfig(pen_mode=PEN_M7M9).pen_up_lines() == ["M9"]
    assert GCodeConfig(pen_mode=PEN_M3M5, pen_down_s=800).pen_down_lines() == ["M3 S800"]


def test_config_pen_modes_param_mapping():
    """四种笔控类型的参数映射齐全（速度/位置/指令各就各位）。"""
    from writerstudio.machine.config import (
        PEN_CUSTOM, PEN_LASER, PEN_SERVO_ANGLE)
    # Stepper：zOn/zOff/zSpeed
    z = GCodeConfig(pen_mode=PEN_Z, pen_down_z=6.0, pen_up_z=0.0,
                    pen_z_feed=12000)
    assert z.pen_down_lines() == ["G1 Z6 F12000"]
    assert z.pen_up_lines() == ["G1 Z0 F12000"]
    # Servo：penDownPos/penUpPos
    sv = GCodeConfig(pen_mode=PEN_SERVO_ANGLE, pen_down_angle=0, pen_up_s=50)
    assert sv.pen_down_lines() == ["M3 S0"]
    assert sv.pen_up_lines() == ["M3 S50"]
    # Laser：laserS / laserPreviewS（预览功率持久化）
    ls = GCodeConfig(pen_mode=PEN_LASER, laser_power=1000,
                     laser_preview_power=100)
    assert ls.pen_down_lines() == ["M3 S1000"]
    assert ls.pen_up_lines() == ["M5"]
    assert ls.laser_preview_power == 100
    # Custom：customOnCode/customOffCode
    cu = GCodeConfig(pen_mode=PEN_CUSTOM,
                     pen_up_command="M5", pen_down_command="M3 S500")
    assert cu.pen_down_lines() == ["M3 S500"]
    assert cu.pen_up_lines() == ["M5"]


def test_config_map_point_scale_mirror_offset():
    c = GCodeConfig(scale=2.0, origin_offset=(10.0, 5.0))
    assert c.map_point((1.0, 2.0)) == (12.0, 9.0)
    c2 = GCodeConfig(mirror_x=True)
    assert c2.map_point((3.0, 4.0)) == (-3.0, 4.0)


def test_config_roundtrip():
    c = GCodeConfig(pen_mode=PEN_M3M5, draw_feed=2000, origin_offset=(5.0, 6.0),
                    header=["G21"], footer=["M5"])
    back = GCodeConfig.from_data(c.to_data())
    assert back.pen_mode == PEN_M3M5
    assert back.origin_offset == (5.0, 6.0)
    assert back.draw_feed == 2000


# ===================================================== G-code 生成
def _two_strokes():
    return [
        Stroke([(0, 0), (10, 0)]),
        Stroke([(0, 5), (10, 5)]),
    ]


def test_generate_basic_structure():
    cfg = GCodeConfig(page_size=(100.0, 80.0))
    r = generate_gcode(_two_strokes(), cfg, optimize=False)
    text = "\n".join(r.lines)
    assert "G21" in r.lines and "G90" in r.lines
    assert text.count("G1 ") >= 2
    # 落笔与抬笔都有（Z 模式两者都是受控进给 G1），按配置的 Z 值判断，
    # 不写死具体数值（默认值会随机器标定调整）；开入笔斜落时落笔行
    # 只到「半压」高度（to_z），不等于 pen_down_z，故只数非抬笔的 Z 行
    up = f"G1 Z{cfg._f(cfg.pen_up_z)}"
    ups = [l for l in r.lines if l.startswith(up + " ")]
    downs = [l for l in r.lines
             if l.startswith("G1 Z") and not l.startswith(up + " ")]
    assert len(ups) >= 1 and len(downs) >= 1


def test_generate_fixed_top_left_mapping():
    # 固定映射：机械原点 = 纸张左上角，机器 y = 纸高 − 文档 y
    r = generate_gcode([Stroke([(0, 5), (10, 5)])],
                       GCodeConfig(page_size=(100.0, 80.0)))
    assert any("Y75" in l for l in r.lines if l.startswith("G1"))


def test_generate_ignores_origin_offset():
    # 固定映射下起点偏移不再影响内容落点（起点只是停笔位）
    r = generate_gcode([Stroke([(0, 0), (10, 0)])],
                       GCodeConfig(origin_offset=(100.0, 50.0),
                                   page_size=(100.0, 80.0)))
    assert any("X0 Y80" in l for l in r.lines)
    assert any("X10 Y80" in l for l in r.lines)
    assert not any("X100" in l for l in r.lines)


def test_generate_empty_returns_header_footer():
    r = generate_gcode([], GCodeConfig())
    assert r.stroke_count == 0
    assert r.lines  # 至少 header/footer


def test_generate_stats():
    r = generate_gcode(_two_strokes(), GCodeConfig(page_size=(100.0, 80.0)),
                       optimize=False)
    assert r.draw_length == pytest.approx(20.0)
    assert r.estimated_seconds > 0


def test_generate_from_document():
    doc = Document(page=PageSpec(297, 210))
    doc.add(make_static_object([make_rect(0, 0, 20, 10)]))
    r = generate_from_document(doc, GCodeConfig())
    assert r.stroke_count >= 1
    assert r.draw_length > 0


def test_generate_skips_invisible():
    doc = Document()
    o = make_static_object([make_rect(0, 0, 5, 5)])
    o.visible = False
    doc.add(o)
    r = generate_from_document(doc, GCodeConfig())
    assert r.stroke_count == 0


def test_format_duration():
    assert format_duration(45) == "45秒"
    assert format_duration(125) == "2分5秒"
    assert format_duration(3700).startswith("1小时")


# ===================================================== 笔序优化
def test_optimize_reduces_travel():
    strokes = [
        Stroke([(0, 0), (1, 0)]),
        Stroke([(50, 0), (51, 0)]),
        Stroke([(2, 0), (3, 0)]),     # 在 0 与 50 之间
    ]
    before = total_travel(strokes)
    ordered = optimize_order(strokes)
    after = total_travel(ordered)
    assert after < before


def test_optimize_allows_reverse():
    strokes = [Stroke([(10, 0), (0, 0)]), Stroke([(11, 0), (21, 0)])]
    ordered = optimize_order(strokes, start=(0, 0), allow_reverse=True)
    # 应从 (0,0) 附近开始，省去折返
    assert ordered[0].points in ([(0, 0), (10, 0)], [(10, 0), (0, 0)])
    assert total_travel(ordered, start=(0, 0)) < total_travel(strokes, start=(0, 0))


def test_optimize_merges_touching():
    a = Stroke([(0, 0), (5, 0)])
    b = Stroke([(5.001, 0), (10, 0)])   # 与 a 相接
    merged = optimize_order([a, b], tolerance=0.1)
    assert len(merged) == 1
    assert draw_length(merged) == pytest.approx(10.0, abs=0.01)


def test_optimize_preserves_total_length():
    strokes = [Stroke([(0, 0), (3, 4)]), Stroke([(10, 0), (13, 0)])]
    l0 = draw_length(strokes)
    l1 = draw_length(optimize_order(strokes))
    assert l1 == pytest.approx(l0)


def test_optimize_empty():
    assert optimize_order([]) == []


# ===================================================== 阅读顺序书写
def _char_groups():
    """两行字，每字一组（组内两条笔画），第一行在上。"""
    strokes, groups = [], []
    gid = 0
    for y in (20.0, 10.0):                 # 第一行在上
        for x in (0.0, 10.0, 20.0):
            strokes.append(Stroke([(x, y), (x + 2, y)], False, "glyph", gid))
            strokes.append(Stroke([(x, y + 2), (x + 2, y + 2)], False, "glyph", gid))
            groups.extend([gid, gid])
            gid += 1
    return strokes, groups


def test_reading_order_writes_char_by_char():
    """阅读顺序：写完一组再写下一组，组内不重排（逐字阅读顺序）。"""
    from writerstudio.machine.path_optimizer import order_reading
    strokes, groups = _char_groups()
    # 打乱输入（先给第二行的组做输入顺序乱序的情况）：把第二行组挪到前面
    shuffled = strokes[6:] + strokes[:6]
    shuffled_groups = groups[6:] + groups[:6]
    out = order_reading(shuffled, shuffled_groups)
    # 输出应按位置重排：第一行（组 0/1/2）在前，第二行（组 3/4/5）在后
    out_groups = [s.group for s in out]
    assert out_groups == sorted(out_groups)          # 组号即阅读顺序
    # 每个组内笔画连续（写完一组再写下一组，不交错）
    seen = []
    for g in out_groups:
        if not seen or seen[-1] != g:
            seen.append(g)
    assert len(seen) == len(set(seen))               # 每组只出现一段


def test_reading_order_keeps_group_on_merge():
    """组内相接笔画合并后仍保留分组号（否则排序会丢归属）。"""
    from writerstudio.machine.path_optimizer import order_reading
    strokes = [Stroke([(0, 0), (5, 0)], False, "glyph", 0),
               Stroke([(5.001, 0), (10, 0)], False, "glyph", 0)]
    out = order_reading(strokes, [0, 0])
    assert len(out) == 1
    assert out[0].group == 0


def test_order_for_writing_falls_back_without_groups():
    """无分组信息时回退到最短空程（图形对象），不报错。"""
    from writerstudio.machine.path_optimizer import order_for_writing
    strokes = [Stroke([(0, 0), (1, 0)]), Stroke([(50, 0), (51, 0)]),
               Stroke([(2, 0), (3, 0)])]
    out = order_for_writing(strokes, groups=None, mode="reading")
    assert len(out) == 3


def test_generate_gcode_reading_order_end_to_end():
    """端到端：文档笔画带分组时，G-code 按阅读顺序书写（不全局乱跳）。"""
    from writerstudio.machine.gcode_gen import generate_from_document
    doc = Document()
    strokes, groups = _char_groups()
    # 拆成三个对象（每个对象即一组，模拟独立的文本块/图形）
    doc.add(make_static_object(strokes[:4], name="第一字"))
    doc.add(make_static_object(strokes[4:8], name="第二字"))
    doc.add(make_static_object(strokes[8:], name="下行"))
    r = generate_from_document(doc, GCodeConfig(order_mode="reading"))
    ys = [float(l.split("Y")[1].split(" ")[0])
          for l in r.lines if l.startswith(("G0 X", "G1 X"))]
    assert ys[0] == 190.0                # 文档 y=20 → 机器 y = 210−20
    assert ys.index(200.0) > 3           # 文档 y=10 的行在较后才能出现


def test_order_mode_roundtrip():
    c = GCodeConfig(order_mode="shortest")
    assert GCodeConfig.from_data(c.to_data()).order_mode == "shortest"
    assert GCodeConfig().order_mode == "reading"     # 默认阅读顺序


# ===================================================== GRBL 协议
def test_parse_status_mpos():
    st = grbl.parse_status("<Idle|MPos:1.000,2.500,0.000|FS:0,0>")
    assert st.state == "Idle"
    assert st.mpos == (1.0, 2.5, 0.0)
    assert st.is_idle


def test_parse_status_wpos_and_fs():
    st = grbl.parse_status("<Run|WPos:10.0,20.0,0.0|FS:500,1000>")
    assert st.state == "Run"
    assert st.wpos == (10.0, 20.0, 0.0)
    assert st.feed == 500.0
    assert st.speed == 1000.0
    assert st.is_running


def test_parse_status_alarm_state():
    st = grbl.parse_status("<Alarm|MPos:0,0,0>")
    assert st.is_alarm


def test_parse_status_invalid():
    assert grbl.parse_status("ok") is None
    assert grbl.parse_status("not a status") is None


def test_classify_lines():
    assert grbl.classify("ok") is grbl.ResponseKind.OK
    assert grbl.classify("error:9") is grbl.ResponseKind.ERROR
    assert grbl.classify("ALARM:1") is grbl.ResponseKind.ALARM
    assert grbl.classify("<Idle|MPos:0,0,0>") is grbl.ResponseKind.STATUS
    assert grbl.classify("$100=80.000") is grbl.ResponseKind.SETTING
    assert grbl.classify("Grbl 1.1h ['$' for help]") is grbl.ResponseKind.VERSION


def test_error_and_alarm_messages():
    assert "9" in grbl.error_message("error:9")
    assert "锁定" in grbl.error_message("error:9")
    assert "1" in grbl.alarm_message("ALARM:1")
    assert grbl.error_message("error:999").startswith("错误 999")


def test_jog_command():
    # 新版固件：$J= + G21 单位（版本感知策略）
    assert grbl.jog_command(10, -5, feed=800) == "$J=G21G91 X10 Y-5 F800"
    assert grbl.jog_command(0, 0, 1, feed=500) == "$J=G21G91 Z1 F500"
    assert grbl.jog_command(1, 0, absolute=True).startswith("$J=G21G90")
    # 旧版固件（<1.1）：退化为普通相对运动
    assert grbl.jog_command(10, feed=800, grbl_version=0.9) == "G21G91 X10 F800"


def test_parse_settings():
    d = grbl.parse_settings(["$0=10", "$100=80.000", "$130=300.000", "ok"])
    assert d[0] == "10"
    assert d[100] == "80.000"
    assert 130 in d


# ===================================================== 串口流控（回环）
def _wait(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


def test_link_connect_and_ok_ack():
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    assert link.connected
    link.send_line("G21")
    assert _wait(lambda: "G21" in fake.out_lines)
    link.disconnect()
    assert fake.closed


def test_link_disconnect_does_not_wait_indefinitely_for_serial_flush():
    class BlockingFlushSerial(FakeSerial):
        def __init__(self):
            super().__init__()
            self.flush_started = threading.Event()
            self.allow_flush = threading.Event()

        def flush(self):
            self.flush_started.set()
            self.allow_flush.wait()

    fake = BlockingFlushSerial()
    link = GrblLink()
    link.connect_backend(fake)
    disconnect_thread = threading.Thread(target=link.disconnect)

    try:
        disconnect_thread.start()
        assert fake.flush_started.wait(timeout=1.0)
        disconnect_thread.join(timeout=1.5)
        assert not disconnect_thread.is_alive()
        assert fake.closed
    finally:
        fake.allow_flush.set()
        if disconnect_thread.is_alive():
            disconnect_thread.join(timeout=1.0)


def test_link_disconnect_does_not_wait_indefinitely_for_serial_close(monkeypatch):
    from writerstudio.machine import serial_link

    monkeypatch.setattr(serial_link, "SERIAL_CLOSE_TIMEOUT", 0.02)

    class BlockingCloseSerial(FakeSerial):
        def __init__(self):
            super().__init__()
            self.close_started = threading.Event()
            self.allow_close = threading.Event()
            self.close_finished = threading.Event()

        def close(self):
            self.close_started.set()
            self.allow_close.wait()
            super().close()
            self.close_finished.set()

    fake = BlockingCloseSerial()
    link = GrblLink()
    link._greeting = False
    link.connect_backend(fake)
    disconnect_thread = threading.Thread(target=link.disconnect)

    try:
        disconnect_thread.start()
        assert fake.close_started.wait(timeout=1.0)
        disconnect_thread.join(timeout=0.5)
        assert not disconnect_thread.is_alive()
        assert not fake.closed
    finally:
        fake.allow_close.set()
        disconnect_thread.join(timeout=1.0)
        assert fake.close_finished.wait(timeout=1.0)


def test_old_reader_cannot_disconnect_reconnected_serial(monkeypatch):
    from writerstudio.machine import serial_link

    monkeypatch.setattr(serial_link, "SERIAL_READER_JOIN_TIMEOUT", 0.02)

    class BlockingReadSerial(FakeSerial):
        def __init__(self):
            super().__init__()
            self.reading = threading.Event()
            self.release_read = threading.Event()
            self.block_once = True

        @property
        def in_waiting(self):
            if self.block_once:
                self.block_once = False
                self.reading.set()
                self.release_read.wait()
                if self.closed:
                    raise OSError("serial closed during read")
            return super().in_waiting

    link = GrblLink()
    link._greeting = False
    old_serial = BlockingReadSerial()
    link.connect_backend(old_serial)
    old_reader = link._thread
    assert old_serial.reading.wait(timeout=1.0)

    try:
        link.disconnect()
        new_serial = FakeSerial()
        link.connect_backend(new_serial)
        old_serial.release_read.set()
        old_reader.join(timeout=1.0)

        assert not old_reader.is_alive()
        assert link._serial is new_serial
        assert not new_serial.closed
    finally:
        old_serial.release_read.set()
        link.disconnect()


def test_link_connect_failure_resets_state():
    """打开串口失败（占用/权限）后状态必须回到「未连接」，不能卡在连接中。"""
    link = GrblLink()
    with pytest.raises(Exception):
        link.connect("/dev/writerstudio-nonexistent-port")
    assert link.state is State.DISCONNECTED
    assert not link.connected


def test_link_progress_before_connect():
    """连接前调用 progress() 不应炸（计数器在 __init__ 就位）。"""
    link = GrblLink()
    assert link.progress() == (0, 0)
    assert link.in_flight_bytes() == 0


def test_link_truncated_status_recovers():
    """状态串缺 '>' 时残片作废，后续正常行不丢失。"""
    fake = FakeSerial()
    link = GrblLink()
    seen = []
    link.set_event_handler(lambda e: seen.append(e.kind) if e.kind == "ok" else None)
    link.connect_backend(fake)
    fake.feed("<Idle|MPos:0.000,0.000,0.000")   # 无 '>'，残缺
    fake.feed("\n")
    link.send_line("G21")
    assert _wait(lambda: "ok" in seen, timeout=3.0)
    link.disconnect()


def test_link_flow_control_respects_buffer():
    """字符计数流控：在途字节数不应超过 RX_BUFFER_SIZE(+正在写的一行)。"""
    fake = FakeSerial()
    link = GrblLink()
    # 本用例专测 RX 128 字节字符计数流控，关闭前瞻时间窗避免无 Bf 的 FakeSerial 被限流
    link.lookahead_seconds = 0.0
    link.connect_backend(fake)
    lines = [f"G1 X{i} Y0 F1500" for i in range(200)]
    link.load_job(lines)
    # 首轮 pump 后，在途应 <= 缓冲上限
    assert link.in_flight_bytes() <= 128 + 32
    # 等待全部完成
    assert _wait(lambda: link.progress()[0] >= len(lines), timeout=5.0)
    link.disconnect()


def test_link_job_completes_and_acks_all():
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    lines = ["G0 X0 Y0", "G1 X10 Y0 F1500", "G0 X0 Y0"]
    link.load_job(lines)
    assert _wait(lambda: link.progress() == (3, 3), timeout=3.0)
    assert link.state is State.IDLE
    link.disconnect()


def test_link_job_clears_stale_g92_offset():
    """发作业前自动清残留工件偏移。

    残留的工件偏移会让烘焙绝对坐标的作业整体错位，Z 偏移还会
    放大落笔深度冲击舵机。G92 用 ``G92.1``；部分固件把偏移持久化
    在 EEPROM 的 G54 里（WCO 非零），须用 ``G10 L2 P1`` 清零。
    """
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.load_job(["G1 X1 Y0 F1500"])
    assert _wait(lambda: link.progress() == (1, 1), timeout=3.0)
    assert "G10 L2 P1 X0 Y0 Z0" in fake.out_lines
    assert "G92.1" in fake.out_lines
    # 两条清理都必须先于作业任务行
    i_job = fake.out_lines.index("G1 X1 Y0 F1500")
    assert fake.out_lines.index("G10 L2 P1 X0 Y0 Z0") < i_job
    assert fake.out_lines.index("G92.1") < i_job
    link.disconnect()


def test_link_job_clears_manual_g92_origin():
    """本会话手工设过 G92 的，作业发送前也必须清掉。

    作业烘焙**绝对机械坐标**，要求工件坐标 ≡ 机械坐标；手工 G92 会让
    每个绝对坐标整体错位，而校准读的是 MPos（不受 G92 影响），重校也
    救不回——只能无条件清理（回归：旧版「尊重手工零点」会让整版错位）。
    """
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.set_origin("XY")
    assert _wait(lambda: "G92 XY0" in fake.out_lines)
    link.load_job(["G1 X1 Y0 F1500"])
    assert _wait(lambda: link.progress() == (1, 1), timeout=3.0)
    i_job = fake.out_lines.index("G1 X1 Y0 F1500")
    assert fake.out_lines.index("G10 L2 P1 X0 Y0 Z0") < i_job
    assert fake.out_lines.index("G92.1") < i_job
    link.disconnect()


def test_link_syncs_external_hold_state():
    """控制器在软件之外进入 Hold 时必须可见（否则界面误报空闲、作业不执行）。"""
    fake = FakeSerial()
    fake.state = "Hold:0"                   # 轮询也会回报同一状态
    link = GrblLink()
    link.connect_backend(fake)
    fake.feed("<Hold:0|MPos:0.000,0.000,0.000|FS:0,0|Pn:XY>\n")
    assert _wait(lambda: link.state is State.PAUSED, timeout=2.0)
    # 恢复：发 ~ 后控制器回报 Idle → 状态回到空闲
    link.resume()
    fake.state = "Idle"
    assert _wait(lambda: link.state is State.IDLE, timeout=2.0)
    link.disconnect()


def test_link_syncs_external_alarm_state():
    fake = FakeSerial()
    fake.state = "Alarm"
    link = GrblLink()
    link.connect_backend(fake)
    fake.feed("<Alarm|MPos:0.000,0.000,0.000>\n")
    assert _wait(lambda: link.state is State.ALARM, timeout=2.0)
    link.disconnect()


def test_link_ignores_transient_idle_during_job():
    """作业进行中的瞬时 Idle 不得把 RUNNING 打回空闲。"""
    fake = FakeSerial(simulate_full=True)   # 不发 job 行，保持「进行中」
    link = GrblLink()
    link.connect_backend(fake)
    link.load_job(["G1 X1 Y0 F1500"])
    assert link.state is State.RUNNING
    fake.feed("<Idle|MPos:0.000,0.000,0.000>\n")
    time.sleep(0.2)
    assert link.state is State.RUNNING
    link.disconnect()


def test_link_abort_resumes_offset_clearing():
    """软复位后固件从 EEPROM 还原 G92——中止后的下一次作业要重新清理。"""
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.set_origin("XY")
    assert _wait(lambda: "G92 XY0" in fake.out_lines)
    link.abort()
    link.load_job(["G1 X1 Y0 F1500"])
    assert _wait(lambda: link.progress() == (1, 1), timeout=3.0)
    assert "G92.1" in fake.out_lines
    link.disconnect()


def test_link_reports_error_but_continues():
    fake = FakeSerial(responses={"G1 X1 Y1": "error:9"})
    events = []
    link = GrblLink(on_event=lambda e: events.append(e))
    link.connect_backend(fake)
    link.load_job(["G1 X1 Y1", "G1 X2 Y2"])
    assert _wait(lambda: link.progress()[0] >= 2, timeout=3.0)
    errors = [e for e in events if e.kind == "error"]
    assert errors and "9" in errors[0].text
    link.disconnect()


def test_link_alarm_sets_state():
    fake = FakeSerial(responses={"G0 X0 Y0": "ALARM:1"})
    link = GrblLink()
    link.connect_backend(fake)
    link.load_job(["G0 X0 Y0"])
    assert _wait(lambda: link.state is State.ALARM, timeout=3.0)
    link.disconnect()


def test_link_pause_and_resume():
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.load_job([f"G1 X{i} Y0" for i in range(50)])
    link.pause()
    assert link.state is State.PAUSED
    # 暂停期间 ! 实时字符已发出（不进入 out_lines）
    link.resume()
    assert link.state is State.RUNNING
    assert _wait(lambda: link.progress()[0] >= 50, timeout=5.0)
    link.disconnect()


def test_link_abort_clears_queue():
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.load_job([f"G1 X{i} Y0" for i in range(100)])
    link.abort()
    assert link.state is State.IDLE
    link.disconnect()


def test_link_status_poll_from_fake():
    fake = FakeSerial(initial_pos=(12.0, 34.0, 0.0))
    statuses = []
    link = GrblLink(on_event=lambda e: statuses.append(e) if e.kind == "status" else None)
    link.connect_backend(fake)
    link.request_status()
    assert _wait(lambda: len(statuses) > 0, timeout=2.0)
    assert link.status.mpos[0] == pytest.approx(12.0)
    link.disconnect()


def test_link_jog_and_home_sent():
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.jog(10, 0, feed=1000)
    link.home()
    link.set_origin("XY")
    assert _wait(lambda: any(l.startswith("$J") for l in fake.out_lines))
    assert any(l == "$H" for l in fake.out_lines)
    assert any(l == "G92 XY0" for l in fake.out_lines)
    link.disconnect()


def test_link_goto_clears_work_offset_first():
    """手动绝对移动（移动笔到标记起点）前也要清工件偏移。

    固件 G54 残留偏移会让 G0 绝对坐标整体错位——笔被移动到错误的物理点位
    （WCO 非零时尤甚，正是「移动到错误点位」类故障的常见根因）。
    """
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.goto(100.0, 80.0, feed=2000)
    assert _wait(lambda: any(l.startswith("G0 G90 X100 Y80") for l in fake.out_lines))
    assert "G10 L2 P1 X0 Y0 Z0" in fake.out_lines
    assert "G92.1" in fake.out_lines
    # 清零必须先于移动
    i_move = next(i for i, l in enumerate(fake.out_lines) if l.startswith("G0"))
    assert fake.out_lines.index("G10 L2 P1 X0 Y0 Z0") < i_move
    link.disconnect()


def test_link_goto_clears_manual_origin():
    """手工 G92 后的绝对移动也要先清偏移（理由同作业：绝对坐标 =
    机械坐标，偏移只会把笔送到错误点位，且校准无法察觉）。"""
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.set_origin("XY")
    assert _wait(lambda: "G92 XY0" in fake.out_lines)
    link.goto(50.0, 40.0)
    assert _wait(lambda: any(l.startswith("G0") for l in fake.out_lines))
    assert "G10 L2 P1 X0 Y0 Z0" in fake.out_lines
    assert "G92.1" in fake.out_lines
    i_move = next(i for i, l in enumerate(fake.out_lines)
                  if l.startswith("G0"))
    assert fake.out_lines.index("G92.1") < i_move
    link.disconnect()


def test_link_disconnected_state():
    link = GrblLink()
    assert link.state is State.DISCONNECTED
    assert not link.connected
    with pytest.raises(ConnectionError):
        link.send_line("G21")


# ---------------------------------------------------------------------------
# 扩展能力（ESP32 固件扩展响应、单步、收尾等）
# ---------------------------------------------------------------------------
def test_parse_version():
    assert grbl.parse_version("Grbl 1.1h ['$' for help]") == pytest.approx(1.1)
    assert grbl.parse_version("Grbl 0.9j ['$' for help]") == pytest.approx(0.9)
    assert grbl.parse_version("ok") is None


def test_parse_version_esp32_bracket_format():
    """ESP32 定制固件的 [VER:] 版本行。"""
    line = "[VER:1.1.202220207:]"
    assert grbl.parse_version(line) == pytest.approx(1.1)
    assert grbl.classify(line) is grbl.ResponseKind.VERSION
    assert grbl.parse_version("[OPT:PHBS]") is None


def test_parse_firmware_info():
    info = grbl.parse_firmware_info("[VER:1.1.202220207:]")
    assert info.get("version") == "1.1.202220207:"
    assert grbl.parse_firmware_info("[OPT:PHBS]").get("options") == "PHBS"
    assert grbl.parse_firmware_info(
        "[MSG:Using machine:TestWriter]").get("machine") == "TestWriter"
    assert grbl.parse_firmware_info("[MSG:Mode=BT:Name=x]").get("message") \
        == "Mode=BT:Name=x"
    assert grbl.parse_firmware_info("ok") == {}


def test_link_detects_esp32_version():
    """连接后收到 [VER:] 行应记录 grbl_version（供版本感知 jog 与 UI 显示）。"""
    fake = FakeSerial(responses={"$I": "[VER:1.1.202220207:]"})
    link = GrblLink()
    versions = []
    link.set_event_handler(
        lambda e: versions.append(e.text) if e.kind == "version" else None)
    link.connect_backend(fake)
    assert _wait(lambda: link.grbl_version is not None, timeout=3.0)
    assert link.grbl_version == pytest.approx(1.1)
    assert versions and versions[0] == "[VER:1.1.202220207:]"
    link.disconnect()


def test_legacy_status_format():
    """旧版逗号格式状态串（新旧两种格式都兼容）。"""
    st = grbl.parse_status("<Idle,MPos:1.500,2.500,0.000,WPos:0.000,0.000,0.000>")
    assert st is not None
    assert st.state == "Idle"
    assert st.mpos == pytest.approx((1.5, 2.5, 0.0))


def test_esp_response_classify():
    assert grbl.classify("[ESP410]ok") is grbl.ResponseKind.ESP
    assert grbl.parse_esp_response("[ESP410]some,payload") == (410, "some,payload")


def test_new_commands():
    assert grbl.sleep_command() == "$SLP"
    assert grbl.build_info_command() == "$I"
    assert grbl.return_to_start_command() == "G90 G0 X0 Y0 F3000"
    assert grbl.set_origin_offset_command(10, 20) == "G92 X10 Y20 Z0"
    assert grbl.dwell_command(0.2) == "G4 P0.2"


def test_parse_settings_with_comments():
    d = grbl.parse_settings_comments(["$110=18000.000 (x rate, mm/min)", "ok"])
    assert d[110] == ("18000.000", "x rate, mm/min")


def test_link_version_capture_and_jog():
    fake = FakeSerial()
    versions = []
    link = GrblLink(on_event=lambda e: versions.append(e) if e.kind == "version" else None)
    link.connect_backend(fake)
    fake.feed("Grbl 1.1h ['$' for help]\n")
    assert _wait(lambda: link.grbl_version is not None)
    link.jog(5, 0, feed=900)
    assert _wait(lambda: any(l.startswith("$J=G21G91") for l in fake.out_lines))
    link.disconnect()


def test_link_single_step_mode():
    fake = FakeSerial(simulate_full=True)   # 不自动回 ok：手动逐条确认
    link = GrblLink()
    link.connect_backend(fake)
    link.single_step = True
    lines = [f"G1 X{i}" for i in range(10)]
    link.load_job_lines(lines)
    time.sleep(0.15)

    def n_job():
        return len([l for l in fake.out_lines if l.startswith("G1 X")])

    # 单步：清理行逐个发送，作业行在清理行全部确认前不得发出
    assert len([l for l in fake.out_lines if l.startswith("G10 L2")]) == 1
    assert n_job() == 0
    fake.feed("ok\n"); time.sleep(0.15)     # 确认 G10 → 发 G92.1
    assert n_job() == 0
    fake.feed("ok\n"); time.sleep(0.15)     # 确认 G92.1 → 发第 1 条作业行
    assert n_job() == 1
    fake.feed("ok\n"); time.sleep(0.15)     # 每确认一条才补发下一条
    assert n_job() == 2
    link.disconnect()


def test_link_pause_injects_pen_up():
    from writerstudio.machine.config import GCodeConfig, PEN_SERVO_ANGLE
    cfg = GCodeConfig(pen_mode=PEN_SERVO_ANGLE, pen_up_s=50, pen_down_angle=10)
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.load_job_lines([f"G1 X{i}" for i in range(50)])
    assert _wait(lambda: len(fake.out_lines) >= 3)
    link.pause(pen_cfg=cfg, use_hold=False)
    # 抬笔指令（M3 S50）应被注入并在缓冲允许后发出
    assert _wait(lambda: any(l == "M3 S50" for l in fake.out_lines), timeout=2.0)
    n_at_pause = len(fake.out_lines)
    time.sleep(0.15)
    # 暂停后作业行不再推进（只多出注入行）
    assert len(fake.out_lines) <= n_at_pause + 1
    link.resume()
    assert _wait(lambda: any(l == "M3 S10" for l in fake.out_lines), timeout=2.0)
    link.disconnect()


def test_link_abort_pens_up_and_returns():
    cfg = GCodeConfig(pen_mode=PEN_M3M5, pen_down_s=1000)
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.load_job_lines([f"G1 X{i}" for i in range(50)])
    assert _wait(lambda: len(fake.out_lines) >= 3)
    link.abort(pen_cfg=cfg, return_start=True)
    assert _wait(lambda: any(l == "M5" for l in fake.out_lines), timeout=2.0)
    assert _wait(lambda: any(l.startswith("G90 G0 X0 Y0") for l in fake.out_lines),
                 timeout=2.0)
    link.disconnect()


def test_link_abort_returns_to_job_home():
    """「回起点」应回作业实际书写起点（首个 G0 定位点），而非机器零点。"""
    cfg = GCodeConfig(pen_mode=PEN_M3M5)
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.load_job_lines(["G0 X30 Y20"] + [f"G1 X{i}" for i in range(50)])
    assert _wait(lambda: len(fake.out_lines) >= 3)
    link.abort(pen_cfg=cfg, return_start=True)
    assert _wait(lambda: any(l == "G90 G0 X30 Y20 F3000" for l in fake.out_lines),
                 timeout=2.0)
    link.disconnect()


def test_link_pause_when_idle_is_noop():
    """空闲时误点暂停/继续：不能注入落笔（激光等于点亮）也不能进 PAUSED。"""
    from writerstudio.machine.config import GCodeConfig, PEN_LASER
    cfg = GCodeConfig(pen_mode=PEN_LASER, laser_power=900)
    fake = FakeSerial()
    link = GrblLink()
    link.connect_backend(fake)
    link.pause(pen_cfg=cfg, use_hold=False)
    link.resume()
    time.sleep(0.1)
    assert link.state is not State.PAUSED
    assert not any("M3" in l or "M5" in l for l in fake.out_lines)
    link.disconnect()


def test_link_job_done_event():
    fake = FakeSerial()
    done = []
    link = GrblLink(on_event=lambda e: done.append(1) if e.kind == "job_done" else None)
    link.connect_backend(fake)
    link.load_job_lines(["G0 X0", "G1 X10", "G1 X0"])
    assert _wait(lambda: done, timeout=5.0)
    link.disconnect()


def test_link_job_done_waits_for_motion():
    """全部 ack ≠ 机械停稳：状态仍是 Run 时不得宣布完成，回 Idle 后才发。"""
    fake = FakeSerial()
    fake.state = "Run"            # 模拟机械还在走
    done = []
    link = GrblLink(on_event=lambda e: done.append(1) if e.kind == "job_done" else None)
    link.connect_backend(fake)
    link.load_job_lines(["G1 X10", "G1 X0"])
    assert _wait(lambda: link.progress() == (2, 2), timeout=5.0)
    time.sleep(0.8)               # ack 完了，状态还在 Run
    assert not done
    fake.state = "Idle"           # 机械停下 → 完成事件到来
    assert _wait(lambda: done, timeout=5.0)
    link.disconnect()


def test_gcode_pen_modes_and_delays():
    from writerstudio.machine.gcode_gen import generate_gcode
    from writerstudio.machine.config import PEN_SERVO_ANGLE, PEN_LASER
    stroke = Stroke([(0, 0), (10, 0)])

    cfg = GCodeConfig(pen_mode=PEN_SERVO_ANGLE, pen_up_s=50, pen_down_angle=10,
                      pen_on_delay=0.2, pen_off_delay=0.1,
                      page_size=(100.0, 80.0))
    r = generate_gcode([stroke], cfg, optimize=False)
    assert "M3 S50" in r.lines          # 抬笔 = 角度 50
    assert "M3 S10" in r.lines          # 落笔 = 角度 10
    assert "G4 P0.2" in r.lines         # 落笔后等待
    assert "G4 P0.1" in r.lines         # 抬笔前等待

    cfg = GCodeConfig(pen_mode=PEN_LASER, laser_power=800,
                      page_size=(100.0, 80.0))
    r = generate_gcode([stroke], cfg, optimize=False)
    assert "M3 S800" in r.lines
    assert "M5" in r.lines


def test_gcode_custom_start_end_and_return():
    from writerstudio.machine.gcode_gen import generate_gcode
    stroke = Stroke([(0, 0), (10, 0)])
    cfg = GCodeConfig(custom_start_gcode="M3 S0;G4 P0.5",
                      custom_end_gcode="M5",
                      return_to_start=True, page_size=(100.0, 80.0))
    r = generate_gcode([stroke], cfg, optimize=False)
    assert "M3 S0" in r.lines and "G4 P0.5" in r.lines
    idx_draw = next(i for i, ln in enumerate(r.lines) if ln.startswith("G1 X10"))
    assert r.lines.index("M3 S0") < idx_draw
    assert "M5" in r.lines
    assert "G90 G0 X0 Y80" in r.lines   # 回到首笔画机器起点 (0, 80)


def test_gcode_end_returns_to_park_point():
    """start_point 是写之前的停笔位（文档坐标经固定映射），完成后回到那里。"""
    from writerstudio.machine.gcode_gen import generate_gcode
    stroke = Stroke([(0, 0), (10, 0)])
    cfg = GCodeConfig(page_size=(100.0, 80.0), return_to_start=True)
    r = generate_gcode([stroke], cfg, optimize=False, start_point=(30.0, 40.0))
    assert "G0 X30 Y40" in r.lines            # 先移动到停笔位
    assert "G90 G0 X30 Y40" in r.lines        # 完成后回停笔位

    cfg = GCodeConfig(page_size=(100.0, 80.0), return_to_start=False)
    r = generate_gcode([stroke], cfg, optimize=False)
    assert "G90 G0 X30 Y40" not in r.lines


def test_gcode_simplify_reduces_points():
    """抽稀：共线密集点合并、首尾保留、0=关闭。"""
    from writerstudio.machine.gcode_gen import generate_gcode
    pts = [(i * 0.1, (0.01 if i % 2 else -0.01)) for i in range(100)]
    pts[-1] = (10.0, 5.0)
    stroke = Stroke(pts)
    ps = {"page_size": (100.0, 80.0)}
    r_off = generate_gcode([stroke], GCodeConfig(simplify_mm=0.0, **ps),
                           optimize=False)
    r_on = generate_gcode([stroke], GCodeConfig(simplify_mm=0.5, **ps),
                          optimize=False)
    assert r_on.point_count < r_off.point_count
    # 首尾点必须保留
    assert any("G0 X0" in ln for ln in r_on.lines)
    assert any(ln.startswith("G1 X10 Y75") for ln in r_on.lines)


# ===================================================== 页面旋转的等价轴映射
def test_with_page_rotated_zero_turns_is_identity():
    cfg = GCodeConfig(origin_corner="left-top", swap_xy=True,
                      page_size=(297.0, 210.0))
    new = cfg.with_page_rotated(0, (297.0, 210.0), (297.0, 210.0))
    assert new.origin_corner == "left-top"
    assert new.swap_xy and not new.invert_x and not new.invert_y


def test_with_page_rotated_equivalent_mapping():
    """旋转后映射必须与原映射描述同一物理注册：任意同一点机器坐标不变。"""
    old_size = (297.0, 210.0)
    new_size = (210.0, 297.0)
    cfg = GCodeConfig(origin_corner="left-top", page_size=old_size)
    new = cfg.with_page_rotated(1, old_size, new_size)
    assert (new.origin_corner, new.swap_xy, new.invert_x, new.invert_y) == \
        ("right-top", True, True, False)
    to_old = lambda x, y: (new_size[1] - y, x)   # 新页面坐标 → 旧页面坐标
    for x, y in ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (155.5, 88.25)):
        ax, ay = new.map_axis(x, y)
        bx, by = cfg.map_axis(*to_old(x, y))
        assert abs(ax - bx) < 1e-9 and abs(ay - by) < 1e-9


def test_with_page_rotated_round_trip_restores_state():
    """顺时针转 90° 再逆时针转回来，轴映射应还原（逐点映射等价）。

    注：none 与 left-bottom 在 map_axis 中等价（都不做角落平移），往返后
    落到等价类内的哪个代表均可，但映射本身必须逐点一致。
    """
    old_size = (297.0, 210.0)
    mid_size = (210.0, 297.0)
    cfg = GCodeConfig(origin_corner="left-bottom", swap_xy=True,
                      invert_y=True, page_size=old_size)
    back = cfg.with_page_rotated(1, old_size, mid_size) \
              .with_page_rotated(3, mid_size, old_size)
    for x, y in ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (150.0, 77.0)):
        ax, ay = cfg.map_axis(x, y)
        bx, by = back.map_axis(x, y)
        assert abs(ax - bx) < 1e-9 and abs(ay - by) < 1e-9
    assert back.swap_xy == cfg.swap_xy
    assert back.invert_x == cfg.invert_x
    assert back.invert_y == cfg.invert_y


# ===================================================== 笔序优化性能重构的等价性
def _bruteforce_optimize(strokes, start=None, allow_reverse=True,
                         tolerance=0.2):
    """重构前的逐对扫描参考实现（语义基准，用于对拍）。"""
    from writerstudio.machine.path_optimizer import _merge_touching
    items = [s.clone() for s in strokes if len(s.points) >= 2]
    if not items:
        return []
    merged = _merge_touching(items, tolerance)
    cur = start if start is not None else merged[0].points[0]
    remaining = list(merged)
    ordered = []
    while remaining:
        best_i, best_d, best_rev = -1, math.inf, False
        for i, s in enumerate(remaining):
            d_start = ((cur[0] - s.points[0][0]) ** 2
                       + (cur[1] - s.points[0][1]) ** 2)
            if d_start < best_d:
                best_d, best_i, best_rev = d_start, i, False
            if allow_reverse:
                d_end = ((cur[0] - s.points[-1][0]) ** 2
                         + (cur[1] - s.points[-1][1]) ** 2)
                if d_end < best_d:
                    best_d, best_i, best_rev = d_end, i, True
        if best_i < 0:
            break
        s = remaining.pop(best_i)
        if best_rev:
            s = Stroke(list(reversed(s.points)), s.closed, s.role, s.group)
        ordered.append(s)
        cur = s.points[-1]
    return ordered


def _random_layout(rng, n):
    """随机散布的 2~3 点折线（含少量共点/相接，制造并列与合并机会）。"""
    out = []
    for _ in range(n):
        x = rng.randrange(0, 60)
        y = rng.randrange(0, 60)
        pts = [(x, y), (x + rng.randrange(1, 5), y + rng.randrange(-2, 3))]
        if rng.random() < 0.5:
            pts.append((pts[-1][0] + rng.randrange(1, 4),
                        pts[-1][1] + rng.randrange(-2, 3)))
        out.append(Stroke(pts))
    return out


def test_optimize_order_matches_bruteforce():
    """网格加速的最近邻与逐对扫描在随机布局上输出完全一致。"""
    rng = random.Random(20260913)
    for trial in range(30):
        strokes = _random_layout(rng, rng.randrange(2, 60))
        start = (rng.randrange(0, 60), rng.randrange(0, 60))
        allow_rev = trial % 2 == 0
        got = optimize_order(strokes, start=start, allow_reverse=allow_rev)
        want = _bruteforce_optimize(strokes, start=start,
                                    allow_reverse=allow_rev)
        assert [(s.points, s.closed) for s in got] == \
               [(s.points, s.closed) for s in want], f"trial={trial}"


def test_merge_touching_matches_bruteforce():
    """网格加速的相接合并与逐个扫描版输出完全一致。"""
    from writerstudio.machine.path_optimizer import _merge_touching

    def bruteforce_merge(slist, tolerance):
        tol2 = tolerance * tolerance
        open_strokes = [s for s in slist if not s.closed]
        closed = [s for s in slist if s.closed]
        used = [False] * len(open_strokes)
        result = []
        for i, s in enumerate(open_strokes):
            if used[i]:
                continue
            used[i] = True
            chain = list(s.points)
            extended = True
            while extended:
                extended = False
                for j, t in enumerate(open_strokes):
                    if used[j]:
                        continue
                    if (chain[-1][0] - t.points[0][0]) ** 2 + \
                            (chain[-1][1] - t.points[0][1]) ** 2 <= tol2:
                        chain.extend(t.points[1:])
                        used[j] = True
                        extended = True
                        break
                    if (chain[-1][0] - t.points[-1][0]) ** 2 + \
                            (chain[-1][1] - t.points[-1][1]) ** 2 <= tol2:
                        chain.extend(list(reversed(t.points))[1:])
                        used[j] = True
                        extended = True
                        break
            result.append(Stroke(chain, False, s.role, s.group))
        result.extend(closed)
        return result

    rng = random.Random(42)
    for trial in range(30):
        slist = _random_layout(rng, rng.randrange(2, 50))
        got = _merge_touching([s.clone() for s in slist], 0.3)
        want = bruteforce_merge([s.clone() for s in slist], 0.3)
        assert [(s.points, s.closed) for s in got] == \
               [(s.points, s.closed) for s in want], f"trial={trial}"


def test_optimize_order_large_input_fast():
    """千笔级自由手绘排笔序应在几十毫秒级（原 O(n²) 要数秒，界面冻结）。"""
    rng = random.Random(7)
    strokes = _random_layout(rng, 3000)
    t0 = time.perf_counter()
    out = optimize_order(strokes, start=(30, 30))
    dt = time.perf_counter() - t0
    # 相接笔画会被合并，输出条数以逐对扫描参考实现为准
    want = _bruteforce_optimize(strokes, start=(30, 30))
    assert len(out) == len(want)
    assert dt < 0.5, f"optimize_order 3000 笔耗时 {dt*1e3:.0f}ms"


# ===================================================== 单次抬/落笔测试指令
def test_pen_test_lines_and_link_pen_up_down():
    """单次落笔测试与抬笔：Z 模式带 G90 绝对坐标，激光模式仅用预览功率。"""
    from writerstudio.machine.config import (
        PEN_LASER,
        PEN_SERVO_ANGLE,
        PEN_Z,
    )
    from writerstudio.machine.serial_link import FakeSerial, GrblLink

    # Z 轴模式（含 C1 签名笔架负向 Z 下压场景）
    z_cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=-3.0,
                        pen_z_feed=3000.0)
    assert z_cfg.pen_test_down_lines() == ["G1 G90 Z-3 F3000"]
    assert z_cfg.pen_test_down_lines(to_z=-2.5) == ["G1 G90 Z-2.5 F3000"]
    assert z_cfg.pen_test_up_lines() == ["G1 G90 Z0 F3000"]

    # 激光模式：测试时绝不发满功率，必须降到预览功率
    laser_cfg = GCodeConfig(pen_mode=PEN_LASER, laser_power=1000,
                            laser_preview_power=45)
    assert laser_cfg.pen_test_down_lines() == ["M3 S45"]
    assert laser_cfg.pen_test_up_lines() == ["M5"]

    # 舵机角度模式
    servo_cfg = GCodeConfig(pen_mode=PEN_SERVO_ANGLE,
                            pen_down_angle=85, pen_up_s=20)
    assert servo_cfg.pen_test_down_lines() == ["M3 S85"]
    assert servo_cfg.pen_test_up_lines() == ["M3 S20"]

    # 通过 GrblLink 实际下发到串口
    fake = FakeSerial()
    link = GrblLink()
    link._greeting = False
    link.connect_backend(fake)
    try:
        assert link.pen_down(z_cfg) == ["G1 G90 Z-3 F3000"]
        assert link.pen_up(z_cfg) == ["G1 G90 Z0 F3000"]
        assert "G1 G90 Z-3 F3000" in fake.out_lines
        assert "G1 G90 Z0 F3000" in fake.out_lines
    finally:
        link.disconnect()


# ===================================================== 自由暂停 / 断点续写
def test_link_pause_stays_paused_through_run_idle_jog_status_polls():
    """暂停后控制器回报 Run/Idle/Jog 均不得覆盖 PAUSED，仅 Alarm 可打断。"""
    cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0,
                      pen_z_feed=12000.0)
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.connect_backend(fake)
    try:
        link.load_job_lines([
            "G21", "G90", "G1 Z0 F12000", "G0 X10 Y10",
            "G1 Z6 F12000", "G1 X20 Y10 F4400", "G1 X30 Y10 F4400",
        ])
        link.pause(pen_cfg=cfg)
        assert link.state is State.PAUSED
        assert link.is_paused
        for raw in (
            "<Run|MPos:15.000,10.000,6.000|FS:4400,0>\n",
            "<Idle|MPos:20.000,10.000,0.000|FS:0,0>\n",
            "<Jog|MPos:35.000,10.000,0.000|FS:2500,0>\n",
        ):
            fake.feed(raw)
            time.sleep(0.05)
            assert link.state is State.PAUSED
            assert link.is_paused
        # 报警具有最高优先级，必须能打断暂停
        fake.feed("<Alarm|MPos:35.000,10.000,0.000>\n")
        assert _wait(lambda: link.state is State.ALARM, timeout=2.0)
        assert not link.is_paused
    finally:
        link.disconnect()


def test_link_multiple_free_pause_and_resume_preserves_exact_order():
    """自由多次暂停/继续：落笔处暂停抬笔再落回，空程处暂停不误落笔，全序零丢行零重复。"""
    cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0,
                      pen_z_feed=12000.0)
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    link.connect_backend(fake)
    job = [
        "G21",
        "G90",
        "G1 Z0 F12000",
        "G0 X10 Y10",
        "G1 Z6 F12000",
        "G1 X20 Y10 F4400",
        "G1 X30 Y10 F4400",
        "G1 Z0 F12000",
        "G0 X10 Y20",
        "G1 Z6 F12000",
        "G1 X20 Y20 F4400",
        "G1 X30 Y20 F4400",
        "G1 Z0 F12000",
    ]
    try:
        link.load_job_lines(job)

        def step_until(target: str) -> None:
            end = time.time() + 3.0
            while time.time() < end:
                if target in fake.out_lines:
                    return
                fake.feed("ok\n")
                time.sleep(0.02)
            raise AssertionError(f"等待 {target!r} 超时，已发：{fake.out_lines}")

        # 1) 写到第一笔中途 G1 X20 Y10 F4400 → 暂停
        step_until("G1 X20 Y10 F4400")
        link.pause(pen_cfg=cfg)
        assert link.state is State.PAUSED
        assert link.pause_point == (6, (20.0, 10.0))
        # 释放前一行 ok → 应紧接着发出抬笔 G1 Z0 F12000，且不再发 G1 X30 Y10
        fake.feed("ok\n")
        assert _wait(lambda: fake.out_lines[-1] == "G1 Z0 F12000", timeout=2.0)
        fake.feed("ok\n")
        time.sleep(0.08)
        assert "G1 X30 Y10 F4400" not in fake.out_lines

        # 继续 → 应先落笔 G1 Z6 F12000，再精准续写 G1 X30 Y10 F4400
        n_before_resume = len(fake.out_lines)
        link.resume()
        assert _wait(lambda: len(fake.out_lines) > n_before_resume, timeout=2.0)
        assert fake.out_lines[n_before_resume] == "G1 Z6 F12000"
        step_until("G1 X30 Y10 F4400")

        # 2) 走到空程 G0 X10 Y20（已抬笔）→ 再次暂停
        step_until("G0 X10 Y20")
        n_at_travel_pause = len(fake.out_lines)
        link.pause(pen_cfg=cfg)
        assert link.state is State.PAUSED
        assert link.pause_point == (9, (10.0, 20.0))
        fake.feed("ok\n")
        time.sleep(0.08)
        # 已明确抬笔，无需重复抬笔
        assert len(fake.out_lines) == n_at_travel_pause
        # 继续 → 空程暂停绝不额外注入落笔，直接发下一条作业行 G1 Z6 F12000
        link.resume()
        assert _wait(lambda: len(fake.out_lines) > n_at_travel_pause, timeout=2.0)
        assert fake.out_lines[n_at_travel_pause] == "G1 Z6 F12000"

        # 3) 第二笔中途 G1 X20 Y20 F4400 → 第三次暂停并继续直至全部完成
        step_until("G1 X20 Y20 F4400")
        link.pause(pen_cfg=cfg)
        fake.feed("ok\n")
        assert _wait(lambda: fake.out_lines[-1] == "G1 Z0 F12000", timeout=2.0)
        fake.feed("ok\n")
        time.sleep(0.06)
        link.resume()
        fake.simulate_full = False
        fake.feed("ok\n")
        assert _wait(lambda: link.progress() == (len(job), len(job)), timeout=3.0)

        # 验证所有 XY 移动行严格按原序出现恰好一次，零丢行零重复
        xy_sent = [ln for ln in fake.out_lines
                   if ln.startswith(("G0 X", "G1 X"))]
        xy_want = [ln for ln in job if ln.startswith(("G0 X", "G1 X"))]
        assert xy_sent == xy_want
    finally:
        link.disconnect()


def test_link_pause_jog_away_and_resume_returns_to_last_pause_xy():
    """暂停期间手动 Jog 挪开笔头，继续时自动先抬笔清偏移回最后暂停坐标，再落笔续写。"""
    cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0,
                      pen_z_feed=12000.0)
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    link.connect_backend(fake)
    job = [
        "G21", "G90", "G1 Z0 F12000", "G0 X10 Y18.2",
        "G1 Z6 F12000", "G1 X42.5 Y18.2 F4400", "G1 X60 Y18.2 F4400",
        "G1 Z0 F12000",
    ]
    try:
        link.load_job_lines(job)
        end = time.time() + 3.0
        while time.time() < end and "G1 X42.5 Y18.2 F4400" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.02)
        assert "G1 X42.5 Y18.2 F4400" in fake.out_lines

        link.pause(pen_cfg=cfg)
        fake.feed("ok\n")
        assert _wait(lambda: fake.out_lines[-1] == "G1 Z0 F12000", timeout=2.0)
        fake.feed("ok\n")
        time.sleep(0.05)

        # 暂停期间手动点动挪开笔头（如换笔）
        link.jog(30.0, 0.0, feed=2500.0)
        fake.feed("<Jog|MPos:72.500,18.200,0.000>\n")
        time.sleep(0.05)
        assert link.state is State.PAUSED

        idx_resume_start = len(fake.out_lines)
        fake.simulate_full = False
        link.resume()
        assert _wait(lambda: link.progress() == (len(job), len(job)), timeout=3.0)

        tail = fake.out_lines[idx_resume_start:]
        # 严格顺序：确保抬笔 → 清偏移 → 精准回最后暂停坐标 → 落笔 → 续写下一段
        i_up = tail.index("G1 Z0 F12000")
        i_g10 = tail.index("G10 L2 P1 X0 Y0 Z0")
        i_g92 = tail.index("G92.1")
        i_back = tail.index("G90 G0 X42.5 Y18.2")
        i_down = tail.index("G1 Z6 F12000")
        i_next = tail.index("G1 X60 Y18.2 F4400")
        assert i_up < i_g10 < i_g92 < i_back < i_down < i_next
    finally:
        link.disconnect()


def test_link_pause_during_taper_restores_exact_z_and_modal_feed():
    """斜坡中途暂停恢复精确 Z 高度，并自动恢复被 Z 速覆盖的模态进给率 F。"""
    cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0,
                      pen_z_feed=12000.0)
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    link.connect_backend(fake)
    job = [
        "G21", "G90", "G1 Z0 F12000", "G0 X0 Y0",
        "G1 Z6 F12000",
        "G1 X10 Y20 Z4.2 F4400",   # 斜坡过渡段（非满压）
        "G1 X20 Y20",              # 故意省略 F，依赖模态进给 4400
        "G1 Z0 F12000",
    ]
    try:
        link.load_job_lines(job)
        end = time.time() + 3.0
        while time.time() < end and "G1 X10 Y20 Z4.2 F4400" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.02)

        link.pause(pen_cfg=cfg)
        fake.feed("ok\n")
        assert _wait(lambda: fake.out_lines[-1] == "G1 Z0 F12000", timeout=2.0)
        fake.feed("ok\n")
        time.sleep(0.05)

        idx = len(fake.out_lines)
        fake.simulate_full = False
        link.resume()
        assert _wait(lambda: link.progress() == (len(job), len(job)), timeout=3.0)

        tail = fake.out_lines[idx:]
        # 落回斜坡高度 Z4.2，再恢复模态进给 F4400，再续写省略 F 的 G1 X20 Y20
        assert tail[:3] == ["G1 Z4.2 F12000", "F4400", "G1 X20 Y20"]
    finally:
        link.disconnect()


def test_link_rapid_pause_resume_cancel_unsent_lift_and_keep_reposition():
    """极速暂停/继续：未发出的抬笔自动无痕取消；回位未发完再暂停不丢失断点回位。"""
    cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0,
                      pen_z_feed=12000.0)
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    link.connect_backend(fake)
    job = [
        "G21", "G90", "G1 Z0 F12000", "G0 X10 Y10",
        "G1 Z6 F12000", "G1 X25 Y10 F4400", "G1 X40 Y10 F4400",
        "G1 Z0 F12000",
    ]
    try:
        link.load_job_lines(job)
        end = time.time() + 3.0
        while time.time() < end and "G1 X25 Y10 F4400" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.02)

        # 1) 缓冲被当前在途行占住时：pause → 尚未发抬笔 → 立刻 resume → 零多余抬落笔
        n0 = len(fake.out_lines)
        link.pause(pen_cfg=cfg)
        link.resume()
        fake.feed("ok\n")
        assert _wait(lambda: len(fake.out_lines) > n0, timeout=2.0)
        assert fake.out_lines[n0] == "G1 X40 Y10 F4400"

        # 2) 已抬笔 → Jog → 恢复（堵在队列里没发完）→ 立刻再次暂停 → 再恢复 → 仍精准回 (40, 10)
        link.pause(pen_cfg=cfg)
        fake.feed("ok\n")
        assert _wait(lambda: fake.out_lines[-1] == "G1 Z0 F12000", timeout=2.0)
        # 注意此时抬笔行还在途未 ack，single_step 阻塞后续发出
        link.jog(15.0, 0.0, feed=2500.0)
        link.resume()               # 回位与落笔入队但受 single_step 暂未发出
        link.pause(pen_cfg=cfg)     # 极速再次暂停，撤销未发恢复行但保留回位需求
        assert link.state is State.PAUSED

        idx = len(fake.out_lines)
        link.resume()
        fake.simulate_full = False
        fake.feed("ok\n")
        assert _wait(lambda: link.progress() == (len(job), len(job)), timeout=3.0)
        tail = fake.out_lines[idx:]
        assert "G90 G0 X40 Y10" in tail
        assert "G1 Z6 F12000" in tail
        assert tail.index("G90 G0 X40 Y10") < tail.index("G1 Z6 F12000")
    finally:
        link.disconnect()


def test_link_pause_at_travel_with_jog_returns_without_lowering_pen():
    """空程抬笔处暂停后手动 Jog 挪位：继续时精准回到断点坐标但绝不提前落笔划纸。"""
    cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0,
                      pen_z_feed=12000.0)
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    link.connect_backend(fake)
    job = [
        "G21", "G90", "G1 Z0 F12000", "G0 X50 Y60",
        "G0 X80 Y60", "G1 Z6 F12000", "G1 X90 Y60 F4400", "G1 Z0 F12000",
    ]
    try:
        link.load_job_lines(job)
        end = time.time() + 3.0
        while time.time() < end and "G0 X50 Y60" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.02)

        link.pause(pen_cfg=cfg)
        fake.feed("ok\n")
        time.sleep(0.05)
        link.jog(20.0, 0.0, feed=2500.0)

        idx = len(fake.out_lines)
        fake.simulate_full = False
        link.resume()
        assert _wait(lambda: link.progress() == (len(job), len(job)), timeout=3.0)
        tail = fake.out_lines[idx:]
        # 回到 (50, 60) 后紧跟空程 G0 X80 Y60，两者之间绝无多余 G1 Z6 落笔
        i_back = tail.index("G90 G0 X50 Y60")
        i_travel = tail.index("G0 X80 Y60")
        assert i_back < i_travel
        assert "G1 Z6 F12000" not in tail[i_back:i_travel]
    finally:
        link.disconnect()


def test_parse_status_bf_and_lookahead_throttle():
    """验证 Bf 规划缓冲余量解析，以及 Run 状态下的自适应前瞻节流。"""
    st = grbl.parse_status("<Run|MPos:10.000,20.000,6.000|Bf:14,128|FS:4400,0>")
    assert st is not None
    assert st.planner_avail == 14
    assert st.rx_avail == 128

    class _BfFakeSerial(FakeSerial):
        """保持 Run 且按当前测试槽位回报 Bf（不因 FakeSerial 默认 Idle 清零）。"""

        def __init__(self) -> None:
            super().__init__()
            self.planner_avail = 15

        def _status_bytes(self) -> bytes:
            return (
                f"<Run|MPos:0.000,0.000,0.000|Bf:{self.planner_avail},128|FS:4400,0>"
            ).encode()

    fake = _BfFakeSerial()
    link = GrblLink()
    link._greeting = False
    link.max_planner_queued = 3
    link.lookahead_seconds = 0.5
    link.connect_backend(fake)
    try:
        # 注入 <Run|...|Bf:15,128> 建立 planner_capacity = 15，再注入 Bf:12,128（已占 3 槽）
        fake.feed("<Run|MPos:0.000,0.000,0.000|Bf:15,128|FS:4400,0>\n")
        assert _wait(lambda: link.status is not None and link._planner_capacity == 15)
        fake.planner_avail = 12
        fake.feed("<Run|MPos:0.000,0.000,0.000|Bf:12,128|FS:4400,0>\n")
        assert _wait(lambda: link.status.planner_avail == 12)

        job = [f"G1 X{i} Y0 F4400" for i in range(1, 20)]
        link.load_job_lines(job)
        time.sleep(0.05)
        # 在途已占用 3 槽，即使 ok 都已回也不得继续灌满串口缓冲
        sent_job = [ln for ln in fake.out_lines if ln.startswith("G1 X")]
        assert len(sent_job) == 0

        # 控制器释放规划槽到 Bf:14（已占 1 槽 < 3），发出 2 行补满 3 槽后限流；
        # 由于测试中 _BfFakeSerial 状态轮询始终返回 Bf:14（已占 1 槽），每轮主动 ? 校准会再释放 2 槽，
        # 因此在 40ms 窗口内发出行数必然显著低于全量 19 行（不会一次性灌满 RX 缓冲）
        fake.planner_avail = 14
        fake.feed("<Run|MPos:1.000,0.000,0.000|Bf:14,128|FS:4400,0>\n")
        assert _wait(lambda: len([ln for ln in fake.out_lines if ln.startswith("G1 X")]) >= 2)
        time.sleep(0.04)
        sent_cnt = len([ln for ln in fake.out_lines if ln.startswith("G1 X")])
        assert 2 <= sent_cnt < len(job)
    finally:
        link.disconnect()


def test_pause_draining_queues_manual_pen_and_jog_without_cutting_in():
    """暂停抬笔尚在排空队列时，手动落笔测试/点动不得插队到抬笔之前。"""
    cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0,
                      pen_z_feed=12000.0)
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    link.connect_backend(fake)
    job = [
        "G21", "G90", "G1 Z0 F12000", "G0 X10 Y10",
        "G1 Z6 F12000", "G1 X20 Y10 F4400", "G1 X30 Y10 F4400",
    ]
    try:
        link.load_job_lines(job)
        end = time.time() + 3.0
        while time.time() < end and "G1 X20 Y10 F4400" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.02)

        link.pause(pen_cfg=cfg)
        assert link.is_draining_pause
        # 此时 G1 Z0 F12000 仍在 _injected 里未发出，立刻点一次手动落笔测试与点动
        link.pen_down(cfg)
        link.jog(5.0, 0.0, feed=2000.0)
        assert "G1 G90 Z6 F12000" not in fake.out_lines

        idx = len(fake.out_lines)
        fake.simulate_full = False
        fake.feed("ok\n")
        assert _wait(lambda: "$J=G21G91 X5 F2000" in fake.out_lines, timeout=2.0)
        tail = fake.out_lines[idx:]
        assert tail.index("G1 Z0 F12000") < tail.index("G1 G90 Z6 F12000")
        assert tail.index("G1 G90 Z6 F12000") < tail.index("$J=G21G91 X5 F2000")
    finally:
        link.disconnect()


def test_resume_servo_mode_restores_implicit_g1_and_checkpoint_roundtrip(tmp_path):
    """舵机模式挪位后自动补发模态 G1；中止后通过 JobCheckpoint 无缝从上次进度续写。"""
    from writerstudio.machine.checkpoint import (
        JobCheckpoint,
        load_checkpoint,
        save_checkpoint,
    )
    from writerstudio.machine.config import PEN_SERVO_ANGLE

    cfg = GCodeConfig(pen_mode=PEN_SERVO_ANGLE, pen_up_s=50, pen_down_angle=10)
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    link.connect_backend(fake)
    job = [
        "G21",
        "G90",
        "M3 S50",
        "G0 X10 Y10",
        "M3 S10",
        "G1 X20 Y10 F2000",
        "X30 Y10",          # 故意省略 G1 依赖模态运动码
        "M3 S50",
        "G0 X40 Y10",
        "M3 S10",
        "G1 X50 Y10 F2000",
        "M3 S50",
    ]
    try:
        link.load_job_lines(job, source_name="servo_demo.gcode", draw_length=30.0)
        end = time.time() + 3.0
        while time.time() < end and "G1 X20 Y10 F2000" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.02)

        link.pause(pen_cfg=cfg)
        fake.feed("ok\n")
        assert _wait(lambda: fake.out_lines[-1] == "M3 S50", timeout=2.0)
        fake.feed("ok\n")
        time.sleep(0.04)
        link.jog(10.0, 0.0, feed=2000.0)

        # 生成并持久化断点，随后模拟意外中止并重连续写
        cp = link.build_checkpoint(pen_cfg=cfg)
        assert cp is not None
        assert cp.next_index == 6
        assert cp.xy == (20.0, 10.0)
        assert cp.pen_down is True
        assert cp.motion == "G1"

        cp_file = tmp_path / "cp.json"
        save_checkpoint(cp, cp_file)
        loaded = load_checkpoint(cp_file)
        assert isinstance(loaded, JobCheckpoint)
        assert loaded.progress_percent == pytest.approx(50.0)

        # 先验证常规 resume() 对隐式 G1 的补发
        idx_res = len(fake.out_lines)
        fake.feed("ok\n")  # ack jog
        link.resume(pen_cfg=cfg)
        end = time.time() + 3.0
        while time.time() < end and "X30 Y10" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.02)
        tail = fake.out_lines[idx_res:]
        assert tail.index("G90 G0 X20 Y10") < tail.index("M3 S10")
        assert tail.index("M3 S10") < tail.index("G1")
        assert tail.index("G1") < tail.index("X30 Y10")

        # 再模拟中止并调用 resume_from_checkpoint 从第 6 行无缝续写至完成
        link.abort(pen_cfg=cfg)
        idx_cp = len(fake.out_lines)
        fake.simulate_full = False
        link.resume_from_checkpoint(loaded, pen_cfg=cfg)
        assert _wait(lambda: link.progress() == (len(job), len(job)), timeout=3.0)
        cp_tail = fake.out_lines[idx_cp:]
        assert "G90 G0 X20 Y10" in cp_tail
        assert "M3 S10" in cp_tail
        assert "X30 Y10" in cp_tail
        assert "G1 X50 Y10 F2000" in cp_tail
        assert cp_tail.index("G90 G0 X20 Y10") < cp_tail.index("X30 Y10")
    finally:
        link.disconnect()


def test_realistic_grbl16_lookahead_prevents_planner_flood_and_sawtooth():
    """真实 16 槽规划器仿真：无论是否报 Bf，队列深度均压在低水位且不发生灌爆锯齿。"""
    import collections

    class RealisticGrbl16(FakeSerial):
        def __init__(self, planner_cap=16, seg_sec=0.08, report_bf=True):
            super().__init__()
            self.planner_cap = planner_cap
            self.seg_sec = seg_sec
            self.report_bf = report_bf
            self.planner = collections.deque()
            self.rx_hold = collections.deque()
            self.max_planner_depth = 0
            self.max_rx_hold = 0

        def _tick(self):
            now = time.monotonic()
            while self.planner and self.planner[0][0] <= now:
                self.planner.popleft()
            while self.rx_hold and len(self.planner) < self.planner_cap:
                line = self.rx_hold.popleft()
                end = max(now, self.planner[-1][0] if self.planner else now) + self.seg_sec
                self.planner.append((end, line))
                self.max_planner_depth = max(self.max_planner_depth, len(self.planner))
                self._in.extend(b"ok\n")
            self.state = "Run" if self.planner else "Idle"

        def read(self, size=1):
            self._tick()
            return super().read(size)

        @property
        def in_waiting(self):
            self._tick()
            return super().in_waiting

        def _on_command(self, line):
            self._tick()
            self.out_lines.append(line)
            if line.startswith(("G0 ", "G1 ")):
                if len(self.planner) < self.planner_cap:
                    now = time.monotonic()
                    end = max(now, self.planner[-1][0] if self.planner else now) + self.seg_sec
                    self.planner.append((end, line))
                    self.max_planner_depth = max(self.max_planner_depth, len(self.planner))
                    self._in.extend(b"ok\n")
                else:
                    self.rx_hold.append(line)
                    self.max_rx_hold = max(self.max_rx_hold, len(self.rx_hold))
            else:
                self._in.extend(b"ok\n")

        def _status_bytes(self):
            self._tick()
            bf = f"|Bf:{max(0, self.planner_cap - len(self.planner))},128" if self.report_bf else ""
            return f"<{self.state}|MPos:0.000,0.000,0.000{bf}|FS:4400,0>".encode()

    for report_bf in (True, False):
        sim = RealisticGrbl16(seg_sec=0.08, report_bf=report_bf)
        link = GrblLink()
        link._greeting = False
        link.connect_backend(sim)
        try:
            sim.feed(sim._status_bytes().decode() + "\n")
            time.sleep(0.03)
            job = (
                ["G21", "G90", "G1 Z0 F12000", "G0 X0 Y0", "G1 Z6 F12000"]
                + [f"G1 X{i * 10} Y0 F4400" for i in range(1, 35)]
            )
            link.load_job_lines(job)
            time.sleep(0.6)
            assert sim.max_planner_depth <= 6
            assert sim.max_rx_hold == 0
        finally:
            link.disconnect()


def test_pause_and_checkpoint_respect_cnc_pen_hint_and_g20_units():
    """传统 CNC Z 方向（Z5抬/Z0落）不误压笔，G20 英寸作业用 G21 包裹 mm 抬落笔。"""
    from writerstudio.machine.gcode_parser import parse_gcode

    # 1) 传统 CNC（Z 抬=5 > Z 落=0）在默认弹簧面板（Z 抬=0/Z 落=6）下暂停必须抬到 Z5
    spring_cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0,
                             pen_z_feed=12000.0)
    cnc_parsed = parse_gcode(
        "G21\nG90\nG0 Z5\nG0 X10 Y10\nG1 Z0 F600\nG1 X20 Y10 F1200\nG1 X30 Y10 F1200\n"
    )
    hint = {
        "pen_mode": cnc_parsed.inferred_pen_mode,
        "pen_up_z": cnc_parsed.inferred_pen_up_z,
        "pen_down_z": cnc_parsed.inferred_pen_down_z,
    }
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    link.connect_backend(fake)
    try:
        link.load_job(cnc_parsed.lines, pen_hint=hint)
        while "G1 X20 Y10 F1200" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.01)
        idx = len(fake.out_lines)
        link.pause(pen_cfg=spring_cfg)
        fake.feed("ok\n")
        assert _wait(lambda: len(fake.out_lines) > idx)
        assert fake.out_lines[idx] == "G1 Z5 F12000"
    finally:
        link.disconnect()

    # 2) G20 英寸作业暂停与断点续写：mm 抬落笔外层必须有 G21 ... G20 包裹，切回后恢复英寸坐标与 F
    fake2 = FakeSerial(simulate_full=True)
    link2 = GrblLink()
    link2._greeting = False
    link2.single_step = True
    link2.connect_backend(fake2)
    try:
        g20_job = [
            "G20", "G90", "G0 Z0.2", "G0 X1.0 Y1.0",
            "G1 Z-0.05 F20", "G1 X2.0 Y1.0 F40", "G1 X3.0 Y1.0 F40",
        ]
        link2.load_job_lines(g20_job)
        while "G1 X2.0 Y1.0 F40" not in fake2.out_lines:
            fake2.feed("ok\n")
            time.sleep(0.01)
        idx_p = len(fake2.out_lines)
        link2.pause(pen_cfg=spring_cfg)
        for _ in range(3):
            fake2.feed("ok\n")
            time.sleep(0.02)
        assert _wait(lambda: len(fake2.out_lines) >= idx_p + 3)
        assert fake2.out_lines[idx_p:idx_p + 3] == ["G21", "G1 Z0 F12000", "G20"]

        cp = link2.build_checkpoint(pen_cfg=spring_cfg)
        assert cp is not None and not cp.units_mm
        link2.abort(pen_cfg=spring_cfg)
        idx_r = len(fake2.out_lines)
        fake2.simulate_full = False
        link2.resume_from_checkpoint(cp, pen_cfg=spring_cfg)
        assert _wait(lambda: link2.progress() == (len(g20_job), len(g20_job)))
        tail = fake2.out_lines[idx_r:]
        assert tail.index("G21") < tail.index("G1 Z0 F12000") < tail.index("G20")
        assert tail.index("G20") < tail.index("G90 G0 X2 Y1")
        i_back = tail.index("G90 G0 X2 Y1")
        i_next = tail.index("G1 X3.0 Y1.0 F40")
        assert "G21" in tail[i_back:i_next]
        assert "G1 Z-1.27 F12000" in tail[i_back:i_next]
        assert tail[i_next - 1] == "G20"
    finally:
        link2.disconnect()


def test_alarm_preserves_checkpoint_for_resume():
    """作业途中触发 ALARM:1 时必须先保存并派发 checkpoint，解锁后可继续。"""
    fake = FakeSerial(simulate_full=True)
    link = GrblLink()
    link._greeting = False
    link.single_step = True
    events = []
    link.set_event_handler(events.append)
    link.connect_backend(fake)
    job = [
        "G21", "G90", "G1 Z0 F12000", "G0 X10 Y10",
        "G1 Z6 F12000", "G1 X20 Y10 F4400", "G1 X30 Y10 F4400",
    ]
    try:
        link.load_job_lines(job, source_name="alarm_job.gcode")
        while "G1 X20 Y10 F4400" not in fake.out_lines:
            fake.feed("ok\n")
            time.sleep(0.01)
        fake.feed("ALARM:1\n")
        assert _wait(lambda: link.state is State.ALARM)
        cp = link.last_checkpoint
        assert cp is not None
        # 当场报警的第 6 行 (G1 X20 Y10) 尚未回 ok 确认完成，断点必须保守停在已 ack 的第 5 行以便补写该笔
        assert cp.next_index == 5
        assert any(e.kind == "checkpoint" and e.checkpoint is not None for e in events)
    finally:
        link.disconnect()


def test_status_poll_shared_rate_limit_under_5hz():
    """Issue #16：_pump 与 _maybe_poll 必须共用限频，等待回包时 ? 频率严格 ≤ 5 Hz。"""

    class _SilentStatusSerial(FakeSerial):
        def __init__(self) -> None:
            super().__init__()
            self.status_timestamps: list[float] = []

        def write(self, data: bytes) -> int:
            if data == b"?":
                self.status_timestamps.append(time.monotonic())
                # 故意不自动回包，模拟控制器繁忙/串口延迟场景
                return len(data)
            return super().write(data)

    # 场景 1：支持 Bf 上报，规划缓冲已满触发路径 A
    fake_bf = _SilentStatusSerial()
    link_bf = GrblLink()
    link_bf._greeting = False
    link_bf.max_planner_queued = 2
    link_bf.connect_backend(fake_bf)
    try:
        fake_bf.feed("<Run|MPos:0.000,0.000,0.000|Bf:15,128|FS:4400,0>\n")
        assert _wait(lambda: link_bf._planner_capacity == 15)
        fake_bf.feed("<Run|MPos:0.000,0.000,0.000|Bf:13,128|FS:4400,0>\n")
        assert _wait(lambda: link_bf._est_planner_used == 2)
        fake_bf.status_timestamps.clear()

        link_bf.load_job_lines([f"G1 X{i} Y0 F4400" for i in range(1, 15)])
        time.sleep(0.55)
        ts = list(fake_bf.status_timestamps)
        assert 1 <= len(ts) <= 4
        for a, b in zip(ts, ts[1:]):
            assert b - a >= 0.18
    finally:
        link_bf.disconnect()

    # 场景 2：无 Bf 上报，起步处于 Idle 达 max_planner_queued 触发路径 B
    fake_nobf = _SilentStatusSerial()
    link_nobf = GrblLink()
    link_nobf._greeting = False
    link_nobf.max_planner_queued = 2
    link_nobf.lookahead_seconds = 0.25
    link_nobf.connect_backend(fake_nobf)
    try:
        fake_nobf.feed("<Idle|MPos:0.000,0.000,0.000|FS:0,0>\n")
        assert _wait(lambda: link_nobf.status is not None)
        fake_nobf.status_timestamps.clear()

        link_nobf.load_job_lines([f"G1 X{i} Y0 F4400" for i in range(1, 15)])
        time.sleep(0.55)
        ts = list(fake_nobf.status_timestamps)
        assert 1 <= len(ts) <= 4
        for a, b in zip(ts, ts[1:]):
            assert b - a >= 0.18
    finally:
        link_nobf.disconnect()


def test_serial_debug_log_records_tx_rx_and_stale(tmp_path, monkeypatch):
    """Issue #16：默认不落盘，开启 WRITERSTUDIO_SERIAL_LOG 后记录 TX/RX/EVT。"""
    log_file = tmp_path / "serial_debug.log"
    monkeypatch.delenv("WRITERSTUDIO_SERIAL_LOG", raising=False)
    fake_off = FakeSerial()
    link_off = GrblLink()
    link_off._greeting = False
    link_off.connect_backend(fake_off)
    try:
        link_off.send_line("$I")
        time.sleep(0.05)
    finally:
        link_off.disconnect()
    assert not log_file.exists()

    monkeypatch.setenv("WRITERSTUDIO_SERIAL_LOG", str(log_file))
    fake_on = FakeSerial()
    link_on = GrblLink()
    link_on._greeting = False
    link_on.stale_seconds = 0.08
    link_on.connect_backend(fake_on)
    try:
        link_on.send_line("G0 X1 Y2")
        fake_on.feed("<Run|MPos:1,2\n")
        fake_on.feed("BadFormat>\n")
        fake_on.feed("<Idle|MPos:0.000,0.000,0.000|FS:0,0>\n")
        assert _wait(lambda: link_on.status is not None)
        time.sleep(0.15)
    finally:
        link_on.disconnect()

    text = log_file.read_text(encoding="utf-8")
    assert "EVT connect" in text
    assert "TX G0 X1 Y2\\n" in text
    assert "TX ?" in text
    assert "RX-DROP <Run|MPos:1,2" in text
    assert "RX-BAD >" in text
    assert "RX <Idle|MPos:0.000,0.000,0.000|FS:0,0>" in text
    assert "RX ok" in text
    assert "EVT stale" in text
    assert "EVT disconnect" in text


def test_bf_mode_respects_zero_lookahead_seconds():
    """路径 A 在 lookahead_seconds=0 时不应因 0.0 >= 0.0 误在 max_planner_queued 处卡死。"""

    class _BfSilentSerial(FakeSerial):
        def write(self, data: bytes) -> int:
            if data == b"?":
                return len(data)
            return super().write(data)

    fake = _BfSilentSerial()
    link = GrblLink()
    link._greeting = False
    link.max_planner_queued = 4
    link.lookahead_seconds = 0.0
    link.connect_backend(fake)
    try:
        fake.feed("<Run|MPos:0.000,0.000,0.000|Bf:15,128|FS:8000,0>\n")
        assert _wait(lambda: link._planner_capacity == 15)
        link.load_job_lines([f"G1 X{i} Y0 F8000" for i in range(1, 20)])
        assert _wait(lambda: sum(1 for ln in fake.out_lines if ln.startswith("G1 X")) >= 10, timeout=1.0)
    finally:
        link.disconnect()
