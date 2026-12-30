"""Issue #29（手动移动按键跟随轴设置）与 Issue #30（参考图占位文字 Y 翻转）回归测试。"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter, QTransform
from PySide6.QtWidgets import QApplication

from writerstudio.ai.tools import AiTools
from writerstudio.core.reference import ReferenceItem
from writerstudio.machine.config import GCodeConfig, machine_to_page, page_to_machine
from writerstudio.settings import Settings, _MemoryBackend
from writerstudio.ui.items import ReferenceGraphicsItem
from writerstudio.ui.machine_panel import MachinePanel, jog_axis_delta
from writerstudio.ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- #29
def test_jog_axis_delta_matches_page_to_machine_and_origin_arrows():
    """全部 8 种轴组合下，jog_axis_delta 与 page_to_machine 差分及画布轴箭头方向一致。"""
    screen_dirs = [(0.0, 1.0), (0.0, -1.0), (-1.0, 0.0), (1.0, 0.0)]
    for swap, ix, iy in itertools.product((False, True), repeat=3):
        p0 = page_to_machine((0.0, 0.0), 100.0, swap, ix, iy)
        for sdx, sdy in screen_dirs:
            dx, dy = jog_axis_delta(sdx, sdy, swap_xy=swap, invert_x=ix, invert_y=iy)
            p1 = page_to_machine((sdx, sdy), 100.0, swap, ix, iy)
            assert abs(dx - (p1[0] - p0[0])) < 1e-9
            assert abs(dy - (p1[1] - p0[1])) < 1e-9
            # 逆映射回画布页面方向，必须回到同一个屏幕视觉方向
            back = machine_to_page((p0[0] + dx, p0[1] + dy), 100.0, swap, ix, iy)
            assert abs(back[0] - sdx) < 1e-9
            assert abs(back[1] - sdy) < 1e-9


def test_jog_buttons_follow_axis_options_and_apply_config(qapp):
    """切换对调/反转或加载配置后，4 个方向键文案与发送给 link.jog 的增量同步更新。"""
    panel = MachinePanel()
    panel.jog_step.setValue(5.0)
    calls: list[tuple[float, float, float]] = []

    class _FakeLink:
        connected = True
        from writerstudio.machine.serial_link import State as _S
        state = _S.IDLE
        status = None
        profile = None

        def jog(self, dx, dy, feed):
            calls.append((float(dx), float(dy), float(feed)))

    orig_link = panel.link
    panel.link = _FakeLink()
    try:
        # 默认（不翻转、不对调）：画布原点在左上、Y 轴向下，所以「上」发 Y-、「右」发 X+
        assert panel._jog_buttons[0].text() == "↑ Y−"
        assert panel._jog_buttons[1].text() == "← X−"
        assert panel._jog_buttons[2].text() == "→ X+"
        assert panel._jog_buttons[3].text() == "↓ Y+"
        panel._jog_buttons[0].click()
        assert calls[-1][:2] == (0.0, -5.0)

        # 开启对调 X/Y + 反转 Y：画布「上」应发 X-、「右」应发 Y-
        panel.swap_xy_check.setChecked(True)
        panel.invert_y_check.setChecked(True)
        assert panel._jog_buttons[0].text() == "↑ X−"
        assert panel._jog_buttons[1].text() == "← Y+"
        assert panel._jog_buttons[2].text() == "→ Y−"
        assert panel._jog_buttons[3].text() == "↓ X+"
        panel._jog_buttons[0].click()
        assert calls[-1][:2] == (-5.0, 0.0)
        panel._jog_buttons[2].click()
        assert calls[-1][:2] == (0.0, -5.0)

        # 通过 _apply_config_to_ui 回填配置（仅 invert_x=True）也要刷新按键
        panel.config = GCodeConfig(swap_xy=False, invert_x=True, invert_y=False)
        panel._apply_config_to_ui()
        assert panel._jog_buttons[0].text() == "↑ Y−"
        assert panel._jog_buttons[1].text() == "← X+"
        assert panel._jog_buttons[2].text() == "→ X−"
        assert panel._jog_buttons[3].text() == "↓ Y+"
        panel._jog_buttons[2].click()
        assert calls[-1][:2] == (-5.0, 0.0)
    finally:
        panel.link = orig_link
        panel.close()


def test_english_jog_buttons_fit_default_dock(qapp, monkeypatch):
    """英文界面下切换轴标签后，机器控制面板不产生横向滚动条。"""
    from writerstudio import i18n
    from PySide6.QtWidgets import QScrollArea

    monkeypatch.setenv("WRITERSTUDIO_LANG", "en")
    i18n.update()
    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.resize(1200, 720)
        win.show()
        win.machine_dock.raise_()
        win.machine_panel.switch_control_card(1)
        win.machine_panel.swap_xy_check.setChecked(True)
        win.machine_panel.invert_x_check.setChecked(True)
        win.machine_panel.invert_y_check.setChecked(True)
        qapp.processEvents()
        for sa in win.machine_panel.findChildren(QScrollArea):
            assert sa.horizontalScrollBar().maximum() == 0
        assert "Move up on canvas" in win.machine_panel._jog_buttons[0].toolTip()
    finally:
        win.close()
        monkeypatch.undo()
        i18n.update()


# ---------------------------------------------------------------- #30
class _DummyController:
    def __init__(self) -> None:
        self.doc = None


def _render_missing_ref_in_y_up_view(width: int = 240, height: int = 120) -> QImage:
    """在 Y 向上场景变换下渲染缺失参考图占位符（模拟主画布）。"""
    ref = ReferenceItem(
        path="/nonexistent/missing_ref_image.png",
        width_mm=float(width),
        height_mm=float(height),
    )
    item = ReferenceGraphicsItem(ref, _DummyController())
    item._pix = None  # 确保走缺失占位绘制路径
    img = QImage(width, height, QImage.Format_ARGB32_Premultiplied)
    img.fill(QColor(255, 255, 255))
    painter = QPainter(img)
    # 模拟 CanvasView 的 Y 翻转：场景 (0, 0) 在底部，(0, height) 在顶部
    painter.setTransform(QTransform(1.0, 0.0, 0.0, -1.0, 0.0, float(height)))
    item._paint_content(painter)
    painter.end()
    return img


def test_missing_reference_placeholder_text_is_upright(qapp):
    """缺失参考图占位文字在主画布 Y 向上坐标系下保持正向，不再上下垂直镜像。"""
    w, h = 240, 120
    actual = _render_missing_ref_in_y_up_view(w, h)

    # 在常规 Y 向下像素坐标系中绘制相同占位文字作为「正向基准」
    from writerstudio.i18n import trf
    from writerstudio.ui.items import COLOR_REF_BORDER

    expected = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
    expected.fill(QColor(235, 235, 240))
    p = QPainter(expected)
    p.setPen(COLOR_REF_BORDER)
    p.drawText(
        QRectF(0.0, 0.0, float(w), float(h)).adjusted(2, 2, -2, -2),
        0x0084 | 0x1000,  # AlignCenter | TextWordWrap
        trf('参考图无法显示\n{v0}', v0='/nonexistent/missing_ref_image.png'),
    )
    p.end()

    # 统计深色文字像素的垂直质心与上下匹配度：正向渲染应显著优于垂直镜像
    def _ink_diff(img_a: QImage, img_b: QImage) -> int:
        diff = 0
        for y in range(4, h - 4):
            for x in range(4, w - 4):
                a_dark = QColor(img_a.pixel(x, y)).lightness() < 200
                b_dark = QColor(img_b.pixel(x, y)).lightness() < 200
                if a_dark != b_dark:
                    diff += 1
        return diff

    from PySide6.QtCore import Qt
    flipped_expected = expected.flipped(Qt.Vertical)
    diff_upright = _ink_diff(actual, expected)
    diff_mirrored = _ink_diff(actual, flipped_expected)
    assert diff_upright < diff_mirrored
    assert diff_upright == 0 or diff_upright < diff_mirrored * 0.25


def test_render_preview_reference_image_stays_upright(qapp, tmp_path: Path):
    """AI render_preview(include_references=True) 保持参考图顶部在上、不垂直翻转。"""
    # 构造一张上半纯红、下半纯蓝的测试参考图
    img_path = tmp_path / "top_red_bottom_blue.png"
    src = QImage(40, 40, QImage.Format_RGB32)
    for y in range(40):
        col = QColor(220, 30, 30) if y < 20 else QColor(30, 60, 220)
        for x in range(40):
            src.setPixelColor(x, y, col)
    assert src.save(str(img_path), "PNG")

    win = MainWindow(settings=Settings(backend=_MemoryBackend()))
    win.confirm_on_close = False
    try:
        win.controller.doc.page.width = 100.0
        win.controller.doc.page.height = 100.0
        ref = ReferenceItem(path=str(img_path), width_mm=100.0, height_mm=100.0, opacity=1.0)
        win.controller.add_reference(ref)

        import base64
        tools = AiTools(win)
        res = tools.tool_render_preview({
            "width_px": 200,
            "include_references": True,
        })
        assert res["ok"] is True
        assert res["references_drawn"] == 1
        rendered = QImage.fromData(base64.b64decode(res["png_base64"]), "PNG")
        assert not rendered.isNull()
        top_px = QColor(rendered.pixel(rendered.width() // 2, rendered.height() // 4))
        bot_px = QColor(rendered.pixel(rendered.width() // 2, rendered.height() * 3 // 4))
        assert top_px.red() > top_px.blue() + 80
        assert bot_px.blue() > bot_px.red() + 80
    finally:
        win.close()
