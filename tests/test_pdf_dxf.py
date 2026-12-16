"""PDF 与 CAD DXF 全链路导入、导出、参考层、持久化、UI 与 AI 工具闭环测试。"""

from __future__ import annotations

import math
import os
import shutil
import zlib
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from writerstudio.content.builder import (  # noqa: E402
    SOURCE_DXF,
    SOURCE_PDF,
    make_dxf_object,
    make_pdf_object,
    regenerate_content_object,
)
from writerstudio.content.dxf_import import (  # noqa: E402
    dxf_available,
    import_dxf,
    inspect_dxf,
)
from writerstudio.content.pdf_import import (  # noqa: E402
    import_pdf,
    optimize_pdf_strokes,
    pdf_available,
    pdf_info,
    pdf_page_count,
)
from writerstudio.content.pdf_text import (  # noqa: E402
    extract_pdf_text_spans,
    extract_pdf_text_spans_builtin,
)
from writerstudio.core.document import (  # noqa: E402
    Document,
    DocumentObject,
    PageSpec,
    SourceSpec,
)
from writerstudio.core.geometry import BBox  # noqa: E402
from writerstudio.core.reference import KIND_PDF, ReferenceItem  # noqa: E402
from writerstudio.core.strokes import ROLE_GLYPH, ROLE_STRUCTURE, Stroke  # noqa: E402
from writerstudio.export import (  # noqa: E402
    page_to_dxf,
    page_to_pdf,
    save_page_dxf,
    save_page_pdf,
)
from writerstudio.fonts.manager import FontManager  # noqa: E402
from writerstudio.machine.config import GCodeConfig  # noqa: E402
from writerstudio.machine.gcode_gen import generate_from_document  # noqa: E402
from writerstudio.perturb.apply import apply_perturb, supports_perturb  # noqa: E402
from writerstudio.perturb.params import PerturbParams  # noqa: E402
from writerstudio.project import (  # noqa: E402
    ProjectData,
    load_project,
    regenerate_all,
    save_project,
)
from writerstudio.settings import K_AI_ENABLED, Settings, _MemoryBackend  # noqa: E402
from writerstudio.ui.controller import DocumentController  # noqa: E402
from writerstudio.ui.items import ReferenceGraphicsItem  # noqa: E402
from writerstudio.ui.reference_panel import make_reference_from_file  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


# ---------------------------------------------------------------------------
# 辅助：构造测试用 DXF 与 PDF 文件
# ---------------------------------------------------------------------------

def _dxf_pairs_text(pairs: list[tuple[int, str | int | float]]) -> str:
    lines: list[str] = []
    for c, v in pairs:
        lines.append(str(c))
        lines.append(str(v))
    return "\n".join(lines) + "\n"


def _build_comprehensive_dxf(path: Path) -> None:
    """生成包含丰富实体的 ASCII DXF（mm）：LINE/LWPOLYLINE(+bulge)/CIRCLE/ARC/ELLIPSE/SPLINE/SOLID/INSERT/隐藏层。"""
    p: list[tuple[int, object]] = [
        # HEADER
        (0, "SECTION"), (2, "HEADER"),
        (9, "$ACADVER"), (1, "AC1015"),
        (9, "$INSUNITS"), (70, 4),  # mm
        (9, "$MEASUREMENT"), (70, 1),
        (0, "ENDSEC"),
        # TABLES (LAYER: 0, OUTLINE, OFF_LAYER, FROZEN_LAYER)
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "LAYER"), (70, 4),
        (0, "LAYER"), (2, "0"), (70, 0), (62, 7),
        (0, "LAYER"), (2, "OUTLINE"), (70, 0), (62, 7),
        (0, "LAYER"), (2, "OFF_LAYER"), (70, 0), (62, -1),      # 负颜色 = 关闭
        (0, "LAYER"), (2, "FROZEN_LAYER"), (70, 1), (62, 7),   # bit 1 = 冻结
        (0, "ENDTAB"), (0, "ENDSEC"),
        # BLOCKS: PART (含 1 条从 (0,0) 到 (10,0) 的线段)
        (0, "SECTION"), (2, "BLOCKS"),
        (0, "BLOCK"), (8, "0"), (2, "PART"), (70, 0), (10, 0), (20, 0),
        (0, "LINE"), (8, "0"), (10, 0), (20, 0), (11, 10), (21, 0),
        (0, "ENDBLK"),
        (0, "ENDSEC"),
        # ENTITIES
        (0, "SECTION"), (2, "ENTITIES"),
        # 1) LINE: (0,0)-(50,0) on OUTLINE
        (0, "LINE"), (8, "OUTLINE"), (10, 0), (20, 0), (11, 50), (21, 0),
        # 2) LWPOLYLINE with bulge=1.0 (半圆) from (0,10) to (20,10), non-closed
        (0, "LWPOLYLINE"), (8, "OUTLINE"), (90, 2), (70, 0),
        (10, 0), (20, 10), (42, 1.0),
        (10, 20), (20, 10), (42, 0.0),
        # 3) CIRCLE center (30,30) r=10
        (0, "CIRCLE"), (8, "OUTLINE"), (10, 30), (20, 30), (40, 10),
        # 4) ARC center (60,20) r=10 0..90 deg
        (0, "ARC"), (8, "OUTLINE"), (10, 60), (20, 20), (40, 10), (50, 0), (51, 90),
        # 5) ELLIPSE center (80,30) major=(10,0) ratio=0.5 0..pi
        (0, "ELLIPSE"), (8, "OUTLINE"), (10, 80), (20, 30), (11, 10), (21, 0), (40, 0.5), (41, 0), (42, math.pi),
        # 6) SPLINE degree=2 ctrlpts (0,40), (15,55), (30,40)
        (0, "SPLINE"), (8, "OUTLINE"), (70, 8), (71, 2), (72, 6), (73, 3),
        (40, 0), (40, 0), (40, 0), (40, 1), (40, 1), (40, 1),
        (10, 0), (20, 40), (10, 15), (20, 55), (10, 30), (20, 40),
        # 7) SOLID Z 字形顶点 (0,60), (10,60), (0,70), (10,70) -> 应重排为正方形无交叉
        (0, "SOLID"), (8, "OUTLINE"),
        (10, 0), (20, 60), (11, 10), (21, 60), (12, 0), (22, 70), (13, 10), (23, 70),
        # 8) INSERT PART at (100,0) scale 2 rotate 90deg -> (100,0)-(100,20)
        (0, "INSERT"), (8, "DETAILS"), (2, "PART"),
        (10, 100), (20, 0), (41, 2), (42, 2), (50, 90),
        # 9) TEXT 实体（应产生友好提示）
        (0, "TEXT"), (8, "OUTLINE"), (10, 5), (20, 5), (40, 3), (1, "NOTE"),
        # 10) 关闭与冻结图层实体（默认应被跳过）
        (0, "LINE"), (8, "OFF_LAYER"), (10, -500), (20, -500), (11, 500), (21, 500),
        (0, "LINE"), (8, "FROZEN_LAYER"), (10, 0), (20, 0), (11, 300), (21, 300),
        (0, "ENDSEC"), (0, "EOF"),
    ]
    path.write_text(_dxf_pairs_text(p), encoding="utf-8")


def _build_pdf_bytes(
    pages_specs: list[tuple[float, float, bytes, dict[str, bytes] | None, int]],
    *,
    compress: bool = False,
) -> bytes:
    """构造标准多页 PDF 1.4 字节流。

    ``pages_specs`` 每项：``(w_mm, h_mm, content_bytes, xobjects_dict, rotate_deg)``。
    """
    mm2pt = 72.0 / 25.4
    objs: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    catalog_id = add_obj(b"")  # 1
    pages_id = add_obj(b"")    # 2
    kid_ids: list[int] = []

    for w_mm, h_mm, raw_stream, xobjs, rot in pages_specs:
        stream_data = zlib.compress(raw_stream) if compress else raw_stream
        flt = "/Filter /FlateDecode " if compress else ""
        content_id = add_obj(
            f"<< {flt}/Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream"
        )
        res_str = "<< >>"
        if xobjs:
            xentries = []
            for xname, xstream in xobjs.items():
                xs = zlib.compress(xstream) if compress else xstream
                xid = add_obj(
                    (f"<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] "
                     f"{flt}/Length {len(xs)} >>\nstream\n").encode("ascii")
                    + xs + b"\nendstream"
                )
                xentries.append(f"/{xname} {xid} 0 R")
            res_str = f"<< /XObject << {' '.join(xentries)} >> >>"

        rot_part = f"/Rotate {rot} " if rot else ""
        page_id = add_obj(
            (f"<< /Type /Page /Parent {pages_id} 0 R "
             f"/MediaBox [0 0 {w_mm * mm2pt:.4f} {h_mm * mm2pt:.4f}] "
             f"{rot_part}/Resources {res_str} /Contents {content_id} 0 R >>").encode("ascii")
        )
        kid_ids.append(page_id)

    objs[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
    kids_str = " ".join(f"{k} 0 R" for k in kid_ids)
    objs[pages_id - 1] = (
        f"<< /Type /Pages /Kids [{kids_str}] /Count {len(kid_ids)} >>".encode("ascii")
    )

    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, body in enumerate(objs, 1):
        offsets.append(len(buf))
        buf.extend(f"{i} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (f"trailer\n<< /Size {len(objs) + 1} /Root {catalog_id} 0 R >>\n"
         f"startxref\n{xref}\n%%EOF\n").encode("ascii")
    )
    return bytes(buf)


# ===========================================================================
# 1. DXF 导入与探测闭环
# ===========================================================================

