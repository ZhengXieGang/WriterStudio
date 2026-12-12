"""Issue #6 ~ #10 闭环验证与防回归测试。

覆盖范围：
* Issue #6：PUA 私有区字符对象名清洗、自定义对象名持久防冲毁、旧文档展示兜底、AI add_text/update_text name 参数；
* Issue #7：机器控制面板分页卡片（控制 3 卡 / 参数 5 卡）、卡栏移出 QScrollArea、自适应高度、300px 宽度约束、Settings 持久化；
* Issue #8：落笔停留 60s 安全上限、激光 5s 安全上限、按钮高亮提醒、停留中 Jog/Home/断开/发作业前自动先抬笔；
* Issue #9：撤销/重做与旋转纸张图标形态分离、视觉占比放大、纯 C++ 位图与深浅主题热切换；
* Issue #10：MCP get_machine_settings / set_machine_settings 全字段读写、正负向 Z 轴兼容、pen_s 隔离、轴基线同步、persist=False 关窗不覆写、运行态/连接态拦截。
"""

from __future__ import annotations

import time
import pytest
from PySide6.QtWidgets import QApplication, QScrollArea


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])

from writerstudio import i18n
from writerstudio.ai.tools import AiTools, ToolError
from writerstudio.core.document import DocumentObject, SourceSpec
from writerstudio.fonts.builder import (
    CUSTOM_NAME_KEY,
    TextSpec,
    make_text_object,
    sanitize_display_name,
    update_text_object,
)
from writerstudio.machine.config import (
    GCodeConfig,
    PEN_LASER,
    PEN_M3M5,
    PEN_SERVO_ANGLE,
    PEN_Z,
)
from writerstudio.machine.serial_link import FakeSerial, GrblLink, State
from writerstudio.machine.start_point import MODE_CANVAS, MODE_REGISTERED, StartPoint
from writerstudio.perturb.apply import apply_perturb
from writerstudio.perturb.params import PerturbParams
from writerstudio.settings import Settings, _MemoryBackend
from writerstudio.ui import icons as icons_mod
from writerstudio.ui.machine_panel import MachinePanel
from writerstudio.ui.main_window import MainWindow
from writerstudio.ui.theme import THEME_DARK, THEME_LIGHT, apply_theme


def _make_win(qapp, *, backend=None):
    s = Settings(backend=backend or _MemoryBackend())
    return MainWindow(settings=s), s


def _make_spy_link():
    """构造挂载 FakeSerial 的 GrblLink 并记录所有发往串口的 G-code 行。"""
    sent: list[str] = []
    fake = FakeSerial()
    orig_write = fake.write

    def spy_write(data: bytes):
        txt = data.decode("ascii", "replace").strip()
        if txt and txt not in ("?", "$I", "$$"):
            sent.append(txt)
        return orig_write(data)

    fake.write = spy_write
    link = GrblLink()
    link.connect_backend(fake)
    time.sleep(0.12)
    sent.clear()
    return link, fake, sent


