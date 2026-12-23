"""Issue #20（非左对齐时字体漂移）专项回归测试。"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication

from writerstudio.core.document import Document, DocumentObject, PageSpec, SourceSpec
from writerstudio.core.geometry import AffineTransform
from writerstudio.fonts.builder import (
    SOURCE_KIND_TEXT,
    TextSpec,
    make_text_object,
    render_text,
    update_text_object,
)
from writerstudio.fonts.layout import ALIGN_CENTER, ALIGN_LEFT, ALIGN_RIGHT, frame_box
from writerstudio.fonts.manager import FontManager
from writerstudio.ui.controller import DocumentController, snapshot_object
from writerstudio.ui.items import Handle, ObjectGraphicsItem


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture(scope="module")
def font_manager():
    fm = FontManager()
    assert fm.get("futural") is not None
    return fm


def _world_frame_left(obj: DocumentObject) -> float:
    lay = obj.meta.get("layout")
    box = frame_box(lay) if lay is not None else tuple(obj.source.data["layout_box"])
    pt = obj.transform.apply((box[0], box[1]))
    return pt[0]


def _world_frame_right(obj: DocumentObject) -> float:
    lay = obj.meta.get("layout")
    box = frame_box(lay) if lay is not None else tuple(obj.source.data["layout_box"])
    pt = obj.transform.apply((box[2], box[1]))
    return pt[0]


def _place_helper(doc: Document, obj: DocumentObject) -> None:
    """复用 MainWindow._place_object 的核心落位语义。"""
    from writerstudio.ui.main_window import MainWindow
    dummy = SimpleNamespace(
        controller=SimpleNamespace(doc=doc),
        _overlaps_existing=lambda _box: False,
    )
    MainWindow._place_object(dummy, obj)


def test_fixed_frame_center_and_right_stay_inside_frame(font_manager):
    fam = font_manager.get("futural")
    for align in (ALIGN_CENTER, ALIGN_RIGHT):
        spec = TextSpec(text="Hello world\nHi", font_names=["futural"],
                        size=8.0, frame_width=60.0, align=align)
        lay = render_text(spec, [fam])
        box = frame_box(lay)
        assert box is not None
        assert box[0] == pytest.approx(0.0)
        assert box[2] == pytest.approx(60.0)
        for st in lay.strokes():
            for px, _py in st.points:
                assert -1e-6 <= px <= 60.0 + 1e-6


def test_free_align_frame_box_wraps_all_strokes(qapp, font_manager):
    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    ctrl = DocumentController(doc)
    for align in (ALIGN_CENTER, ALIGN_RIGHT):
        spec = TextSpec(text="CenterMe", font_names=["futural"],
                        size=10.0, frame_width=0.0, align=align)
        obj = make_text_object(spec, font_manager)
        bbox = obj.local_bbox()
        lay = obj.meta["layout"]
        fbox = frame_box(lay)
        assert fbox is not None
        assert fbox[0] <= bbox.x0 + 1e-3
        assert fbox[2] >= bbox.x1 - 1e-3
        item = ObjectGraphicsItem(obj, ctrl)
        rect = item._frame_rect_or_extent()
        assert rect.left() <= bbox.x0 + 1e-3
        assert rect.right() >= bbox.x1 - 1e-3


def test_place_object_keeps_non_left_aligned_text_on_page(font_manager):
    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    for align in (ALIGN_LEFT, ALIGN_CENTER, ALIGN_RIGHT):
        spec = TextSpec(text="ABCDEFG", font_names=["futural"],
                        size=10.0, frame_width=0.0, align=align)
        obj = make_text_object(spec, font_manager)
        _place_helper(doc, obj)
        wbox = obj.world_bbox()
        assert wbox.x0 >= doc.page.margin - 1e-5
        assert wbox.x1 <= doc.page.width - doc.page.margin + 1e-5


@pytest.mark.parametrize("rot_deg", [0.0, 30.0])
def test_switch_alignment_no_drift_and_undo_restores_transform(qapp, font_manager, rot_deg):
    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    ctrl = DocumentController(doc)
    spec = TextSpec(text="Hello", font_names=["futural"],
                    size=10.0, frame_width=0.0, align=ALIGN_LEFT)
    obj = make_text_object(spec, font_manager)
    obj.transform = AffineTransform.translate(40.0, 120.0) @ AffineTransform.rotate(rot_deg)
    doc.add(obj)

    orig_t = obj.transform
    orig_anchor = obj.transform.apply((frame_box(obj.meta["layout"])[0], 0.0))

    # 依次切换：左 → 中 → 右 → 左，验证每次本地左缘在世界坐标下完全不动
    for target_align in (ALIGN_CENTER, ALIGN_RIGHT, ALIGN_LEFT):
        pre = snapshot_object(obj)
        next_spec = TextSpec.from_data(obj.source.data)
        next_spec.align = target_align
        update_text_object(obj, next_spec, font_manager, preserve_position=True)
        ctrl.replace_object(obj, pre, snapshot_object(obj), "切换对齐")

        cur_x0 = frame_box(obj.meta["layout"])[0]
        cur_anchor = obj.transform.apply((cur_x0, 0.0))
        assert cur_anchor[0] == pytest.approx(orig_anchor[0], abs=1e-4)
        assert cur_anchor[1] == pytest.approx(orig_anchor[1], abs=1e-4)

    # 三步撤销后对齐方式与变换均应精准还原
    for _ in range(3):
        ctrl.undo()
    assert obj.source.data["align"] == ALIGN_LEFT
    assert obj.transform.e == pytest.approx(orig_t.e, abs=1e-6)
    assert obj.transform.f == pytest.approx(orig_t.f, abs=1e-6)
    assert obj.transform.a == pytest.approx(orig_t.a, abs=1e-6)

    # 重做应回到最近一次状态
    ctrl.redo()
    assert obj.source.data["align"] == ALIGN_CENTER
    cur_x0 = frame_box(obj.meta["layout"])[0]
    cur_anchor = obj.transform.apply((cur_x0, 0.0))
    assert cur_anchor[0] == pytest.approx(orig_anchor[0], abs=1e-4)
    assert cur_anchor[1] == pytest.approx(orig_anchor[1], abs=1e-4)


def test_frame_width_toggle_zero_drift_and_text_edit_keeps_anchor(font_manager):
    for align in (ALIGN_CENTER, ALIGN_RIGHT):
        spec = TextSpec(text="ABCD", font_names=["futural"],
                        size=10.0, frame_width=0.0, align=align)
        obj = make_text_object(spec, font_manager)
        obj.transform = AffineTransform.translate(80.0, 100.0)
        left_before = _world_frame_left(obj)

        # fw=0 → fw=50：保持文本框左缘世界位置不动
        sp_fw = TextSpec.from_data(obj.source.data)
        sp_fw.frame_width = 50.0
        update_text_object(obj, sp_fw, font_manager, preserve_position=True)
        assert _world_frame_left(obj) == pytest.approx(left_before, abs=1e-4)

        # fw=50 → fw=0：仍保持左缘不动
        sp_free = TextSpec.from_data(obj.source.data)
        sp_free.frame_width = 0.0
        update_text_object(obj, sp_free, font_manager, preserve_position=True)
        assert _world_frame_left(obj) == pytest.approx(left_before, abs=1e-4)

        # 仅改文字内容（不改 align 和 fw 模式）：transform 不变，保留原对齐锚点语义
        t_before_text = obj.transform
        sp_more = TextSpec.from_data(obj.source.data)
        sp_more.text = "ABCDEFGHIJ"
        update_text_object(obj, sp_more, font_manager, preserve_position=True)
        assert obj.transform == t_before_text


def test_legacy_bad_layout_box_self_heals(qapp, font_manager):
    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    ctrl = DocumentController(doc)
    for align in (ALIGN_CENTER, ALIGN_RIGHT):
        spec = TextSpec(text="ABCDEF", font_names=["futural"],
                        size=10.0, frame_width=0.0, align=align)
        fresh = make_text_object(spec, font_manager)
        bbox = fresh.local_bbox()
        assert bbox.x0 < -1.0

        # 模拟加载旧版本 .wsproj：无 meta["layout"]，source.data["layout_box"][0] 被写死为 0.0
        legacy_data = dict(fresh.source.data)
        legacy_data["layout_box"] = [0.0, float(bbox.y1), max(float(bbox.x1), 2.0), float(bbox.y0)]
        obj = DocumentObject(
            name=fresh.name,
            source=SourceSpec(SOURCE_KIND_TEXT, legacy_data),
            local_strokes=[s.clone() for s in fresh.local_strokes],
            transform=AffineTransform.translate(60.0, 100.0),
        )
        doc.add(obj)
        item = ObjectGraphicsItem(obj, ctrl)
        healed = item._layout_box()
        assert healed is not None
        assert healed[0] <= bbox.x0 + 1e-3
        assert healed[2] >= bbox.x1 - 1e-3
        rect = item._frame_rect_or_extent()
        assert rect.left() <= bbox.x0 + 1e-3
        assert rect.right() >= bbox.x1 - 1e-3

        # 从旧坏框状态直接切换为左对齐也不应发生位置跳变
        old_world_left = obj.transform.apply((bbox.x0, 0.0))[0]
        sp_left = TextSpec.from_data(obj.source.data)
        sp_left.align = ALIGN_LEFT
        update_text_object(obj, sp_left, font_manager, preserve_position=True)
        new_world_left = obj.transform.apply((frame_box(obj.meta["layout"])[0], 0.0))[0]
        assert new_world_left == pytest.approx(old_world_left, abs=1e-4)


class _FakeDragEvent:
    def __init__(self, scene_pos: QPointF):
        self._scene_pos = scene_pos

    def scenePos(self) -> QPointF:
        return self._scene_pos

    def accept(self) -> None:
        pass


@pytest.mark.parametrize("align", [ALIGN_CENTER, ALIGN_RIGHT])
@pytest.mark.parametrize("handle", [Handle.R, Handle.L])
def test_frame_drag_from_free_non_left_no_jump_and_undo(qapp, font_manager, align, handle):
    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    ctrl = DocumentController(doc)
    spec = TextSpec(text="ABCDEFG", font_names=["futural"],
                    size=10.0, frame_width=0.0, align=align)
    obj = make_text_object(spec, font_manager)
    obj.transform = AffineTransform.translate(90.0, 120.0)
    doc.add(obj)

    orig_t = obj.transform
    orig_left = _world_frame_left(obj)
    orig_right = _world_frame_right(obj)

    def _reflow(model, w):
        sp = TextSpec.from_data(model.source.data)
        sp.frame_width = max(0.0, float(w))
        update_text_object(model, sp, font_manager)

    ctrl.text_frame_resizing = _reflow
    ctrl.frame_resize_finish = lambda _m, _p: False

    item = ObjectGraphicsItem(obj, ctrl)
    start_pos = item.transform().map(item._handle_positions()[handle])
    item._begin_frame_drag(_FakeDragEvent(start_pos), handle)
    delta = 15.0 if handle == Handle.R else -15.0
    item.mouseMoveEvent(_FakeDragEvent(QPointF(start_pos.x() + delta, start_pos.y())))
    item.mouseReleaseEvent(_FakeDragEvent(QPointF(start_pos.x() + delta, start_pos.y())))

    assert obj.source.data["frame_width"] > 0.0
    if handle == Handle.R:
        # 拖右缘手柄：世界左缘不动，右缘随鼠标外扩
        assert _world_frame_left(obj) == pytest.approx(orig_left, abs=1e-4)
        assert _world_frame_right(obj) == pytest.approx(orig_right + 15.0, abs=1e-4)
    else:
        # 拖左缘手柄：世界右缘不动，左缘随鼠标外扩
        assert _world_frame_right(obj) == pytest.approx(orig_right, abs=1e-4)
        assert _world_frame_left(obj) == pytest.approx(orig_left - 15.0, abs=1e-4)

    # 一次撤销同时还原 frame_width 与 transform
    ctrl.undo()
    assert obj.source.data["frame_width"] == pytest.approx(0.0)
    assert obj.transform.e == pytest.approx(orig_t.e, abs=1e-5)
    assert obj.transform.f == pytest.approx(orig_t.f, abs=1e-5)


@pytest.mark.parametrize("align", [ALIGN_CENTER, ALIGN_RIGHT])
def test_frame_drag_back_to_original_width_undo_no_drift(qapp, font_manager, align):
    """自由非左对齐文本拖右缘手柄拉宽后再拖回原宽松手，撤销应完整还原 fw 与 transform。"""
    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    ctrl = DocumentController(doc)
    spec = TextSpec(text="ABCDEFG", font_names=["futural"],
                    size=10.0, frame_width=0.0, align=align)
    obj = make_text_object(spec, font_manager)
    obj.transform = AffineTransform.translate(90.0, 120.0)
    doc.add(obj)

    orig_t = obj.transform
    orig_world_left = obj.world_bbox().x0

    def _reflow(model, w):
        sp = TextSpec.from_data(model.source.data)
        sp.frame_width = max(0.0, float(w))
        update_text_object(model, sp, font_manager)

    ctrl.text_frame_resizing = _reflow
    ctrl.frame_resize_finish = lambda _m, _p: False

    item = ObjectGraphicsItem(obj, ctrl)
    start_pos = item.transform().map(item._handle_positions()[Handle.R])
    item._begin_frame_drag(_FakeDragEvent(start_pos), Handle.R)
    item.mouseMoveEvent(_FakeDragEvent(QPointF(start_pos.x() + 15.0, start_pos.y())))
    item.mouseMoveEvent(_FakeDragEvent(QPointF(start_pos.x(), start_pos.y())))
    item.mouseReleaseEvent(_FakeDragEvent(QPointF(start_pos.x(), start_pos.y())))

    ctrl.undo()
    assert obj.source.data["frame_width"] == pytest.approx(0.0)
    assert obj.transform.e == pytest.approx(orig_t.e, abs=1e-5)
    assert obj.transform.f == pytest.approx(orig_t.f, abs=1e-5)
    assert obj.world_bbox().x0 == pytest.approx(orig_world_left, abs=1e-4)


def test_continue_overflow_text_next_page_aligns_with_compensated_src(qapp, font_manager):
    """自由居中溢出文本跨页续写时，下一页接力框应继承补偿后的源框变换。"""
    from writerstudio.ui.main_window import MainWindow

    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    ctrl = DocumentController(doc)
    src = make_text_object(
        TextSpec(
            text="Line1\nLine2\nLine3\nLine4",
            font_names=["futural"],
            size=8.0,
            frame_width=0.0,
            frame_height=12.0,
            align=ALIGN_CENTER,
        ),
        font_manager,
    )
    src.transform = AffineTransform.translate(90.0, 150.0)
    doc.add(src)
    assert bool(src.meta.get("has_overflow"))
    orig_e = src.transform.e

    dummy = SimpleNamespace(
        controller=ctrl,
        font_manager=font_manager,
        canvas=SimpleNamespace(sync_scene=lambda: None, select_object=lambda _o: None),
        _refresh_page_bar=lambda: None,
        _place_object=lambda o: MainWindow._place_object(
            SimpleNamespace(
                controller=SimpleNamespace(doc=doc),
                _overlaps_existing=lambda _b: False,
            ),
            o,
        ),
    )
    MainWindow._continue_overflow_text(dummy, src, same_page=False)

    assert doc.page_count == 2
    assert len(doc.pages[1].objects) == 1
    next_obj = doc.pages[1].objects[0]
    assert src.transform.e < orig_e - 1.0
    assert next_obj.transform.e == pytest.approx(src.transform.e, abs=1e-6)
    assert next_obj.transform.f == pytest.approx(src.transform.f, abs=1e-6)


def test_edit_flow_chain_fw0_align_change_no_drift(font_manager):
    """串联链中 fw=0 的文本改对齐时，先更新自身补偿再 sync_flow_style 避免零漂移失效。"""
    from writerstudio.fonts.flow import reflow_flow_chain, sync_flow_style

    doc = Document(page=PageSpec(width=210.0, height=297.0, margin=15.0))
    head = make_text_object(
        TextSpec(
            text="Hello",
            font_names=["futural"],
            size=10.0,
            frame_width=0.0,
            align=ALIGN_CENTER,
            flow_id="f1",
            flow_index=0,
        ),
        font_manager,
    )
    head.transform = AffineTransform.translate(90.0, 120.0)
    tail = make_text_object(
        TextSpec(
            text="",
            font_names=["futural"],
            size=10.0,
            frame_width=40.0,
            align=ALIGN_CENTER,
            flow_id="f1",
            flow_index=1,
        ),
        font_manager,
    )
    doc.add(head)
    doc.add(tail)

    left_before = head.world_bbox().x0
    new_spec = TextSpec.from_data(head.source.data)
    new_spec.align = ALIGN_LEFT

    # 按修复后 MainWindow._edit_object 的顺序执行
    update_text_object(head, new_spec, font_manager, preserve_position=True)
    sync_flow_style(doc, "f1", new_spec)
    reflow_flow_chain(doc, "f1", font_manager)

    assert head.world_bbox().x0 == pytest.approx(left_before, abs=1e-4)
    assert tail.source.data["align"] == ALIGN_LEFT