def test_dxf_import_entities_layers_units_and_solid(tmp_path):
    assert dxf_available() is True
    p = tmp_path / "mech.dxf"
    _build_comprehensive_dxf(p)

    info = inspect_dxf(p)
    assert info["unit_name"] == "mm"
    assert "OUTLINE" in info["layers"]
    assert "DETAILS" in info["layers"]

    res = import_dxf(p)
    # 关闭/冻结层被跳过，整体范围 X: 0..100, Y: 0..70
    assert res.width == pytest.approx(100.0, abs=0.5)
    assert res.height == pytest.approx(70.0, abs=0.5)
    assert all(s.role == ROLE_STRUCTURE for s in res.strokes)
    # 含 LINE/LWPOLYLINE/CIRCLE/ARC/ELLIPSE/SPLINE/SOLID/INSERT = 8 条几何笔画
    assert len(res.strokes) == 8
    assert any("文字实体" in w for w in res.warnings)

    # 仅筛选 DETAILS 图层（BLOCK 内的 0 层实体应继承 INSERT 的 DETAILS 图层）
    det = import_dxf(p, layers=["details"])
    assert len(det.strokes) == 1
    assert det.height == pytest.approx(20.0, abs=0.1)

    # 强制显式选中关闭图层：应只出该直线
    off_only = import_dxf(p, layers=["OFF_LAYER"])
    assert len(off_only.strokes) == 1
    assert off_only.width == pytest.approx(1000.0, abs=0.5)

    # 目标宽度缩放
    scaled = import_dxf(p, target_width_mm=50.0)
    assert scaled.width == pytest.approx(50.0, abs=0.1)
    assert scaled.height == pytest.approx(35.0, abs=0.2)


def test_dxf_units_ocs_mirror_gbk_and_binary_error(tmp_path):
    # 1) 英寸 + OCS (0,0,-1) 镜像 + GBK 中文图层名
    dxf_txt = _dxf_pairs_text([
        (0, "SECTION"), (2, "HEADER"),
        (9, "$INSUNITS"), (70, 1),  # inches
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"),
        # OCS 镜像圆：圆心 (2, 1), 半径 1, ez=-1 -> OCS x 翻转后边界 X: [-3, -1] 宽 2 in = 50.8 mm
        (0, "CIRCLE"), (8, "中文图层"), (10, 2), (20, 1), (40, 1), (230, -1),
        (0, "ENDSEC"), (0, "EOF"),
    ])
    gbk_path = tmp_path / "gbk.dxf"
    gbk_path.write_bytes(dxf_txt.encode("gb18030"))
    res = import_dxf(gbk_path)
    assert res.unit_name == "in"
    assert res.layers == ["中文图层"]
    assert res.width == pytest.approx(50.8, abs=0.2)
    assert res.height == pytest.approx(50.8, abs=0.2)

    # 单位覆盖为 cm：2 -> 20 mm
    res_cm = import_dxf(gbk_path, unit_override="cm")
    assert res_cm.width == pytest.approx(20.0, abs=0.1)

    # 2) 二进制 DXF：未装 ezdxf 时给出可读中文错误（若装了则不能误报错）
    bin_path = tmp_path / "bin.dxf"
    bin_path.write_bytes(b"AutoCAD Binary DXF\r\n\x1a\x00invalid")
    with pytest.raises(ValueError):
        import_dxf(bin_path)


def test_dxf_polyline_with_bulge_and_vertex(tmp_path):
    dxf_txt = _dxf_pairs_text([
        (0, "SECTION"), (2, "ENTITIES"),
        (0, "POLYLINE"), (8, "0"), (70, 1),
        (0, "VERTEX"), (8, "0"), (10, 0), (20, 0),
        (0, "VERTEX"), (8, "0"), (10, 40), (20, 0),
        (0, "VERTEX"), (8, "0"), (10, 40), (20, 20),
        (0, "VERTEX"), (8, "0"), (10, 0), (20, 20),
        (0, "SEQEND"),
        (0, "ENDSEC"), (0, "EOF"),
    ])
    p = tmp_path / "poly.dxf"
    p.write_text(dxf_txt, encoding="utf-8")
    res = import_dxf(p)
    assert len(res.strokes) == 1
    assert res.strokes[0].closed is True
    assert res.width == pytest.approx(40.0, abs=0.1)
    assert res.height == pytest.approx(20.0, abs=0.1)


# ===========================================================================
# 2. DXF 导出 <-> 导入往返闭环
# ===========================================================================

def test_dxf_export_roundtrip_and_visibility(tmp_path):
    doc = Document(page=PageSpec(200.0, 150.0, 10.0))
    vis_obj = DocumentObject(name="外框/A:1", source=SourceSpec("static", {}))
    vis_obj.local_strokes = [
        Stroke([(10.0, 20.0), (90.0, 20.0), (90.0, 60.0), (10.0, 60.0)], closed=True),
        Stroke([(15.0, 25.0)], closed=False),
    ]
    hidden_obj = DocumentObject(name="隐藏层", source=SourceSpec("static", {}))
    hidden_obj.visible = False
    hidden_obj.local_strokes = [Stroke([(0.0, 0.0), (180.0, 120.0)], closed=False)]
    doc.add(vis_obj)
    doc.add(hidden_obj)

    text = page_to_dxf(doc)
    assert "$INSUNITS\n70\n4" in text
    assert "隐藏层" not in text

    out = tmp_path / "roundtrip.dxf"
    n = save_page_dxf(doc, str(out))
    assert n == 1

    back = import_dxf(out)
    assert len(back.strokes) == 1  # POINT 不作为折线，LWPOLYLINE 为 1 条
    assert back.strokes[0].closed is True
    assert back.width == pytest.approx(80.0, abs=0.1)
    assert back.height == pytest.approx(40.0, abs=0.1)


# ===========================================================================
# 3. PDF 导出 + 双引擎导入闭环（白底剔除 / 多页 / FlateDecode / Form / Bezier）
# ===========================================================================

def test_pdf_export_and_reimport_strips_white_background(qapp, tmp_path):
    assert pdf_available() is True
    doc = Document(page=PageSpec(297.0, 210.0, 10.0))
    obj = DocumentObject(name="几何", source=SourceSpec("static", {}))
    obj.local_strokes = [
        Stroke([(20.0, 30.0), (120.0, 30.0), (120.0, 80.0), (20.0, 80.0)], closed=True)
    ]
    doc.add(obj)

    # 非透明白底与透明底 PDF
    pdf_white = tmp_path / "white.pdf"
    pdf_trans = tmp_path / "trans.pdf"
    assert save_page_pdf(doc, str(pdf_white), transparent=False) == 1
    assert save_page_pdf(doc, str(pdf_trans), transparent=True) == 1
    assert page_to_pdf(doc, transparent=False).startswith(b"%PDF-1.4")

    # 用 PySide6 QtPdf 核对物理页尺寸
    from PySide6.QtPdf import QPdfDocument
    qdoc = QPdfDocument()
    try:
        assert qdoc.load(str(pdf_white)) == QPdfDocument.Error.None_
        sz = qdoc.pagePointSize(0)
        assert sz.width() * 25.4 / 72.0 == pytest.approx(297.0, abs=0.2)
        assert sz.height() * 25.4 / 72.0 == pytest.approx(210.0, abs=0.2)
    finally:
        qdoc.close()

    # 内置引擎读取白底 PDF：不得把 297x210 的白底矩形误导进来
    r_builtin = import_pdf(pdf_white, engine="builtin")
    assert len(r_builtin.strokes) == 1
    assert r_builtin.width == pytest.approx(100.0, abs=0.3)
    assert r_builtin.height == pytest.approx(50.0, abs=0.3)

    if shutil.which("pdftocairo"):
        r_cairo = import_pdf(pdf_white, engine="pdftocairo")
        assert len(r_cairo.strokes) == 1
        assert r_cairo.width == pytest.approx(100.0, abs=0.6)
        assert r_cairo.height == pytest.approx(50.0, abs=0.6)

        r_cairo_t = import_pdf(pdf_trans, engine="pdftocairo")
        assert len(r_cairo_t.strokes) == 1


def test_pdf_builtin_multipage_flate_xobject_bezier_and_empty_scan(tmp_path):
    mm2pt = 72.0 / 25.4
    # 第 1 页：压缩流 + Form XObject Do + 三次贝塞尔曲线
    xobj_stream = (
        f"0 0 0 RG 1 w 0 0 m {30 * mm2pt:.3f} 0 l {30 * mm2pt:.3f} {20 * mm2pt:.3f} l S\n"
    ).encode("ascii")
    p1_stream = (
        f"q 1 0 0 1 {10 * mm2pt:.3f} {10 * mm2pt:.3f} cm /F1 Do Q\n"
        f"0 0 m {10 * mm2pt:.3f} {20 * mm2pt:.3f} {30 * mm2pt:.3f} {20 * mm2pt:.3f} {40 * mm2pt:.3f} 0 c S\n"
    ).encode("ascii")
    # 第 2 页：仅纯白背景（模拟无矢量纯位图页面）
    p2_stream = f"1 1 1 rg 0 0 {100 * mm2pt:.3f} {100 * mm2pt:.3f} re f\n".encode("ascii")

    pdf_bytes = _build_pdf_bytes([
        (120.0, 80.0, p1_stream, {"F1": xobj_stream}, 0),
        (100.0, 100.0, p2_stream, None, 0),
    ], compress=True)
    mp = tmp_path / "multi.pdf"
    mp.write_bytes(pdf_bytes)

    info = pdf_info(mp)
    assert info["page_count"] == 2
    assert pdf_page_count(mp) == 2

    r1 = import_pdf(mp, page_index=0, engine="builtin")
    assert r1.engine == "builtin"
    assert len(r1.strokes) == 2
    assert r1.width == pytest.approx(40.0, abs=0.5)

    r2 = import_pdf(mp, page_index=1, engine="builtin")
    assert r2.strokes == []
    assert r2.warnings

    with pytest.raises(ValueError):
        import_pdf(mp, page_index=2, engine="builtin")


# ===========================================================================
# 4. 对象构建、手写扰动、项目持久化与缓存失效
# ===========================================================================