# ============================================================= Issue #9 图标
def test_issue9_undo_redo_and_rotate_icons_distinct_and_themed(qapp):
    """撤销/重做与旋转纸张形态彻底区分、墨迹饱满、且支持深浅主题切换。"""
    assert icons_mod.ACTION_ICONS["undo"] != icons_mod.ACTION_ICONS["rotate_ccw"]
    assert icons_mod.ACTION_ICONS["redo"] != icons_mod.ACTION_ICONS["rotate_cw"]

    def _measure(key: str):
        ic = icons_mod.action_icon(key)
        assert ic is not None and not ic.isNull()
        pm = ic.pixmap(32, 32)
        img = pm.toImage()
        pts = [
            (x, y, img.pixelColor(x, y))
            for y in range(32) for x in range(32)
            if img.pixelColor(x, y).alpha() > 20
        ]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (max(xs) - min(xs) + 1, max(ys) - min(ys) + 1), pts

    apply_theme(qapp, THEME_DARK)
    icons_mod.clear_cache()
    (cw_w, cw_h), cw_pts = _measure("rotate_cw")
    (ccw_w, ccw_h), ccw_pts = _measure("rotate_ccw")
    (u_w, u_h), _ = _measure("undo")
    assert 20 <= cw_w <= 26 and 22 <= cw_h <= 28
    assert 20 <= ccw_w <= 26 and 22 <= ccw_h <= 28
    assert u_w >= 26
    # 旋转图标需在 32x32 画布内保持视觉居中且顺/逆时针水平对称镜像
    for pts in (cw_pts, ccw_pts):
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        wsum = sum(p[2].alpha() for p in pts)
        mass_cx = sum(p[0] * p[2].alpha() for p in pts) / wsum
        mass_cy = sum(p[1] * p[2].alpha() for p in pts) / wsum
        bbox_cx = (min(xs) + max(xs)) / 2.0
        bbox_cy = (min(ys) + max(ys)) / 2.0
        assert abs(bbox_cx - 15.5) <= 1.0
        assert abs(bbox_cy - 15.5) <= 1.0
        assert abs(mass_cx - 15.5) <= 1.2
        assert abs(mass_cy - 15.5) <= 1.5
    # 顺时针与逆时针图标应有明显方向差异（对称纸张外框重合，折角与箭头不同），而非同一张图
    cw_mask = {(x, y) for x, y, _ in cw_pts}
    ccw_mask = {(x, y) for x, y, _ in ccw_pts}
    assert len(cw_mask ^ ccw_mask) >= 48
    # 深色主题前景色偏白
    assert cw_pts[0][2].red() > 200

    # 切浅色主题后清缓存重建：前景色切换为黑色
    apply_theme(qapp, THEME_LIGHT)
    icons_mod.clear_cache()
    _, light_pts = _measure("rotate_cw")
    assert light_pts[0][2].red() < 40
    apply_theme(qapp, THEME_DARK)
    icons_mod.clear_cache()


# ===================================================== Issue #6 PUA + 自定义名
def test_issue6_pua_sanitized_and_custom_name_persists_through_edits(qapp):
    """PUA 字符只清洗显示名不改原文；自定义名经调字号/扰动/序列化不被冲毁。"""
    i18n.update("zh")
    win, _ = _make_win(qapp)
    try:
        fm = win.font_manager
        fonts = list(fm.visible_entries())
        chain = [fonts[0].name] if fonts else []

        # 1) 混合 BMP PUA 与补充私用区 A/B：显示名干净、原文 spec.text 完整保留
        raw_text = "\uE100\uE101网点审批\U000F0001\U00100001"
        spec = TextSpec(text=raw_text, font_names=chain, size=8.0)
        obj = make_text_object(spec, fm)
        assert obj.name == "文本：网点审批"
        assert obj.source.data["text"] == raw_text

        # 2) 全 PUA 文本：回退可读占位名（带字数），空文本保持「文本」
        pua_only = make_text_object(TextSpec(text="\uE100\uE101\uE102", font_names=chain), fm)
        assert pua_only.name == "文本（3 字）"
        empty_obj = make_text_object(TextSpec(text="   ", font_names=chain), fm)
        assert empty_obj.name == "文本"

        # 3) 自定义对象名在 update_text_object（调字号/改字）与 apply_perturb 后保持不变
        named_obj = make_text_object(spec, fm, name="网点打印纸审批")
        assert named_obj.name == "网点打印纸审批"
        assert named_obj.source.data[CUSTOM_NAME_KEY] == "网点打印纸审批"

        resized = spec.clone()
        resized.size = 12.0
        update_text_object(named_obj, resized, fm)
        assert named_obj.name == "网点打印纸审批"
        assert named_obj.source.data["text"] == raw_text

        apply_perturb(named_obj, PerturbParams(enabled=True, size_sigma=0.05), fm)
        assert named_obj.name == "网点打印纸审批"

        # 4) 显式传 name="" 清除自定义名，恢复自动生成
        update_text_object(named_obj, resized, fm, name="")
        assert CUSTOM_NAME_KEY not in named_obj.source.data
        assert named_obj.name == "文本：网点审批"

        # 5) 普通无自定义名对象改字仍自动同步默认名
        plain = make_text_object(TextSpec(text="第一版", font_names=chain), fm)
        assert plain.name == "文本：第一版"
        update_text_object(plain, TextSpec(text="第二版", font_names=chain), fm)
        assert plain.name == "文本：第二版"

        # 6) 历史旧文档里已写死的 PUA 乱码对象名，列表展示时自动兜底清洗
        legacy = DocumentObject(name="文本：\uE100\uE101", source=SourceSpec("text", {}))
        label = MainWindow._object_item_label(legacy)
        assert "\uE100" not in label
        assert "文本" in label

        # 7) AI 工具 add_text / update_text 支持 name 参数
        tools = AiTools(win)
        r_add = tools.call("add_text", {"text": "Hello", "name": "表头标题"})
        assert r_add["ok"] is True
        assert r_add["name"] == "表头标题"
        oid = r_add["id"]
        # 仅改字号不传 name：自定义名保留
        r_u1 = tools.call("update_text", {"object_id": oid, "size": 12.0})
        assert r_u1["name"] == "表头标题"
        # 显式改名
        r_u2 = tools.call("update_text", {"object_id": oid, "name": "审批栏"})
        assert r_u2["name"] == "审批栏"
        assert sanitize_display_name("\uE000A\U000FFFF0B") == "AB"
    finally:
        win.close()


