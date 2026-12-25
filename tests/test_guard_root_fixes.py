"""针对「用 Guard 掩盖根因」清理重构的专项回归测试。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPointF, Qt
from PySide6.QtWidgets import QApplication

from writerstudio.content.stroke_edits import record_delete
from writerstudio.core.document import Document, PageSpec
from writerstudio.core.geometry import AffineTransform
from writerstudio.core.strokes import Stroke
from writerstudio.fonts.builder import (
    CUSTOM_NAME_KEY,
    TextSpec,
    _text_box_x0,
    clean_object_name,
    make_text_object,
    text_layout_box,
)
from writerstudio.fonts.layout import ALIGN_CENTER, ALIGN_RIGHT
from writerstudio.fonts.manager import FontManager
from writerstudio.perturb.apply import apply_perturb
from writerstudio.perturb.params import PerturbParams
from writerstudio.project import object_from_data, object_to_data
from writerstudio.ui.controller import DocumentController
from writerstudio.ui.items import Handle, ObjectGraphicsItem
from writerstudio.ui.main_window import MainWindow
from writerstudio.ui.perturb_panel import PerturbPanel
from writerstudio.ui.reference_panel import ReferencePanel
from writerstudio.ui.stroke_editor import StrokeEditor
from writerstudio.ui.style import block_signals
from writerstudio.ui.text_props_panel import TextPropsPanel
from writerstudio.ui.undo_panel import UndoPanel


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    return app


@pytest.fixture(scope="module")
def font_manager():
    return FontManager()


def test_apply_perturb_does_not_double_apply_stroke_edits(font_manager):
    """删 1 条笔画后多次切换扰动参数，笔画数必须恒为 raw - 1，且保留自定义名与 font_seed。"""
    fam = font_manager.entries()[0].name
    spec = TextSpec(text="ABC", font_names=[fam], size=10.0, font_seed=42)
    obj = make_text_object(spec, font_manager, name="我的标题")
    raw_len = len(obj.local_strokes)
    assert raw_len >= 5

    record_delete(obj.source.data, 0, raw_len)
    obj.local_strokes.pop(0)
    assert len(obj.local_strokes) == raw_len - 1

    # 连续开启、调整、关闭、再开启扰动，绝不能再次删掉下一条笔画
    for params in (
        PerturbParams.natural(10.0, seed=1),
        PerturbParams.natural(10.0, seed=99),
        PerturbParams(enabled=False),
        PerturbParams.natural(10.0, seed=7),
    ):
        assert apply_perturb(obj, params, font_manager) is True
        assert len(obj.local_strokes) == raw_len - 1
        assert obj.name == "我的标题"
        assert obj.source.data.get(CUSTOM_NAME_KEY) == "我的标题"
        assert obj.source.data.get("font_seed") == 42


def test_flow_frame_resize_tap_without_change_pushes_no_empty_undo(qapp, font_manager):
    """串联文本框手柄原地轻点松手（未改宽高/变换）不应推入空撤销命令。"""
    win = MainWindow()
    win.confirm_on_close = False
    try:
        fam = font_manager.entries()[0].name
        spec = TextSpec(
            text="测试串联框文本",
            font_names=[fam],
            size=8.0,
            frame_width=60.0,
            frame_height=30.0,
            flow_id="flow_tap",
            flow_index=0,
        )
        obj = make_text_object(spec, font_manager)
        win.controller.doc.add(obj)
        n_before = win.controller.undo_stack.count()

        win._on_frame_resize_begin(obj)
        assert win._flush_frame_resize(obj, obj.transform) is True
        assert win.controller.undo_stack.count() == n_before

        # 实际调整宽度后松手，仍应正常产生撤销项且可撤销
        win._on_frame_resize_begin(obj)
        win._queue_frame_reflow(obj, "text", 45.0)
        assert win._flush_frame_resize(obj, obj.transform) is True
        assert win.controller.undo_stack.count() == n_before + 1
        assert obj.source.data["frame_width"] == pytest.approx(45.0)
        win.controller.undo()
        assert obj.source.data["frame_width"] == pytest.approx(60.0)
    finally:
        win.close()


def test_stroke_editor_world_setter_rebuilds_index_for_same_length_list(qapp):
    """替换为等长的新 world 笔画列表后，空间索引必须自动标脏重建并准确命中。"""

    class _FakeCanvas(QObject):
        def current_zoom(self):
            return 4.0

    se = StrokeEditor(_FakeCanvas())
    se.world = [Stroke([(0, 0), (10, 0)])]
    c1 = se._candidate_strokes(QPointF(5, 0), 2.0)
    assert 0 in c1
    assert se._grid_dirty is False

    # 等长替换：长度仍为 1，旧 _grid_len 猜法会完全漏检
    se.world = [Stroke([(100, 100), (110, 100)])]
    assert se._grid_dirty is True
    assert 0 not in se._candidate_strokes(QPointF(5, 0), 2.0)
    assert 0 in se._candidate_strokes(QPointF(105, 100), 2.0)


@pytest.mark.parametrize("align", [ALIGN_CENTER, ALIGN_RIGHT])
def test_object_from_data_normalizes_legacy_pua_name_and_layout_box(font_manager, align):
    """加载旧存档时在入口规范化 PUA 脏名称与自由非左对齐坏 layout_box。"""
    fam = font_manager.entries()[0].name
    obj = make_text_object(
        TextSpec(text="Hello", font_names=[fam], size=10.0, frame_width=0.0, align=align),
        font_manager,
    )
    data = object_to_data(obj)
    # 模拟旧版脏存档：名称带 PUA，layout_box 硬编码 x0 = 0
    data["name"] = "文本：\uE100测试"
    data["source"]["data"]["layout_box"] = [0.0, 8.0, 10.0, -2.5]

    loaded = object_from_data(data)
    assert "\uE100" not in loaded.name
    assert loaded.name == clean_object_name(data["name"])

    box = text_layout_box(loaded)
    assert box is not None
    assert loaded.source.data["layout_box"] == pytest.approx(list(box))
    assert _text_box_x0(loaded) == pytest.approx(box[0])
    assert box[0] < -1.0

    # 普通不含 PUA 的默认对象名不受影响
    plain = object_from_data({
        "name": "对象",
        "source": {"kind": "static", "data": {}},
        "transform": [1, 0, 0, 1, 0, 0],
        "strokes": [],
    })
    assert plain.name == "对象"


def test_undo_panel_disconnects_on_delete_and_int_modifiers_accepted(qapp, font_manager):
    """UndoPanel 销毁后触发 cleanChanged 不报错；文本 item 接收整型 modifiers 不抛 TypeError。"""
    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    ctrl = DocumentController(doc)
    panel = UndoPanel(ctrl)
    panel.deleteLater()
    qapp.sendPostedEvents(None, 0)
    qapp.processEvents()
    # 销毁后 undo_stack 仍可安全发信号
    ctrl.undo_stack.setClean()
    ctrl.undo_stack.cleanChanged.emit(True)

    # 文本 ObjectGraphicsItem 接收整型 modifiers=0 合成事件不抛 TypeError
    fam = font_manager.entries()[0].name
    obj = make_text_object(TextSpec(text="Hi", font_names=[fam], size=10.0), font_manager)
    obj.transform = AffineTransform.translate(20.0, 20.0)
    doc.add(obj)
    item = ObjectGraphicsItem(obj, ctrl)
    item.setSelected(True)

    class _IntModEvent:
        def button(self):
            return Qt.LeftButton

        def pos(self):
            return item._handle_positions()[Handle.R]

        def scenePos(self):
            return item.transform().map(self.pos())

        def modifiers(self):
            return 0

        def accept(self):
            pass

    item.mousePressEvent(_IntModEvent())
    assert item._drag_kind == "frame"


def test_block_signals_and_panels_restore_state_on_exception(qapp, font_manager):
    """block_signals 及迁入后的面板在发生异常时仍必须恢复原信号屏蔽状态。"""
    ctrl = DocumentController(Document())
    ref_panel = ReferencePanel(ctrl)
    tp = TextPropsPanel(font_manager)
    pp = PerturbPanel()
    try:
        # 1) block_signals 异常后还原各控件原始阻塞状态
        tp.size_spin.blockSignals(True)
        with pytest.raises(RuntimeError, match="boom"):
            with block_signals(tp.size_spin, tp.cs_spin):
                assert tp.size_spin.signalsBlocked() is True
                assert tp.cs_spin.signalsBlocked() is True
                raise RuntimeError("boom")
        assert tp.size_spin.signalsBlocked() is True
        assert tp.cs_spin.signalsBlocked() is False
        tp.size_spin.blockSignals(False)

        # 2) PerturbPanel._suppress_loading 异常后复位 _loading
        assert pp._loading is False
        with pytest.raises(RuntimeError, match="boom"):
            with pp._suppress_loading():
                assert pp._loading is True
                raise RuntimeError("boom")
        assert pp._loading is False

        # 3) ReferencePanel 已无裸 _loading 标志
        assert not hasattr(ref_panel, "_loading")
        assert not hasattr(tp, "_loading")
    finally:
        ref_panel.close()
        tp.close()
        pp.close()