def test_pdf_dxf_objects_perturb_and_wsproj_roundtrip(tmp_path):
    dxf_p = tmp_path / "box.dxf"
    _build_comprehensive_dxf(dxf_p)
    pdf_doc = Document(page=PageSpec(100.0, 80.0, 5.0))
    o = DocumentObject(name="线", source=SourceSpec("static", {}))
    o.local_strokes = [Stroke([(10.0, 10.0), (50.0, 10.0), (50.0, 40.0)], closed=True)]
    pdf_doc.add(o)
    pdf_p = tmp_path / "shape.pdf"
    save_page_pdf(pdf_doc, str(pdf_p))

    dxf_obj = make_dxf_object(str(dxf_p), target_width_mm=60.0)
    pdf_obj = make_pdf_object(str(pdf_p), target_width_mm=40.0)
    assert dxf_obj.source.kind == SOURCE_DXF
    assert pdf_obj.source.kind == SOURCE_PDF
    assert supports_perturb(dxf_obj)
    assert supports_perturb(pdf_obj)

    p_on = PerturbParams(enabled=True, line_wobble=0.3, seed=7)
    assert apply_perturb(dxf_obj, p_on) is True
    assert apply_perturb(pdf_obj, p_on) is True

    doc = Document()
    doc.add(dxf_obj)
    doc.add(pdf_obj)
    proj_path = tmp_path / "combo.wsproj"
    save_project(proj_path, ProjectData(document=doc))

    loaded = load_project(proj_path)
    assert [o.source.kind for o in loaded.document.objects] == [SOURCE_DXF, SOURCE_PDF]
    fm = FontManager()
    assert regenerate_all(loaded, fm, only_missing=False) == 2

    # 修改缓存指纹触发重导入
    assert regenerate_content_object(loaded.document.objects[0], fm) is True


# ===========================================================================
# 5. 参考层 PDF 底图（尺寸/渲染/不进 G-code/序列化）
# ===========================================================================

def test_pdf_reference_layer_size_render_roundtrip_and_no_gcode(qapp, tmp_path):
    pdf_bytes = _build_pdf_bytes([
        (210.0, 297.0, b"0 0 0 RG 2 w 20 20 m 200 200 l S\n", None, 0),
        (148.0, 210.0, b"0 0 0 RG 2 w 10 10 m 100 100 l S\n", None, 0),
    ])
    pdf_p = tmp_path / "ref.pdf"
    pdf_p.write_bytes(pdf_bytes)

    ref2 = make_reference_from_file(str(pdf_p), page_index=1)
    assert ref2.kind == KIND_PDF
    assert ref2.page_index == 1
    assert ref2.width_mm == pytest.approx(148.0, abs=0.3)
    assert ref2.height_mm == pytest.approx(210.0, abs=0.3)
    assert ref2.to_data()["page_index"] == 1
    assert ReferenceItem.from_data(ref2.to_data()).page_index == 1

    # 普通图片参考不额外污染序列化键
    img_ref = ReferenceItem(name="img", width_mm=10, height_mm=10)
    assert "page_index" not in img_ref.to_data()

    doc = Document()
    doc.add_reference(ref2)
    ctrl = DocumentController(doc)
    item = ReferenceGraphicsItem(ref2, ctrl)
    item.sync()
    assert item._pix is not None and not item._pix.isNull()
    assert item._load_error is False

    # 参考 PDF 永不参与 G-code 输出
    g = generate_from_document(doc, GCodeConfig())
    assert g.stroke_count == 0


# ===========================================================================
# 6. UI（ContentDialog / ExportOptionsDialog / MainWindow 导出）闭环
# ===========================================================================

def test_ui_content_dialog_and_export_pdf_dxf(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    from writerstudio.ui.content_dialog import KIND_DXF, KIND_PDF, ContentDialog
    from writerstudio.ui.export_dialog import ExportOptionsDialog
    from writerstudio.ui.main_window import MainWindow

    dxf_p = tmp_path / "ui.dxf"
    _build_comprehensive_dxf(dxf_p)
    pdf_p = tmp_path / "ui.pdf"
    pdf_p.write_bytes(_build_pdf_bytes([
        (100.0, 60.0, b"0 0 0 RG 1 w 10 10 m 90 50 l S\n", None, 0),
        (100.0, 60.0, b"0 0 0 RG 1 w 10 50 m 90 10 l S\n", None, 0),
    ]))

    fm = FontManager()
    dlg = ContentDialog(fm, initial_kind=KIND_PDF)
    try:
        dlg.pdf_path.setText(str(pdf_p))
        dlg._on_pdf_path_changed()
        dlg.pdf_page.setValue(2)
        assert "第 2/2 页" in dlg.preview_label.text()
        pl_pdf = dlg.payload()
        assert pl_pdf.kind == KIND_PDF and pl_pdf.data["page_index"] == 1

        dlg._select_kind(KIND_DXF)
        dlg.dxf_path.setText(str(dxf_p))
        dlg._on_dxf_path_changed()
        assert dlg.dxf_layer.count() >= 2
        pl_dxf = dlg.payload()
        assert pl_dxf.kind == KIND_DXF

        # load_from_object 往返
        obj = make_dxf_object(str(dxf_p), unit_override="mm", layers=["OUTLINE"])
        dlg.load_from_object(obj)
        assert dlg.kind_combo.currentData() == KIND_DXF
        assert dlg.dxf_layer.currentData() == "OUTLINE"
    finally:
        dlg.deleteLater()

    # ExportOptionsDialog
    page = PageSpec(210.0, 297.0, 10.0)
    epdf = ExportOptionsDialog(page, 300, fmt="pdf", transparent=True)
    edxf = ExportOptionsDialog(page, 300, fmt="dxf", transparent=True)
    try:
        assert epdf.transparent_check.isVisibleTo(epdf) or not epdf.transparent_check.isHidden()
        assert "PDF" in epdf._size_label.text()
        assert edxf.transparent_check.isHidden()
        assert "DXF" in edxf._size_label.text()
    finally:
        epdf.deleteLater()
        edxf.deleteLater()

    # MainWindow 触发导出动作落盘
    st = Settings(_MemoryBackend())
    st.set(K_AI_ENABLED, False)
    win = MainWindow(st)
    win.confirm_on_close = False
    try:
        win.controller.add_object(make_pdf_object(str(pdf_p)))
        monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
        monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: None))

        out_pdf = tmp_path / "menu.pdf"
        monkeypatch.setattr(ExportOptionsDialog, "ask",
                            classmethod(lambda cls, *a, **k: (0, False)))
        monkeypatch.setattr(QFileDialog, "getSaveFileName",
                            staticmethod(lambda *a, **k: (str(out_pdf), "")))
        win.act_export_pdf.trigger()
        assert out_pdf.exists() and out_pdf.read_bytes().startswith(b"%PDF-1.4")

        out_dxf = tmp_path / "menu.dxf"
        monkeypatch.setattr(QFileDialog, "getSaveFileName",
                            staticmethod(lambda *a, **k: (str(out_dxf), "")))
        win.act_export_dxf.trigger()
        assert out_dxf.exists() and "LWPOLYLINE" in out_dxf.read_text(encoding="utf-8")
    finally:
        win.close()


# ===========================================================================
# 7. AI Tools 闭环（add_pdf / add_dxf / 参考 PDF / export_pdf / export_dxf）
# ===========================================================================

def test_ai_tools_pdf_dxf_and_reference_pdf(qapp, tmp_path):
    from writerstudio.ai.tools import AiTools
    from writerstudio.ui.main_window import MainWindow

    dxf_p = tmp_path / "ai.dxf"
    _build_comprehensive_dxf(dxf_p)
    pdf_p = tmp_path / "ai.pdf"
    pdf_p.write_bytes(_build_pdf_bytes([
        (150.0, 100.0, b"0 0 0 RG 1 w 10 10 m 80 10 l 80 50 l S\n", None, 0),
        (150.0, 100.0, b"0 0 0 RG 1 w 20 20 m 60 60 l S\n", None, 0),
    ]))

    st = Settings(_MemoryBackend())
    st.set(K_AI_ENABLED, False)
    win = MainWindow(st)
    win.confirm_on_close = False
    try:
        tools = AiTools(win)
        r_pdf = tools.call("add_pdf", {"path": str(pdf_p), "page": 2, "x": 15, "y": 15, "width_mm": 50})
        assert r_pdf["ok"] is True
        assert r_pdf["page"] == 2 and r_pdf["page_count"] == 2
        assert r_pdf["bbox"]["w"] == pytest.approx(50.0, abs=0.5)

        r_dxf = tools.call("add_dxf", {"path": str(dxf_p), "layers": ["OUTLINE"], "x": 15, "y": 80, "width_mm": 60})
        assert r_dxf["ok"] is True
        assert r_dxf["unit"] == "mm"
        assert r_dxf["bbox"]["w"] == pytest.approx(60.0, abs=0.5)

        r_ref = tools.call("add_reference_image", {"path": str(pdf_p), "page": 1})
        assert r_ref["ok"] is True and r_ref["kind"] == "pdf" and r_ref["page"] == 1
        assert tools.call("list_references", {})["references"][0]["page"] == 1

        prev = tools.call("render_preview", {"width_px": 400, "include_references": True})
        assert prev["ok"] is True and prev["references_drawn"] == 1

        out_pdf = tmp_path / "ai_out.pdf"
        out_dxf = tmp_path / "ai_out.dxf"
        ep = tools.call("export_pdf", {"path": str(out_pdf), "transparent": True})
        ed = tools.call("export_dxf", {"path": str(out_dxf)})
        assert ep["ok"] is True and ep["object_count"] == 2 and out_pdf.exists()
        assert ed["ok"] is True and ed["object_count"] == 2 and out_dxf.exists()
    finally:
        win.close()


# ===========================================================================
# 8. PDF 文字层提取（保持排版 / 旋转角 / ToUnicode）与矢量合理化优化
# ===========================================================================