# =============================================== Issue #8 落笔停留与防拖笔保护
def test_issue8_pen_dwell_safety_limits_and_auto_lift_before_motion(qapp):
    """落笔停留 60s/激光 5s 安全上限，且 Jog/Home/断连/发作业前必先抬笔。"""
    i18n.update("zh")
    link, _, sent = _make_spy_link()
    panel = MachinePanel(link=link, persist_checkpoint=False)
    link.set_event_handler(panel.linkEventReceived.emit)
    try:
        assert panel.PEN_DWELL_SAFETY_MS == 60_000
        assert panel.PEN_LASER_SAFETY_MS == 5_000
        assert panel.pen_test_btn.text() == "落笔停留"

        # 1) 激光模式下安全定时上限强制不超过 5000ms
        laser_cfg = GCodeConfig(pen_mode=PEN_LASER, laser_power=800, laser_preview_power=50)
        panel.config = laser_cfg
        panel._apply_config_to_ui()
        sent.clear()
        cmds = panel.pen_test()
        assert cmds == ["M3 S50"]
        assert panel._pen_test_timer.isActive()
        assert panel._pen_test_timer.interval() <= 5000
        assert panel.pen_up_btn.property("wsRole") == "primary"
        panel.pen_up_now()
        assert panel.pen_up_btn.property("wsRole") == ""

        # 2) Z 轴落笔停留期间直接点动（Jog）→ 必须先发抬笔指令再发 $J=
        z_cfg = GCodeConfig(pen_mode=PEN_Z, pen_up_z=0.0, pen_down_z=6.0, pen_z_feed=12000.0)
        panel.config = z_cfg
        panel._apply_config_to_ui()
        sent.clear()
        panel.pen_test()
        time.sleep(0.05)
        assert any("Z6" in s for s in sent)
        sent.clear()
        panel._jog(1.0, 0.0)
        time.sleep(0.06)
        assert len(sent) >= 2
        assert "Z0" in sent[0]
        assert "$J=" in sent[1] or "G91" in sent[1]

        # 3) 落笔停留期间点「回零」→ 必须先发抬笔再发 $H
        sent.clear()
        panel.pen_test()
        time.sleep(0.05)
        sent.clear()
        panel._home()
        time.sleep(0.06)
        assert len(sent) >= 2
        assert "Z0" in sent[0]
        assert "$H" in sent[1]

        # 4) 真机执行手动 G1 Z6 时回报 <Run> 再回到 <Idle>：不得误杀安全定时器和防拖笔保护
        sent.clear()
        panel.pen_test()
        qapp.processEvents()
        link._on_bytes(b"<Run|MPos:0.000,0.000,2.500|FS:12000,0>\r\n")
        qapp.processEvents()
        link._on_bytes(b"<Idle|MPos:0.000,0.000,6.000|FS:0,0>\r\n")
        qapp.processEvents()
        assert panel._pen_test_timer.isActive()
        assert panel._pen_dwell_active
        sent.clear()
        panel._jog(1.0, 0.0)
        time.sleep(0.06)
        assert len(sent) >= 2
        assert "Z0" in sent[0]
        assert "$J=" in sent[1] or "G91" in sent[1]

        # 5) 落笔停留期间点「断开连接」→ 必须先发抬笔再断开
        sent.clear()
        panel.pen_test()
        time.sleep(0.05)
        sent.clear()
        panel._toggle_connect()
        time.sleep(0.06)
        assert not link.connected
        assert any("Z0" in s for s in sent)
    finally:
        panel.cancel_pen_test()
        link.disconnect()


# ================================================= Issue #7 机器控制分页卡片
def test_issue7_paginated_cards_fixed_bar_adaptive_height_and_settings(qapp):
    """控制 3 卡 + 参数 5 卡、标签栏固定在滚动区外、矮卡无空白、宽<=300、持久化隔离。"""
    apply_theme(qapp, THEME_DARK)
    for lang in ("zh", "en"):
        i18n.update(lang)
        p = MachinePanel(persist_checkpoint=False)
        p.ensurePolished()
        # 1) 卡数量与固定位置：两个卡栏不在 QScrollArea 内部
        assert len(p._ctrl_card_btns) == 3
        assert len(p._cfg_card_btns) == 5
        scroll = p.findChild(QScrollArea)
        assert scroll is not None
        assert not scroll.widget().isAncestorOf(p._ctrl_card_bar)
        assert not scroll.widget().isAncestorOf(p._cfg_card_bar)

        # 2) 300px 窄停靠区宽度门禁
        assert p._ctrl_card_bar.minimumSizeHint().width() <= 300
        assert p._cfg_card_bar.minimumSizeHint().width() <= 300

        # 3) 切主分段同步显隐对应二级卡栏
        p._switch_tab(0)
        assert not p._ctrl_card_bar.isHidden()
        assert p._cfg_card_bar.isHidden()
        p._switch_tab(1)
        assert p._ctrl_card_bar.isHidden()
        assert not p._cfg_card_bar.isHidden()

        # 4) _AdaptiveStackedWidget 切到矮卡（坐标轴 idx=1）高度严格小于高卡（抬落笔 idx=0）
        p.switch_config_card(0)
        h_pen = p._cfg_stack.sizeHint().height()
        p.switch_config_card(1)
        h_axes = p._cfg_stack.sizeHint().height()
        assert h_pen - h_axes > 200

    # 5) 卡片下标走 Settings(_MemoryBackend) 持久化往返（不污染 panel_state 既有键集）
    mem = Settings(backend=_MemoryBackend())
    p1 = MachinePanel(persist_checkpoint=False)
    p1.switch_control_card(2)
    p1.switch_config_card(3)
    mem.set_machine_cards(*p1.card_indices())
    p2 = MachinePanel(persist_checkpoint=False)
    p2.set_card_indices(*mem.machine_cards())
    assert p2._ctrl_stack.currentIndex() == 2
    assert p2._cfg_stack.currentIndex() == 3