def _build_pdf_with_text_and_tounicode(
    *,
    w_mm: float = 200.0,
    h_mm: float = 150.0,
    include_frame: bool = True,
) -> bytes:
    """不依赖 reportlab 构造含标准 Helvetica 文字、旋转 90° 文字与 /ToUnicode 中文映射的 PDF 1.4。"""
    mm2pt = 72.0 / 25.4
    w_pt, h_pt = w_mm * mm2pt, h_mm * mm2pt

    # /ToUnicode CMap：<0001> -> U+4E2D ('中'), <0002> -> U+6587 ('文')
    cmap_stream = (
        b"/CIDInit /ProcSet findresource begin\n"
        b"12 dict begin begincmap\n"
        b"/CMapType 2 def\n"
        b"1 begincodespacerange <0001> <0002> endcodespacerange\n"
        b"2 beginbfchar\n"
        b"<0001> <4E2D>\n"
        b"<0002> <6587>\n"
        b"endbfchar\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end\n"
    )

    lines: list[bytes] = []
    if include_frame:
        lines.append(
            f"0 0 0 RG 1 w {20 * mm2pt:.2f} {20 * mm2pt:.2f} "
            f"{160 * mm2pt:.2f} {110 * mm2pt:.2f} re S".encode("ascii")
        )
    # 第 1 行英文标题（在上方 y=110mm）
    lines.append(
        f"BT /F1 14 Tf 1 0 0 1 {30 * mm2pt:.2f} {110 * mm2pt:.2f} Tm (Header Title) Tj ET".encode("ascii")
    )
    # 第 2 行英文（在下方 y=80mm）
    lines.append(
        f"BT /F1 12 Tf 1 0 0 1 {30 * mm2pt:.2f} {80 * mm2pt:.2f} Tm (Row Two) Tj ET".encode("ascii")
    )
    # 旋转 90° 文字（右侧 x=150mm）
    lines.append(
        f"BT /F1 12 Tf 0 1 -1 0 {150 * mm2pt:.2f} {40 * mm2pt:.2f} Tm (VERT90) Tj ET".encode("ascii")
    )
    # ToUnicode 中文映射行（y=50mm）
    lines.append(
        f"BT /F2 12 Tf 1 0 0 1 {30 * mm2pt:.2f} {50 * mm2pt:.2f} Tm <00010002> Tj ET".encode("ascii")
    )
    content = b"\n".join(lines) + b"\n"

    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w_pt:.2f} {h_pt:.2f}] "
         "/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> /Contents 4 0 R >>").encode("ascii"),
        f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /FakeCJK /ToUnicode 7 0 R >>",
        f"<< /Length {len(cmap_stream)} >>\nstream\n".encode("ascii") + cmap_stream + b"endstream",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offs = [0]
    for i, body in enumerate(objs, 1):
        offs.append(len(buf))
        buf.extend(f"{i} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offs[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


def test_pdf_text_import_preserves_layout_rotation_and_tounicode(tmp_path):
    pdf_p = tmp_path / "layout_text.pdf"
    pdf_p.write_bytes(_build_pdf_with_text_and_tounicode(include_frame=True))
    fm = FontManager()

    # 1) 纯 Python builtin 提取：验证 /ToUnicode 中文与 90° 旋转角
    spans_b = extract_pdf_text_spans_builtin(pdf_p, 0)
    texts_b = [s.text for s in spans_b]
    assert "Header Title" in texts_b
    assert "Row Two" in texts_b
    assert "VERT90" in texts_b
    assert "中文" in texts_b
    vert = next(s for s in spans_b if s.text == "VERT90")
    assert vert.angle_deg == pytest.approx(90.0, abs=1.0)

    # 2) 用 builtin 引擎 + 单线字体重排导入：同时产出结构框与单线文字，保持上下与左右排版
    res_b = import_pdf(pdf_p, engine="builtin", text_mode="font", manager=fm)
    assert res_b.text_count >= 4
    glyphs_b = [s for s in res_b.strokes if s.role == ROLE_GLYPH]
    structs_b = [s for s in res_b.strokes if s.role == ROLE_STRUCTURE]
    assert len(glyphs_b) >= 4
    assert len(structs_b) == 1
    assert res_b.width == pytest.approx(160.0, abs=2.0)
    assert res_b.height == pytest.approx(110.0, abs=2.0)

    # 3) 若系统装有 pdftotext / pdftocairo，测试默认 auto + text_mode="font"/"outline"/"none"
    if shutil.which("pdftotext") and shutil.which("pdftocairo"):
        spans_pt = extract_pdf_text_spans(pdf_p, 0)
        assert len(spans_pt) >= 3
        res_font = import_pdf(pdf_p, engine="pdftocairo", text_mode="font", manager=fm)
        assert res_font.text_count >= 3
        assert any(s.role == ROLE_GLYPH for s in res_font.strokes)
        assert sum(1 for s in res_font.strokes if s.role == ROLE_STRUCTURE) == 1

        # 纯文字无外框 PDF（没有图形也能导入）
        pure_txt_p = tmp_path / "pure_text.pdf"
        pure_txt_p.write_bytes(_build_pdf_with_text_and_tounicode(include_frame=False))
        res_pure = import_pdf(pure_txt_p, text_mode="font", manager=fm)
        assert res_pure.strokes and all(s.role == ROLE_GLYPH for s in res_pure.strokes)
        assert res_pure.width > 50.0 and res_pure.height > 20.0

        # none 模式：仅图形（1 个外框），忽略文字
        res_none = import_pdf(pdf_p, engine="pdftocairo", text_mode="none", manager=fm)
        assert len(res_none.strokes) == 1
        assert all(s.role == ROLE_STRUCTURE for s in res_none.strokes)


def test_pdf_vector_optimization_triangulated_cad_and_collinear():
    # 1a) 2 个共边 10mm 大三角形不应触发网格消边（普通几何三角形公共边必须完整保留）
    large_pair = [
        Stroke([(0.0, 0.0), (10.0, 0.0), (5.0, 10.0)], True, ROLE_STRUCTURE),
        Stroke([(10.0, 0.0), (20.0, 0.0), (5.0, 10.0)], True, ROLE_STRUCTURE),
    ]
    assert len(optimize_pdf_strokes(large_pair)) == 2

    # 1b) 密集小三角剖分网格（10x1 格共 20 个 1x1mm 边长<=5mm 三角形）+ 退化三角形 + 1 个独立小三角形
    tris: list[Stroke] = []
    for ix in range(10):
        x0, x1 = float(ix), float(ix + 1)
        tris.append(Stroke([(x0, 0.0), (x1, 0.0), (x1, 1.0)], True, ROLE_STRUCTURE))
        tris.append(Stroke([(x0, 0.0), (x1, 1.0), (x0, 1.0)], True, ROLE_STRUCTURE))
    tris.append(Stroke([(1.0, 1.0), (5.0, 1.0), (3.0, 1.0)], True, ROLE_STRUCTURE))  # 退化共线零面积
    tris.append(Stroke([(20.0, 0.0), (22.0, 0.0), (21.0, 2.0)], True, ROLE_STRUCTURE))  # 独立三角形

    # 2) 重叠共线直线 + 跨桶边界超近直线（y=0.0099 vs y=0.0101 差 0.0002mm）+ L 形端点拼接
    lines = [
        Stroke([(0.0, 10.0099), (5.0, 10.0099)], False, ROLE_STRUCTURE),
        Stroke([(2.0, 10.0101), (10.0, 10.0101)], False, ROLE_STRUCTURE),
        Stroke([(0.0, 10.0), (10.0, 10.0)], False, ROLE_STRUCTURE),
        Stroke([(10.0, 10.0), (10.0, 15.0)], False, ROLE_STRUCTURE),
    ]
    # 3) 已重排文字笔画不得被优化改动
    glyph = Stroke([(30.0, 0.0), (30.0, 2.0), (32.0, 2.0)], False, ROLE_GLYPH)

    opt = optimize_pdf_strokes(tris + lines + [glyph])
    # 期望结果：1 条拼接开放 L 线 + 1 个网格外轮廓矩形 + 1 个独立三角形 + 1 条保留 glyph = 4 条
    assert len(opt) == 4
    glyphs_out = [s for s in opt if s.role == ROLE_GLYPH]
    assert len(glyphs_out) == 1 and glyphs_out[0].points == glyph.points

    b_before = BBox.from_points(p for s in tris + lines for p in s.points)
    b_after = BBox.from_points(p for s in opt if s.role == ROLE_STRUCTURE for p in s.points)
    assert b_after.as_tuple() == pytest.approx(b_before.as_tuple(), abs=0.05)


def test_pdf_builtin_objstm_white_m_rect_and_single_pass_perf(qapp, tmp_path, monkeypatch):
    """验证 PDF 1.5 ObjStm 解析、m-l-l-l-h 白底过滤、无文字零回退以及 AI 工具单次导入。"""
    from writerstudio.ai.tools import AiTools
    from writerstudio.content import dxf_import as dxf_mod
    from writerstudio.content import pdf_import as pdf_mod
    from writerstudio.content import pdf_text as text_mod
    from writerstudio.ui.main_window import MainWindow

    # 1) 构造合法 PDF 1.5 /Type /ObjStm 字节（把 Catalog/Pages/Page 全部压缩放进 ObjStm）
    mm2pt = 72.0 / 25.4
    # 使用 m l l l h f 形式画 200x100mm 白底（模拟 matplotlib），内部仅 1 个 50x25mm 矩形框
    page_stream = (
        f"1 g 0 0 m {200 * mm2pt:.2f} 0 l {200 * mm2pt:.2f} {100 * mm2pt:.2f} l "
        f"0 {100 * mm2pt:.2f} l h f\n"
        f"0 0 0 RG 1 w {10 * mm2pt:.2f} {10 * mm2pt:.2f} m "
        f"{60 * mm2pt:.2f} {10 * mm2pt:.2f} l {60 * mm2pt:.2f} {35 * mm2pt:.2f} l "
        f"{10 * mm2pt:.2f} {35 * mm2pt:.2f} l h S\n"
    ).encode("ascii")

    # 打包对象 1, 2, 3 到 ObjStm（编号 5）
    o1 = b"<< /Type /Catalog /Pages 2 0 R >>"
    o2 = b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"
    o3 = (
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {200 * mm2pt:.2f} {100 * mm2pt:.2f}] "
        "/Resources << >> /Contents 4 0 R >>"
    ).encode("ascii")
    off1 = 0
    off2 = off1 + len(o1) + 1
    off3 = off2 + len(o2) + 1
    hdr = f"1 {off1} 2 {off2} 3 {off3} ".encode("ascii")
    objstm_plain = hdr + o1 + b" " + o2 + b" " + o3
    objstm_comp = zlib.compress(objstm_plain)

    buf = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    off4 = len(buf)
    buf.extend(f"4 0 obj\n<< /Length {len(page_stream)} >>\nstream\n".encode("ascii"))
    buf.extend(page_stream)
    buf.extend(b"\nendstream\nendobj\n")
    off5 = len(buf)
    buf.extend(
        f"5 0 obj\n<< /Type /ObjStm /N 3 /First {len(hdr)} /Filter /FlateDecode "
        f"/Length {len(objstm_comp)} >>\nstream\n".encode("ascii")
    )
    buf.extend(objstm_comp)
    buf.extend(b"\nendstream\nendobj\n")
    off6 = len(buf)
    # 标准 PDF 1.5 /Type /XRef 流（/W [1 4 1]）供 poppler 与 builtin 共同识别
    xref_raw = b"".join([
        b"\x00\x00\x00\x00\x00\xff",
        b"\x02\x00\x00\x00\x05\x00",
        b"\x02\x00\x00\x00\x05\x01",
        b"\x02\x00\x00\x00\x05\x02",
        b"\x01" + off4.to_bytes(4, "big") + b"\x00",
        b"\x01" + off5.to_bytes(4, "big") + b"\x00",
        b"\x01" + off6.to_bytes(4, "big") + b"\x00",
    ])
    buf.extend(
        f"6 0 obj\n<< /Type /XRef /Size 7 /W [1 4 1] /Root 1 0 R /Length {len(xref_raw)} >>\nstream\n".encode("ascii")
    )
    buf.extend(xref_raw)
    buf.extend(f"\nendstream\nendobj\nstartxref\n{off6}\n%%EOF\n".encode("ascii"))

    p15 = tmp_path / "objstm_white_m.pdf"
    p15.write_bytes(bytes(buf))

    pure = pdf_mod._PurePdf.from_file(p15)
    assert len(pure.pages()) == 1

    r_b = import_pdf(p15, engine="builtin")
    assert len(r_b.strokes) == 1
    assert r_b.width == pytest.approx(50.0, abs=0.4)
    assert r_b.height == pytest.approx(25.0, abs=0.4)

    # 2) 当 pdftotext 成功确认 PDF 无文字层时，不再第二次调用 extract_pdf_text_spans_builtin
    calls = [0]
    orig_bi = text_mod.extract_pdf_text_spans_builtin

    def _counted_bi(*a, **kw):
        calls[0] += 1
        return orig_bi(*a, **kw)

    monkeypatch.setattr(text_mod, "extract_pdf_text_spans_builtin", _counted_bi)
    with monkeypatch.context() as mp:
        mp.setattr(text_mod.shutil, "which", lambda _name: "/usr/bin/pdftotext")
        mp.setattr(text_mod, "_extract_pdftotext_spans", lambda _p, _idx: [])
        assert text_mod.extract_pdf_text_spans(p15, 0) == []
        assert calls[0] == 0

    if shutil.which("pdftotext") and text_mod._extract_pdftotext_spans(p15, 0) is not None:
        calls[0] = 0
        spans = text_mod.extract_pdf_text_spans(p15, 0)
        assert spans == []
        assert calls[0] == 0

    # 3) AiTools add_pdf / add_dxf 只解析一次，不重复全量解析
    dxf_p = tmp_path / "single.dxf"
    _build_comprehensive_dxf(dxf_p)
    st = Settings(_MemoryBackend())
    st.set(K_AI_ENABLED, False)
    win = MainWindow(st)
    win.confirm_on_close = False
    try:
        tools = AiTools(win)
        pdf_cnt = [0]
        dxf_cnt = [0]
        orig_imp_pdf = pdf_mod.import_pdf
        orig_imp_dxf = dxf_mod.import_dxf

        def _wrap_pdf(*a, **kw):
            pdf_cnt[0] += 1
            return orig_imp_pdf(*a, **kw)

        def _wrap_dxf(*a, **kw):
            dxf_cnt[0] += 1
            return orig_imp_dxf(*a, **kw)

        monkeypatch.setattr(pdf_mod, "import_pdf", _wrap_pdf)
        monkeypatch.setattr(dxf_mod, "import_dxf", _wrap_dxf)
        from writerstudio.content import builder as b_mod
        monkeypatch.setattr(b_mod, "import_pdf", _wrap_pdf)
        monkeypatch.setattr(b_mod, "import_dxf", _wrap_dxf)

        rp = tools.call("add_pdf", {"path": str(p15)})
        rd = tools.call("add_dxf", {"path": str(dxf_p)})
        assert rp["ok"] is True and rd["ok"] is True
        assert pdf_cnt[0] == 1
        assert dxf_cnt[0] == 1
    finally:
        win.close()


def test_user_cad_drawing_pdf_real_vector_conversion(tmp_path):
    """使用真实 AutoCAD 工程图 PDF 验证双引擎矢量转换合理性与 G-code 生成闭环。"""
    sample_pdf = Path(
        "/home/zhengxg/.gemini/antigravity/brain/c62cd9dd-a4a6-4363-ad68-6a187e912957"
        "/.user_uploaded/media_1797084365122_3f3a2449.pdf"
    )
    if not sample_pdf.exists():
        pytest.skip("真实工程图 PDF 附件不在本环境")

    fm = FontManager()
    # 内置引擎（强制 optimize=True）
    r_builtin = import_pdf(sample_pdf, engine="builtin", text_mode="auto", manager=fm, optimize=True)
    assert r_builtin.width == pytest.approx(198.4, abs=1.5)
    assert r_builtin.height == pytest.approx(275.4, abs=1.5)
    # 原生流有 91,159 条笔画（大多为三角剖分填充）；优化后压缩到 < 10,000 条（> 90% 缩减）
    assert r_builtin.raw_stroke_count > 80_000
    assert len(r_builtin.strokes) < 10_000

    # 确保所有输出笔画合法、无零面积退化闭环、且能端到端生成 G-code
    for s in r_builtin.strokes:
        assert len(s.points) >= 2

    if shutil.which("pdftocairo"):
        r_cairo = import_pdf(sample_pdf, engine="pdftocairo", text_mode="auto", manager=fm, optimize=True)
        assert r_cairo.width == pytest.approx(197.5, abs=1.5)
        assert r_cairo.height == pytest.approx(275.4, abs=1.5)
        assert r_cairo.raw_stroke_count > 80_000
        assert len(r_cairo.strokes) < 10_000

    doc = Document(page=PageSpec(210.0, 297.0, 5.0))
    obj = make_pdf_object(str(sample_pdf), manager=fm)
    doc.add(obj)
    gcode = generate_from_document(doc, GCodeConfig())
    # path_optimizer 允许进一步合并邻接端点笔画，保证成功输出且有效笔画占比 > 90%
    assert 6_000 <= gcode.stroke_count <= len(obj.local_strokes)
    assert gcode.draw_length > 10_000.0