# ===================================== Issue #10 MCP 机器参数读写工具
def test_issue10_mcp_machine_settings_read_write_and_safety(qapp):
    """覆盖正负向 Z 轴、pen_s 隔离、轴基线同步、persist=False 保护、运行/连接拦截。"""
    i18n.update("zh")
    win, settings = _make_win(qapp)
    tools = AiTools(win)
    try:
        # 1) 读取默认出厂配置（正向弹簧笔架：pen_up_z=0.0, pen_down_z=6.0）
        snap = tools.call("get_machine_settings", {})
        assert snap["ok"] is True
        assert snap["pen_mode"] == PEN_Z
        assert snap["pen_up_z"] == pytest.approx(0.0)
        assert snap["pen_down_z"] == pytest.approx(6.0)

        # 2) 正向 Z 轴（down > up）与负向 CNC（down < up）都合法，仅 down == up 拒绝
        r_pos = tools.call("set_machine_settings", {
            "pen_up_z": 0.0, "pen_down_z": 5.5, "draw_feed": 3800.0,
        })
        assert r_pos["pen_down_z"] == pytest.approx(5.5)
        assert r_pos["draw_feed"] == pytest.approx(3800.0)

        r_neg = tools.call("set_machine_settings", {
            "pen_up_z": 4.0, "pen_down_z": -1.5,
        })
        assert r_neg["pen_up_z"] == pytest.approx(4.0)
        assert r_neg["pen_down_z"] == pytest.approx(-1.5)

        with pytest.raises(ToolError, match="不能相等"):
            tools.call("set_machine_settings", {"pen_up_z": 2.0, "pen_down_z": 2.0})

        # 3) 未知字段报错，且不污染已有值
        with pytest.raises(ToolError, match="未知"):
            tools.call("set_machine_settings", {"pen_z_up": 1.0, "draw_feed": 1234.0})
        assert win.machine_panel.current_config().draw_feed == pytest.approx(3800.0)

        # 4) m3m5 -> servo-angle 切换时不把 pen_down_s 污染给 pen_down_angle；
        #    同时支持 servo_angle 下划线别名，且 GUI 下拉框手动切换也不串值
        tools.call("set_machine_settings", {
            "pen_mode": PEN_M3M5, "pen_down_s": 650, "pen_down_angle": 45,
        })
        r_srv = tools.call("set_machine_settings", {"pen_mode": "servo_angle"})
        assert r_srv["pen_mode"] == PEN_SERVO_ANGLE
        assert r_srv["pen_down_angle"] == 45
        assert r_srv["pen_down_s"] == 650

        win.machine_panel.config = GCodeConfig(
            pen_mode=PEN_M3M5, pen_down_s=650, pen_down_angle=45,
        )
        win.machine_panel._apply_config_to_ui()
        win.machine_panel.pen_mode.setCurrentIndex(
            win.machine_panel.pen_mode.findData(PEN_SERVO_ANGLE))
        assert win.machine_panel.current_config().pen_down_angle == 45
        assert win.machine_panel.current_config().pen_down_s == 650

        # 5) 修改 swap_xy 后立即同步 _axis_state，紧接着笔位校准零漂移
        tools.call("set_machine_settings", {"pen_mode": PEN_Z, "swap_xy": True})
        assert win._axis_state[0] is True
        win.machine_panel.start_point.pen_marker = (30.0, 40.0)
        win.machine_panel.set_start_point(MODE_REGISTERED, 35.0, 42.0)
        assert win.machine_panel.start_point.point == pytest.approx((35.0, 42.0))

        # 6) persist=False：临时字段关窗不落盘，但用户后续在界面手动改动的起点/步长/其他参数照常持久化
        tools.call("set_machine_settings", {
            "draw_feed": 3200.0, "travel_feed": 9000.0, "persist": True,
        })
        tools.call("set_machine_settings", {"draw_feed": 1111.0, "persist": False})
        assert win.machine_panel.current_config().draw_feed == pytest.approx(1111.0)
        win.machine_panel.set_start_point(MODE_CANVAS, 88.0, 99.0)
        win.machine_panel.jog_step.setValue(25.0)
        win.machine_panel.travel_feed.setValue(6666.0)
        win._persist_settings()
        probe = GCodeConfig()
        probe_sp = StartPoint()
        settings.load_machine_into(probe, probe_sp)
        assert probe.draw_feed == pytest.approx(3200.0)
        assert probe.travel_feed == pytest.approx(6666.0)
        assert probe_sp.point == pytest.approx((88.0, 99.0))
        assert settings.panel_state()["jog_step"] == pytest.approx(25.0)

        # 7) param_load_mode=from_file 附带覆盖风险提醒
        r_warn = tools.call("set_machine_settings", {"param_load_mode": "from_file"})
        assert "warnings" in r_warn and any("from_file" in w for w in r_warn["warnings"])

        # 8) 已连接时改 baud 被拒；RUNNING 与 PAUSED 态均禁止远程改参数
        link, _, _ = _make_spy_link()
        win.machine_panel.link = link
        try:
            with pytest.raises(ToolError, match="波特率"):
                tools.call("set_machine_settings", {"baud": 250000})
            for busy_state in (State.RUNNING, State.PAUSED):
                link.state = busy_state
                with pytest.raises(ToolError, match="禁止远程修改"):
                    tools.call("set_machine_settings", {"draw_feed": 2000.0})
        finally:
            link.state = State.IDLE
            link.disconnect()
    finally:
        win.close()