def test_content_dialog_vector_preview_svg_pdf_dxf(qapp, tmp_path, monkeypatch):
    """验证导入对话框对 SVG / PDF / DXF 的实时矢量预览、缓存命中与清空复位。"""
    from PySide6.QtCore import Qt
    from writerstudio.content import svg_available
    from writerstudio.content import dxf_import as dxf_mod
    from writerstudio.content import pdf_import as pdf_mod
    from writerstudio.perturb.params import PerturbParams
    from writerstudio.ui.content_dialog import (
        KIND_DXF,
        KIND_MARKDOWN,
        KIND_PDF,
        KIND_SVG,
        ContentDialog,
    )

    def _has_ink_pixels(widget) -> bool:
        qapp.processEvents()
        bg = widget.surface_bg_color()
        img = widget.grab().toImage()
        w, h = img.width(), img.height()
        # 跳过外围 3px 圆角边框，对比画布底色扫描内部是否存在矢量墨水像素
        for y in range(3, max(3, h - 3), 2):
            for x in range(3, max(3, w - 3), 2):
                c = img.pixelColor(x, y)
                diff = abs(c.red() - bg.red()) + abs(c.green() - bg.green()) + abs(c.blue() - bg.blue())
                if diff > 40:
                    return True
        return False

    dxf_p = tmp_path / "preview.dxf"
    _build_comprehensive_dxf(dxf_p)
    pdf_p = tmp_path / "preview.pdf"
    pdf_p.write_bytes(_build_pdf_bytes([
        (100.0, 60.0, b"0 0 0 RG 1 w 10 10 m 90 50 l S\n", None, 0),
        (100.0, 60.0, b"0 0 0 RG 1 w 10 10 m 90 10 l 90 50 l 10 50 l h S\n", None, 0),
    ]))
    svg_p = tmp_path / "preview.svg"
    svg_p.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="40mm" '
        'viewBox="0 0 80 40"><rect x="4" y="4" width="72" height="32" '
        'fill="none" stroke="#000"/></svg>',
        encoding="utf-8",
    )

    fm = FontManager()
    dlg = ContentDialog(fm, initial_kind=KIND_MARKDOWN)
    try:
        dlg.show()
        qapp.processEvents()
        # 1) 采用左右结构且 Markdown 下隐藏预览与底栏缩放控件；冗余独立抖动控件已收口
        assert dlg._body_splitter.orientation() == Qt.Horizontal
        assert dlg.vector_preview_panel.isHidden()
        assert dlg.vector_preview_reset_btn.isHidden()
        assert not hasattr(dlg, "svg_wobble")
        assert not hasattr(dlg, "pdf_wobble")
        assert not hasattr(dlg, "dxf_wobble")

        # 2) 切到 SVG：未选文件时自动折叠隐藏（不留空白），加载后展开到右侧
        if svg_available():
            dlg._select_kind(KIND_SVG)
            qapp.processEvents()
            assert dlg.vector_preview_panel.isHidden()
            assert dlg.vector_preview.stroke_count() == 0
            dlg.svg_path.setText(str(svg_p))
            dlg._update_preview()
            qapp.processEvents()
            assert not dlg.vector_preview_panel.isHidden()
            assert not dlg.vector_preview_reset_btn.isHidden()
            assert dlg.vector_preview_panel.x() >= dlg.stack.x()
            assert dlg.vector_preview.stroke_count() >= 1
            assert "mm" in dlg.vector_preview_info.text()
            assert _has_ink_pixels(dlg.vector_preview)

        # 3) PDF：空路径折叠隐藏，加载后下方展开 + 选页 + 抖动/扰动命中缓存
        dlg._select_kind(KIND_PDF)
        qapp.processEvents()
        assert dlg.vector_preview_panel.isHidden()
        assert dlg.vector_preview.stroke_count() == 0

        pdf_calls = [0]
        orig_imp_pdf = pdf_mod.import_pdf

        def _counted_pdf(*a, **kw):
            pdf_calls[0] += 1
            return orig_imp_pdf(*a, **kw)

        monkeypatch.setattr(pdf_mod, "import_pdf", _counted_pdf)

        dlg.pdf_path.setText(str(pdf_p))
        dlg._on_pdf_path_changed()
        qapp.processEvents()
        c_p1 = dlg.vector_preview.stroke_count()
        assert c_p1 >= 1 and pdf_calls[0] == 1
        assert not dlg.vector_preview_panel.isHidden()
        assert _has_ink_pixels(dlg.vector_preview)

        # 切到第 2 页：矩形轮廓与第 1 页斜线不同，且缩放/视角复位
        dlg.pdf_page.setValue(2)
        assert dlg.vector_preview.stroke_count() >= 1 and pdf_calls[0] == 2
        pts_before = [tuple(p) for s in dlg.vector_preview._strokes for p in s.points]

        # 调手写扰动面板「线条手绘」与预设：命中 import_pdf 缓存不重解析，预览几何实时更新
        dlg.vector_preview._user_zoom = 2.0
        dlg.pdf_perturb.set_params(PerturbParams(
            enabled=True, line_wobble=0.8, line_wobble_wavelength=15.0,
        ))
        dlg.pdf_perturb.paramsChanged.emit()
        assert pdf_calls[0] == 2
        assert dlg.vector_preview.zoom() == pytest.approx(2.0)
        pts_wobbled = [tuple(p) for s in dlg.vector_preview._strokes for p in s.points]
        assert pts_wobbled != pts_before

        dlg.pdf_perturb.set_params(PerturbParams.vector_hand_drawn(40.0))
        dlg.pdf_perturb.paramsChanged.emit()
        assert pdf_calls[0] == 2
        pts_perturbed = [tuple(p) for s in dlg.vector_preview._strokes for p in s.points]
        assert pts_perturbed != pts_wobbled

        # 适应窗口按钮复位缩放
        dlg.vector_preview_reset_btn.click()
        assert dlg.vector_preview.zoom() == pytest.approx(1.0)

        # 4) DXF：空路径折叠、图层筛选、抖动缓存、清空路径自动收起不留空白
        dxf_calls = [0]
        orig_imp_dxf = dxf_mod.import_dxf

        def _counted_dxf(*a, **kw):
            dxf_calls[0] += 1
            return orig_imp_dxf(*a, **kw)

        monkeypatch.setattr(dxf_mod, "import_dxf", _counted_dxf)

        dlg._select_kind(KIND_DXF)
        qapp.processEvents()
        assert dlg.vector_preview_panel.isHidden()

        dlg.dxf_path.setText(str(dxf_p))
        dlg._on_dxf_path_changed()
        qapp.processEvents()
        all_cnt = dlg.vector_preview.stroke_count()
        assert all_cnt > 1 and dxf_calls[0] == 1
        assert not dlg.vector_preview_panel.isHidden()
        assert _has_ink_pixels(dlg.vector_preview)

        idx = dlg.dxf_layer.findData("OUTLINE")
        assert idx >= 0
        dlg.dxf_layer.setCurrentIndex(idx)
        assert 0 < dlg.vector_preview.stroke_count() < all_cnt
        assert dxf_calls[0] == 2

        dxf_before = [tuple(p) for s in dlg.vector_preview._strokes for p in s.points]
        dlg.dxf_perturb.set_params(PerturbParams(
            enabled=True, line_wobble=0.6, line_wobble_wavelength=15.0,
        ))
        dlg.dxf_perturb.paramsChanged.emit()
        assert dxf_calls[0] == 2
        assert [tuple(p) for s in dlg.vector_preview._strokes for p in s.points] != dxf_before

        dlg.dxf_path.setText("")
        dlg._on_dxf_path_changed()
        assert dlg.vector_preview.stroke_count() == 0
        assert dlg.vector_preview_info.text() == ""
        assert dlg.vector_preview_panel.isHidden()
        assert dlg.vector_preview_reset_btn.isHidden()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_content_dialog_preview_cache_perf_wobble_and_layout(qapp, tmp_path, monkeypatch):
    """回归：编辑回填单次解析、宽度内存缩放、确定复用缓存、wobble 种子一致、目录防御与英文防裁切。"""
    import os
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QScrollArea
    from writerstudio import i18n
    from writerstudio.content import dxf_import as dxf_mod
    from writerstudio.content import pdf_import as pdf_mod
    from writerstudio.content import svg_import as svg_mod
    from writerstudio.content import svg_available
    from writerstudio.ui.content_dialog import (
        KIND_DXF,
        KIND_PDF,
        KIND_SVG,
        ContentDialog,
    )
    from writerstudio.ui.main_window import MainWindow
    from writerstudio.ui.theme import apply_theme, available

    dxf_p = tmp_path / "perf.dxf"
    _build_comprehensive_dxf(dxf_p)
    pdf_p = tmp_path / "perf.pdf"
    pdf_p.write_bytes(_build_pdf_bytes([
        (100.0, 60.0, b"0 0 0 RG 1 w 10 10 m 90 50 l S\n", None, 0),
        (100.0, 60.0, b"0 0 0 RG 1 w 10 10 m 90 10 l 90 50 l 10 50 l h S\n", None, 0),
    ]))
    svg_p = tmp_path / "perf.svg"
    svg_p.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="40mm" '
        'viewBox="0 0 80 40"><rect x="4" y="4" width="72" height="32" '
        'fill="none" stroke="#000"/></svg>',
        encoding="utf-8",
    )

    fm = FontManager()
    pdf_obj = make_pdf_object(
        str(pdf_p), page_index=1, target_width_mm=120.0,
        wobble_amplitude=0.8, wobble_wavelength=15.0,
        text_mode="outline", text_scale=1.25, manager=fm, font_names=["futural"],
    )

    pdf_calls = [0]
    dxf_calls = [0]
    svg_calls = [0]
    orig_pdf, orig_dxf, orig_svg = pdf_mod.import_pdf, dxf_mod.import_dxf, svg_mod.import_svg

    monkeypatch.setattr(pdf_mod, "import_pdf", lambda *a, **kw: (pdf_calls.__setitem__(0, pdf_calls[0] + 1) or orig_pdf(*a, **kw)))
    monkeypatch.setattr(dxf_mod, "import_dxf", lambda *a, **kw: (dxf_calls.__setitem__(0, dxf_calls[0] + 1) or orig_dxf(*a, **kw)))
    monkeypatch.setattr(svg_mod, "import_svg", lambda *a, **kw: (svg_calls.__setitem__(0, svg_calls[0] + 1) or orig_svg(*a, **kw)))
    import writerstudio.content as content_pkg
    from writerstudio.content import builder as b_mod
    monkeypatch.setattr(content_pkg, "import_svg", svg_mod.import_svg)
    monkeypatch.setattr(b_mod, "import_pdf", pdf_mod.import_pdf)
    monkeypatch.setattr(b_mod, "import_dxf", dxf_mod.import_dxf)
    monkeypatch.setattr(b_mod, "import_svg", svg_mod.import_svg)

    st = Settings(_MemoryBackend())
    st.set(K_AI_ENABLED, False)
    win = MainWindow(st)
    win.confirm_on_close = False
    dlg = ContentDialog(fm, initial_kind=KIND_PDF)
    try:
        # 1) load_from_object 只解析 1 次（禁止中间态 5 次重解析），并把旧独立抖动平滑迁移到扰动面板
        dlg.load_from_object(pdf_obj)
        assert pdf_calls[0] == 1
        mig_p = dlg.pdf_perturb.params()
        assert mig_p.enabled is True
        assert mig_p.line_wobble == pytest.approx(0.8)
        assert mig_p.line_wobble_wavelength == pytest.approx(15.0)
        assert dlg.payload().data["wobble_amplitude"] == 0.0
        # 迁移后的 line_wobble=0.8 会使边界法向略微外扩约 0.5~0.8 mm
        assert dlg.vector_preview.content_size_mm()[0] == pytest.approx(120.0, abs=1.5)

        # 2) 修改 pdf_width 时 0 次重解析，内存线性缩放实时生效
        for w in (1.0, 12.0, 180.0):
            dlg.pdf_width.setValue(w)
        assert pdf_calls[0] == 1
        assert dlg.vector_preview.content_size_mm()[0] == pytest.approx(180.0, abs=1.5)

        # 3) "outline" 下调 font_names / text_scale 不重解析；切换 "font" 才重解析
        dlg.pdf_text_scale.setValue(1.5)
        assert pdf_calls[0] == 1
        dlg.pdf_text_mode.setCurrentIndex(dlg.pdf_text_mode.findData("font"))
        assert pdf_calls[0] == 2
        dlg.pdf_text_mode.setCurrentIndex(dlg.pdf_text_mode.findData("outline"))
        assert pdf_calls[0] == 3

        # 4) 点击确认路径复用对话框缓存（0 次重解析）且 wobble 与预览波形完全一致
        pl = dlg.payload()
        cached = dlg.cached_import(pl)
        assert cached is not None
        built = win._build_content_object(pl, imported=cached)
        assert pdf_calls[0] == 3

        def _rel(pts):
            x0, y0 = pts[0]
            return [(round(x - x0, 4), round(y - y0, 4)) for x, y in pts[:6]]

        assert _rel(dlg.vector_preview._strokes[0].points) == _rel(built.local_strokes[0].points)

        # 5) DXF 与 SVG 宽度缩放与确定缓存复用
        dlg._select_kind(KIND_DXF)
        dlg.dxf_path.setText(str(dxf_p))
        dlg._on_dxf_path_changed()
        assert dxf_calls[0] == 1
        dlg.dxf_width.setValue(150.0)
        assert dxf_calls[0] == 1
        assert dlg.vector_preview.content_size_mm()[0] == pytest.approx(150.0, abs=0.5)
        d_pl = dlg.payload()
        assert dlg.cached_import(d_pl) is not None
        win._build_content_object(d_pl, imported=dlg.cached_import(d_pl))
        assert dxf_calls[0] == 1

        if svg_available():
            dlg._select_kind(KIND_SVG)
            dlg.svg_path.setText(str(svg_p))
            dlg._update_preview()
            assert svg_calls[0] == 1
            dlg.svg_width.setValue(90.0)
            assert svg_calls[0] == 1
            assert dlg.vector_preview.content_size_mm()[0] == pytest.approx(90.0, abs=0.5)
            s_pl = dlg.payload()
            win._build_content_object(s_pl, imported=dlg.cached_import(s_pl))
            assert svg_calls[0] == 1

        # 6) 目录路径输入防御：不抛 Errno 21，不调用解析器
        prev_pdf, prev_dxf, prev_svg = pdf_calls[0], dxf_calls[0], svg_calls[0]
        dlg._select_kind(KIND_PDF)
        dlg.pdf_path.setText(str(tmp_path))
        dlg._on_pdf_path_changed()
        assert "预览失败" not in dlg.preview_label.text()
        assert dlg.vector_preview.stroke_count() == 0 and pdf_calls[0] == prev_pdf

        dlg._select_kind(KIND_DXF)
        dlg.dxf_path.setText(str(tmp_path))
        dlg._on_dxf_path_changed()
        assert "预览失败" not in dlg.preview_label.text()
        assert dlg.vector_preview.stroke_count() == 0 and dxf_calls[0] == prev_dxf

        if svg_available():
            dlg._select_kind(KIND_SVG)
            dlg.svg_path.setText(str(tmp_path))
            dlg._update_preview()
            assert "预览失败" not in dlg.preview_label.text()
            assert dlg.vector_preview.stroke_count() == 0 and svg_calls[0] == prev_svg
    finally:
        dlg.close()
        dlg.deleteLater()
        win.close()

    # 7) 英文深色主题 + 默认 780 宽下：无横条静默裁切，且深色主题画布无缝融入不刺眼
    if available():
        apply_theme(qapp, "dark")
    monkeypatch.setenv("WRITERSTUDIO_LANG", "en")
    i18n.update()
    try:
        for k in (KIND_SVG, KIND_PDF, KIND_DXF):
            ed = ContentDialog(fm, initial_kind=k)
            try:
                ed.show()
                qapp.processEvents()
                sa = ed.stack.currentWidget().findChild(QScrollArea)
                assert sa is not None
                assert sa.horizontalScrollBarPolicy() == Qt.ScrollBarAsNeeded
                if available():
                    assert ed.vector_preview.surface_bg_color().lightness() < 128
                if sa.widget().minimumSizeHint().width() > sa.viewport().width():
                    assert sa.horizontalScrollBar().maximum() > 0
                else:
                    assert sa.widget().minimumSizeHint().width() <= sa.viewport().width() + 8
            finally:
                ed.close()
                ed.deleteLater()
    finally:
        os.environ["WRITERSTUDIO_LANG"] = "zh"
        i18n.update()
        qapp.setStyleSheet("")

    # 8) 中文深色主题 + 超长文件名 PDF 展开右侧预览后左栏各控件绝不被裁切，「原始尺寸」简洁展示
    if available():
        apply_theme(qapp, "dark")
    long_pdf = tmp_path / "3786270835OV5640摄像头AF_仁恒_BTB_2026年11月21日.pdf"
    long_pdf.write_bytes(pdf_p.read_bytes())
    zd = ContentDialog(fm, initial_kind=KIND_PDF)
    try:
        zd.resize(1080, 700)
        zd.show()
        qapp.processEvents()
        zd.pdf_path.setText(str(long_pdf))
        zd._on_pdf_path_changed()
        qapp.processEvents()
        assert zd.pdf_width.text() == "原始尺寸"
        assert zd.svg_width.text() == "原始尺寸"
        assert zd.dxf_width.text() == "原始尺寸"
        assert zd.tikz_width.text() == "原始尺寸"
        zd.pdf_width.stepUp()
        assert zd.pdf_width.text() == "5.0 mm"
        zd.pdf_width.stepDown()
        assert zd.pdf_width.text() == "原始尺寸"
        assert not zd.vector_preview_panel.isHidden()
        sa = zd.stack.currentWidget().findChild(QScrollArea)
        assert sa is not None
        vp_w = sa.viewport().width()
        assert vp_w >= sa.widget().minimumSizeHint().width()
        assert zd.pdf_browse_btn.geometry().right() <= vp_w
        assert zd.pdf_width.geometry().right() <= vp_w
        assert zd.pdf_text_scale.geometry().right() <= vp_w
        # 即使窗口收窄到 752px 且强制将分割条拖向最左，左栏仍受最小宽保护不被遮挡
        zd.resize(752, 700)
        zd._body_splitter.setSizes([80, 640])
        qapp.processEvents()
        vp_narrow = sa.viewport().width()
        assert vp_narrow >= sa.widget().minimumSizeHint().width()
        assert zd.pdf_browse_btn.geometry().right() <= vp_narrow
        assert zd.pdf_width.geometry().right() <= vp_narrow
        assert zd.pdf_fonts.geometry().right() <= vp_narrow
        assert not sa.horizontalScrollBar().isVisible()
    finally:
        zd.close()
        zd.deleteLater()
        qapp.setStyleSheet("")


def test_native_rust_svg_pdf_dxf_parity_and_speed(tmp_path):
    """验证 SVG / PDF / optimize_pdf_strokes / DXF 的 Rust 原生快路径与纯 Python 路径结果一致且确定。"""
    import writerstudio._native as native_mod
    from writerstudio.content.svg_import import import_svg

    assert native_mod.is_available()

    svg_p = tmp_path / "parity.svg"
    svg_p.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<svg xmlns="http://www.w3.org/2000/svg" width="200mm" height="160mm" viewBox="0 0 200 160">'
        "<defs>"
        '<g id="u1"><rect x="10" y="10" width="30" height="20"/></g>'
        "</defs>"
        '<use href="#u1" transform="translate(20, 10)"/>'
        '<path d="M 10 80 C 30 20, 70 20, 90 80 A 30 20 0 0 1 150 80 Z"/>'
        '<circle cx="50" cy="120" r="15"/>'
        '<polygon points="100,100 140,110 120,140"/>'
        "</svg>",
        encoding="utf-8",
    )

    pdf_p = tmp_path / "parity_gfx.pdf"
    pdf_p.write_bytes(
        _build_pdf_bytes(
            [
                (
                    120.0,
                    90.0,
                    b"10 10 m 100 10 l 100 80 l 10 80 l h S\n"
                    b"10 50 m 50 90 90 10 110 50 c S\n"
                    b"q 1 0 0 1 15 15 cm /Fm0 Do Q\n",
                    {"/Fm0": b"0 0 20 20 re S\n"},
                    0,
                )
            ],
            compress=True,
        )
    )

    txt_pdf_p = tmp_path / "parity_text.pdf"
    txt_pdf_p.write_bytes(_build_pdf_with_text_and_tounicode())

    dxf_p = tmp_path / "parity.dxf"
    _build_comprehensive_dxf(dxf_p)

    # 构造包含密集三角网格 (>=16)、共线重叠 2 点线、开放拼接折线及 ROLE_GLYPH 笔画的测试输入
    opt_inputs: list[Stroke] = []
    for r in range(4):
        for c in range(4):
            x0, y0 = float(c), float(r)
            x1, y1 = x0 + 1.0, y0 + 1.0
            opt_inputs.append(Stroke([(x0, y0), (x1, y0), (x1, y1)], True, ROLE_STRUCTURE))
            opt_inputs.append(Stroke([(x0, y0), (x1, y1), (x0, y1)], True, ROLE_STRUCTURE))
    opt_inputs.extend(
        [
            Stroke([(10.0, 0.0), (20.0, 0.0)], False, ROLE_STRUCTURE),
            Stroke([(15.0, 0.0), (28.0, 0.0)], False, ROLE_STRUCTURE),
            Stroke([(30.0, 5.0), (30.0, 15.0)], False, ROLE_STRUCTURE),
            Stroke([(30.0, 15.0), (42.0, 15.0)], False, ROLE_STRUCTURE),
            Stroke([(50.0, 50.0), (52.0, 54.0), (54.0, 50.0)], False, ROLE_GLYPH),
        ]
    )

    fm = FontManager()
    try:
        native_mod.set_enabled(True)
        svg_rs = import_svg(svg_p, tolerance=0.1)
        pdf_rs = import_pdf(pdf_p, engine="builtin", optimize=True)
        txt_rs = import_pdf(txt_pdf_p, engine="builtin", text_mode="font", manager=fm, optimize=True)
        opt_rs_1 = optimize_pdf_strokes(opt_inputs)
        opt_rs_2 = optimize_pdf_strokes(opt_inputs)
        dxf_info_rs = inspect_dxf(dxf_p)
        dxf_rs = import_dxf(dxf_p)
        dxf_in_rs = import_dxf(dxf_p, unit_override="in")
        sel_layers = dxf_info_rs["layers"][:2]
        dxf_lay_rs = import_dxf(dxf_p, layers=sel_layers)

        native_mod.set_enabled(False)
        svg_py = import_svg(svg_p, tolerance=0.1)
        pdf_py = import_pdf(pdf_p, engine="builtin", optimize=True)
        txt_py = import_pdf(txt_pdf_p, engine="builtin", text_mode="font", manager=fm, optimize=True)
        opt_py = optimize_pdf_strokes(opt_inputs)
        dxf_info_py = inspect_dxf(dxf_p)
        dxf_py = import_dxf(dxf_p)
        dxf_in_py = import_dxf(dxf_p, unit_override="in")
        dxf_lay_py = import_dxf(dxf_p, layers=sel_layers)
    finally:
        native_mod.set_enabled(True)

    # 1. SVG 一致性
    assert len(svg_rs.strokes) == len(svg_py.strokes)
    assert svg_rs.width == pytest.approx(svg_py.width, rel=1e-2, abs=0.05)
    assert svg_rs.height == pytest.approx(svg_py.height, rel=1e-2, abs=0.05)

    # 2. PDF（含 FlateDecode/XObject/曲线与 text_mode="font"）一致性
    assert len(pdf_rs.strokes) == len(pdf_py.strokes)
    assert pdf_rs.width == pytest.approx(pdf_py.width, rel=1e-2, abs=0.05)
    assert pdf_rs.height == pytest.approx(pdf_py.height, rel=1e-2, abs=0.05)
    assert len(txt_rs.strokes) == len(txt_py.strokes)
    assert txt_rs.text_count == txt_py.text_count
    assert txt_rs.width == pytest.approx(txt_py.width, rel=1e-2, abs=0.05)
    assert txt_rs.height == pytest.approx(txt_py.height, rel=1e-2, abs=0.05)

    # 3. optimize_pdf_strokes 一致性、ROLE_GLYPH 保护与确定性
    assert len(opt_rs_1) == len(opt_py)
    glyph_rs = [s for s in opt_rs_1 if s.role == ROLE_GLYPH]
    glyph_py = [s for s in opt_py if s.role == ROLE_GLYPH]
    assert len(glyph_rs) == 1 and len(glyph_py) == 1
    assert glyph_rs[0].points == glyph_py[0].points
    assert len(opt_rs_1) == len(opt_rs_2)
    for s1, s2 in zip(opt_rs_1, opt_rs_2):
        assert s1.closed == s2.closed
        assert s1.role == s2.role
        assert s1.points == s2.points

    # 4. DXF 探测与导入一致性
    assert dxf_info_rs["layers"] == dxf_info_py["layers"]
    assert dxf_info_rs["unit_name"] == dxf_info_py["unit_name"]
    assert dxf_info_rs["unit_scale"] == pytest.approx(dxf_info_py["unit_scale"])
    assert dxf_info_rs["entity_count"] == dxf_info_py["entity_count"]
    for rs, py in ((dxf_rs, dxf_py), (dxf_in_rs, dxf_in_py), (dxf_lay_rs, dxf_lay_py)):
        assert len(rs.strokes) == len(py.strokes)
        assert rs.width == pytest.approx(py.width, rel=1e-2, abs=0.05)
        assert rs.height == pytest.approx(py.height, rel=1e-2, abs=0.05)
        assert rs.warnings == py.warnings


def test_blast_radius_fixes_svg_use_pdf_filter_inline_img_dxf_cr_group(tmp_path):
    """回归覆盖：SVG <use>/symbol/后置 defs、PDF 内联图像与不支持滤镜自动切换、CR-only DXF、Stroke.group 保留。"""
    import base64
    import writerstudio._native as native_mod
    from writerstudio.content.svg_import import import_svg

    assert native_mod.is_available()

    try:
        # 1. SVG <use>：正文元素引用、后置 <defs>、<symbol viewBox> 展开与缩放
        svg_body = tmp_path / "use_body.svg"
        svg_body.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">'
            '<rect id="r1" x="0" y="0" width="20" height="20"/>'
            '<use href="#r1" x="40" y="0"/>'
            "</svg>",
            encoding="utf-8",
        )
        svg_late = tmp_path / "use_late.svg"
        svg_late.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">'
            '<use href="#late" x="10" y="10"/>'
            '<defs><rect id="late" x="0" y="0" width="20" height="20"/></defs>'
            "</svg>",
            encoding="utf-8",
        )
        svg_sym_unscaled = tmp_path / "use_symbol_unscaled.svg"
        svg_sym_unscaled.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">'
            '<defs><symbol id="sym" viewBox="0 0 10 10"><rect x="0" y="0" width="10" height="10"/></symbol></defs>'
            '<use href="#sym" x="10" y="10"/>'
            "</svg>",
            encoding="utf-8",
        )
        svg_sym_scaled = tmp_path / "use_symbol_scaled.svg"
        svg_sym_scaled.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">'
            '<defs><symbol id="sym" viewBox="0 0 10 10"><rect x="0" y="0" width="10" height="10"/></symbol></defs>'
            '<use href="#sym" x="10" y="10" width="50" height="50"/>'
            "</svg>",
            encoding="utf-8",
        )

        for sp, exp_n in ((svg_body, 2), (svg_late, 1), (svg_sym_unscaled, 1)):
            native_mod.set_enabled(True)
            rs = import_svg(sp)
            native_mod.set_enabled(False)
            py = import_svg(sp)
            assert len(rs.strokes) == exp_n == len(py.strokes)
            assert rs.width == pytest.approx(py.width, rel=1e-2, abs=0.05)
            assert rs.height == pytest.approx(py.height, rel=1e-2, abs=0.05)

        native_mod.set_enabled(True)
        sym_scaled_rs = import_svg(svg_sym_scaled)
        assert len(sym_scaled_rs.strokes) == 1
        assert sym_scaled_rs.width == pytest.approx(50.0, abs=0.1)
        assert sym_scaled_rs.height == pytest.approx(50.0, abs=0.1)

        # 2. PDF 内联图像 BI ... ID ... EI 跳过（双路径均只产生 1 条线且不误报文本警告）
        inline_stream = (
            b"10 10 m 20 10 l S\n"
            b"q 10 0 0 10 30 30 cm\n"
            b"BI /W 4 /H 4 /BPC 8 /CS /G ID\n"
            b"0 0 m 99 99 l S BT (fake) Tj ET\n"
            b"EI Q\n"
        )
        inline_pdf = tmp_path / "inline_img.pdf"
        inline_pdf.write_bytes(_build_pdf_bytes([(100.0, 100.0, inline_stream, None, 0)]))
        native_mod.set_enabled(True)
        img_rs = import_pdf(inline_pdf, engine="builtin", optimize=False)
        native_mod.set_enabled(False)
        img_py = import_pdf(inline_pdf, engine="builtin", optimize=False)
        assert len(img_rs.strokes) == 1 == len(img_py.strokes)
        assert not img_rs.warnings and not img_py.warnings

        # 3. PDF 明文 + ASCII85Decode 混合流，有 pdftocairo 时 auto 自动切 pdftocairo 防止漏图
        if shutil.which("pdftocairo"):
            raw_a85 = base64.a85encode(
                b"20 20 m 80 20 l S\n20 40 m 80 40 l S\n", adobe=True
            ).removeprefix(b"<~")
            objs = [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents [4 0 R 5 0 R] >>",
                b"<< /Length 22 >>\nstream\n10 10 m 190 10 l S\nendstream",
                f"<< /Filter /ASCII85Decode /Length {len(raw_a85)} >>\nstream\n".encode()
                + raw_a85
                + b"\nendstream",
            ]
            buf = bytearray(b"%PDF-1.4\n")
            offs: list[int] = []
            for idx, body in enumerate(objs, 1):
                offs.append(len(buf))
                buf.extend(f"{idx} 0 obj\n".encode() + body + b"\nendobj\n")
            xref_pos = len(buf)
            buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
            for off in offs:
                buf.extend(f"{off:010d} 00000 n \n".encode())
            buf.extend(
                f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
            )
            a85_pdf = tmp_path / "ascii85_mixed.pdf"
            a85_pdf.write_bytes(bytes(buf))
            native_mod.set_enabled(True)
            a85_res = import_pdf(a85_pdf, engine="auto", optimize=False)
            assert a85_res.engine == "pdftocairo"
            assert len(a85_res.strokes) == 3

        # 4. CR-only (\r) DXF 兼容
        cr_dxf = tmp_path / "cr_only.dxf"
        cr_dxf.write_bytes(
            b"0\rSECTION\r2\rENTITIES\r0\rLINE\r8\r0\r10\r0\r20\r0\r11\r50\r21\r0\r0\rENDSEC\r0\rEOF\r"
        )
        native_mod.set_enabled(True)
        dxf_cr_rs = import_dxf(cr_dxf)
        native_mod.set_enabled(False)
        dxf_cr_py = import_dxf(cr_dxf)
        assert len(dxf_cr_rs.strokes) == 1 == len(dxf_cr_py.strokes)
        assert dxf_cr_rs.width == pytest.approx(dxf_cr_py.width)

        # 5. optimize_pdf_strokes 保留 ROLE_GLYPH 的 group 属性
        mixed = [
            Stroke([(0.0, 0.0), (5.0, 0.0), (5.0, 5.0)], False, ROLE_GLYPH, group=42),
            Stroke([(10.0, 0.0), (20.0, 0.0)], False, ROLE_STRUCTURE, group=7),
        ]
        native_mod.set_enabled(True)
        opt_rs = optimize_pdf_strokes(mixed)
        native_mod.set_enabled(False)
        opt_py = optimize_pdf_strokes(mixed)
        assert [s.group for s in opt_rs if s.role == ROLE_GLYPH] == [42]
        assert [s.group for s in opt_py if s.role == ROLE_GLYPH] == [42]
    finally:
        native_mod.set_enabled(True)





