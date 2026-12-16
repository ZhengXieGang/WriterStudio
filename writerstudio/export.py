"""页面导出：PNG 位图与 SVG / PDF / CAD DXF 矢量图。

四种格式都按**页面物理尺寸**输出——SVG / DXF 的 1 用户单位 = 1 mm、PDF 按
72 pt/in (1:1 物理尺寸)、PNG 按 DPI 换算像素——打印或导入矢量 / CAD 软件时
与纸面 1:1 对应。只导出可见对象；页边距、参考层等编辑辅助不进入输出
（那是定位用的，不属于作品内容）。
"""

from __future__ import annotations

from typing import Sequence

from . import _native as native_mod
from .core.document import Document, PageData

#: 笔迹线宽（mm）：与 G-code 实际书写、AI 预览的观感一致
STROKE_WIDTH_MM = 0.35
#: PNG 导出的默认分辨率（300 DPI 为印刷级）
DEFAULT_DPI = 300.0

_MM_PER_INCH = 25.4


def _iter_strokes(doc: Document):
    """按 z 序产出所有可见对象的页面坐标笔画。"""
    for obj in doc.objects:
        if not obj.visible:
            continue
        for s in obj.world_strokes():
            if s.points:
                yield s


def single_page_document(doc: Document, page_index: int) -> Document:
    """构造仅包含指定页的轻量 Document 视图，供逐页导出调用而不改动原文档。"""
    if 0 <= int(page_index) < len(doc.pages):
        pg = doc.pages[int(page_index)]
    else:
        pg = doc.active_page
    return Document(
        pages=[PageData(page=pg.page, objects=pg.objects, references=pg.references, name=pg.name, id=pg.id)],
        current_page_index=0,
        duplex_rotate_mode=doc.duplex_rotate_mode,
        metadata=doc.metadata,
    )


def render_page_image(doc: Document, dpi: float = DEFAULT_DPI,
                      transparent: bool = False,
                      stroke_width_mm: float = STROKE_WIDTH_MM):
    """把页面渲染为黑线的 ``QImage``（默认白底，可选透明底）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen

    page = doc.page
    scale = dpi / _MM_PER_INCH                     # px / mm
    lw = max(0.05, float(stroke_width_mm))
    w = max(1, round(page.width * scale))
    h = max(1, round(page.height * scale))
    # 透明底必须用带 alpha 的格式：RGB32 没有 alpha 通道，画成透明也存不出
    # 半透明像素，落盘 PNG 会退回不透明黑底。
    if transparent:
        img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        img.fill(Qt.transparent)
    else:
        img = QImage(w, h, QImage.Format_RGB32)
        img.fill(QColor("#ffffff"))

    if native_mod.is_available():
        strokes = list(_iter_strokes(doc))
        if strokes:
            mesh = native_mod.NativeStrokeMesh.from_strokes(strokes)
            if not mesh.is_empty:
                renderer = native_mod.NativeRenderer()
                renderer.render_into_qimage(
                    mesh,
                    img,
                    (scale, 0.0, 0.0, -scale, 0.0, page.height * scale),
                    max(1.0, lw * scale),
                    (17, 17, 17, 255),
                    clear_mode=1 if transparent else 2,
                    bg_rgb=(255, 255, 255),
                    draw_single_points=True,
                )
        return img

    painter = QPainter(img)
    painter.setRenderHint(QPainter.Antialiasing)
    pen = QPen(QColor("#111111"), max(1.0, lw * scale))
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)

    path = QPainterPath()
    for s in _iter_strokes(doc):
        pts = s.points
        path.moveTo(pts[0][0] * scale, (page.height - pts[0][1]) * scale)
        for x, y in pts[1:]:
            path.lineTo(x * scale, (page.height - y) * scale)
        if len(pts) == 1:                          # 单点笔画按圆点画出
            path.lineTo(pts[0][0] * scale, (page.height - pts[0][1]) * scale)
        if s.closed:
            path.closeSubpath()
    painter.drawPath(path)
    painter.end()
    return img


def save_page_png(doc: Document, path: str, dpi: float = DEFAULT_DPI,
                  transparent: bool = False,
                  stroke_width_mm: float = STROKE_WIDTH_MM) -> tuple[int, int]:
    """导出 PNG，返回 (宽, 高) 像素。"""
    img = render_page_image(doc, dpi, transparent=transparent,
                            stroke_width_mm=stroke_width_mm)
    if not img.save(str(path), "PNG"):
        raise OSError(f"PNG 写入失败：{path}")
    return img.width(), img.height()


def page_to_svg(doc: Document, stroke_width_mm: float = STROKE_WIDTH_MM,
                transparent: bool = False) -> str:
    """页面 → SVG 文本（1 单位 = 1 mm，y 轴翻转为 SVG 的向下坐标）。

    ``transparent=True`` 时省略白底矩形——SVG 默认就是透明底，缺省不画
    即可；默认仍输出白底，与旧文件保持视觉一致。
    """
    page = doc.page
    w, h = page.width, page.height

    paths: list[str] = []
    for obj in doc.objects:
        if not obj.visible:
            continue
        parts: list[str] = []
        for s in obj.world_strokes():
            pts = s.points
            if not pts:
                continue
            parts.append(f"M{_f(pts[0][0])} {_f(h - pts[0][1])}")
            for x, y in pts[1:]:
                parts.append(f"L{_f(x)} {_f(h - y)}")
            if len(pts) == 1:
                parts.append(f"L{_f(pts[0][0])} {_f(h - pts[0][1])}")
            if s.closed:
                parts.append("Z")
        if parts:
            paths.append("".join(parts))

    body = "\n".join(f'    <path d="{d}"/>' for d in paths)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{_f(w)}mm"'
        f' height="{_f(h)}mm" viewBox="0 0 {_f(w)} {_f(h)}">',
    ]
    if not transparent:
        lines.append(
            f'  <rect x="0" y="0" width="{_f(w)}" height="{_f(h)}"'
            ' fill="#ffffff"/>')
    lines += [
        f'  <g fill="none" stroke="#111111"'
        f' stroke-width="{_f(stroke_width_mm)}"'
        ' stroke-linecap="round" stroke-linejoin="round">',
    ]
    if body:
        lines.append(body)
    lines += ["  </g>", "</svg>", ""]
    return "\n".join(lines)


def save_page_svg(doc: Document, path: str,
                  stroke_width_mm: float = STROKE_WIDTH_MM,
                  transparent: bool = False) -> int:
    """导出 SVG，返回写出的 ``<path>`` 元素数（= 有内容的可见对象数）。"""
    text = page_to_svg(doc, stroke_width_mm, transparent=transparent)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as exc:
        raise OSError(f"SVG 写入失败：{exc}") from exc
    return text.count("<path ")


# ---------------------------------------------------------------------------
# PDF 导出（纯 Python PDF 1.4 矢量输出，1:1 物理尺寸）
# ---------------------------------------------------------------------------
_MM_TO_PT = 72.0 / _MM_PER_INCH


def _pdf_num(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _page_pdf_stream(pg: PageData, stroke_width_mm: float = STROKE_WIDTH_MM,
                     transparent: bool = False) -> tuple[float, float, bytes]:
    page = pg.page
    w_pt = max(1.0, page.width * _MM_TO_PT)
    h_pt = max(1.0, page.height * _MM_TO_PT)
    lw_pt = max(0.1, float(stroke_width_mm) * _MM_TO_PT)

    lines: list[str] = []
    if not transparent:
        lines.append(f"1 1 1 rg 0 0 {_pdf_num(w_pt)} {_pdf_num(h_pt)} re f")
    lines.append(f"0.0667 0.0667 0.0667 RG {_pdf_num(lw_pt)} w 1 J 1 j")

    for obj in pg.objects:
        if not obj.visible:
            continue
        for s in obj.world_strokes():
            pts = s.points
            if not pts:
                continue
            lines.append(
                f"{_pdf_num(pts[0][0] * _MM_TO_PT)} {_pdf_num(pts[0][1] * _MM_TO_PT)} m"
            )
            for x, y in pts[1:]:
                lines.append(f"{_pdf_num(x * _MM_TO_PT)} {_pdf_num(y * _MM_TO_PT)} l")
            if len(pts) == 1:
                lines.append(
                    f"{_pdf_num(pts[0][0] * _MM_TO_PT)} {_pdf_num(pts[0][1] * _MM_TO_PT)} l"
                )
            lines.append("h S" if s.closed else "S")
    return w_pt, h_pt, ("\n".join(lines) + "\n").encode("ascii")


def pages_to_pdf(doc: Document, page_indices: Sequence[int],
                 stroke_width_mm: float = STROKE_WIDTH_MM,
                 transparent: bool = False) -> bytes:
    """将指定页面序号导出为单文件单页或多页 PDF 1.4 矢量字节流（1:1 物理 mm）。"""
    indices = [int(i) for i in page_indices if 0 <= int(i) < len(doc.pages)]
    if not indices:
        indices = [doc.current_page_index]

    page_objs: list[bytes] = []
    content_objs: list[bytes] = []
    kids: list[str] = []
    for k, idx in enumerate(indices):
        pg = doc.pages[idx]
        w_pt, h_pt, stream = _page_pdf_stream(
            pg, stroke_width_mm=stroke_width_mm, transparent=transparent)
        page_num = 3 + 2 * k
        content_num = 4 + 2 * k
        kids.append(f"{page_num} 0 R")
        page_objs.append(
            (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_pdf_num(w_pt)} {_pdf_num(h_pt)}] "
             f"/Resources << >> /Contents {content_num} 0 R >>").encode("ascii")
        )
        content_objs.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream"
        )

    objs: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(indices)} >>".encode("ascii"),
    ]
    for p_obj, c_obj in zip(page_objs, content_objs):
        objs.append(p_obj)
        objs.append(c_obj)

    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objs, 1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
         f"startxref\n{xref_pos}\n%%EOF\n").encode("ascii")
    )
    return bytes(buf)


def page_to_pdf(doc: Document, stroke_width_mm: float = STROKE_WIDTH_MM,
                transparent: bool = False) -> bytes:
    """页面 → 纯 Python PDF 1.4 矢量字节流（1:1 物理 mm，默认白底可选透明）。"""
    return pages_to_pdf(doc, [doc.current_page_index],
                        stroke_width_mm=stroke_width_mm,
                        transparent=transparent)


def save_pages_pdf(doc: Document, path: str, page_indices: Sequence[int],
                   stroke_width_mm: float = STROKE_WIDTH_MM,
                   transparent: bool = False) -> tuple[int, int]:
    """将指定页面合集导出为单个 PDF 文件，返回 ``(导出页数, 可见对象数)``。"""
    indices = [int(i) for i in page_indices if 0 <= int(i) < len(doc.pages)]
    if not indices:
        indices = [doc.current_page_index]
    data = pages_to_pdf(doc, indices, stroke_width_mm=stroke_width_mm,
                        transparent=transparent)
    try:
        with open(path, "wb") as f:
            f.write(data)
    except OSError as exc:
        raise OSError(f"PDF 写入失败：{exc}") from exc
    obj_count = sum(
        1
        for i in indices
        for obj in doc.pages[i].objects
        if obj.visible and any(s.points for s in obj.world_strokes())
    )
    return len(indices), obj_count


def save_page_pdf(doc: Document, path: str,
                  stroke_width_mm: float = STROKE_WIDTH_MM,
                  transparent: bool = False) -> int:
    """导出 PDF，返回有内容的可见对象数。"""
    data = page_to_pdf(doc, stroke_width_mm, transparent=transparent)
    try:
        with open(path, "wb") as f:
            f.write(data)
    except OSError as exc:
        raise OSError(f"PDF 写入失败：{exc}") from exc
    return sum(
        1 for obj in doc.objects
        if obj.visible and any(s.points for s in obj.world_strokes())
    )


# ---------------------------------------------------------------------------
# CAD DXF 导出（AC1015 / R2000 ASCII DXF，$INSUNITS=4 mm，按对象分图层）
# ---------------------------------------------------------------------------
_DXF_BAD_LAYER_CHARS = set('<>/\\":;?*|=,\r\n\t')


def _sanitize_dxf_layer_name(name: str, used: set[str], idx: int) -> str:
    cleaned = "".join("_" if ch in _DXF_BAD_LAYER_CHARS else ch for ch in (name or "").strip())
    cleaned = cleaned[:64] or f"Layer_{idx}"
    cand = cleaned
    suffix = 2
    while cand.casefold() in used:
        tag = f"_{suffix}"
        cand = f"{cleaned[:64 - len(tag)]}{tag}"
        suffix += 1
    used.add(cand.casefold())
    return cand


def _dxf_num(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def page_to_dxf(doc: Document) -> str:
    """页面 → AutoCAD R2000 (AC1015) ASCII DXF 文本（单位 mm，按对象分图层）。"""
    page = doc.page
    used_layers: set[str] = {"0"}
    obj_layers: list[tuple[str, list]] = []

    for idx, obj in enumerate(doc.objects, 1):
        if not obj.visible:
            continue
        strokes = [s for s in obj.world_strokes() if s.points]
        if not strokes:
            continue
        lname = _sanitize_dxf_layer_name(obj.name, used_layers, idx)
        obj_layers.append((lname, strokes))

    out: list[str] = [
        # HEADER
        "0", "SECTION", "2", "HEADER",
        "9", "$ACADVER", "1", "AC1015",
        "9", "$INSUNITS", "70", "4",
        "9", "$MEASUREMENT", "70", "1",
        "9", "$EXTMIN", "10", "0", "20", "0", "30", "0",
        "9", "$EXTMAX", "10", _dxf_num(page.width), "20", _dxf_num(page.height), "30", "0",
        "0", "ENDSEC",
        # TABLES (LAYER)
        "0", "SECTION", "2", "TABLES",
        "0", "TABLE", "2", "LAYER", "70", str(1 + len(obj_layers)),
        "0", "LAYER", "2", "0", "70", "0", "62", "7", "6", "CONTINUOUS",
    ]
    for lname, _ in obj_layers:
        out.extend([
            "0", "LAYER", "2", lname, "70", "0", "62", "7", "6", "CONTINUOUS",
        ])
    out.extend(["0", "ENDTAB", "0", "ENDSEC"])

    # ENTITIES
    out.extend(["0", "SECTION", "2", "ENTITIES"])
    for lname, strokes in obj_layers:
        for s in strokes:
            pts = s.points
            if len(pts) == 1:
                out.extend([
                    "0", "POINT", "8", lname,
                    "10", _dxf_num(pts[0][0]), "20", _dxf_num(pts[0][1]), "30", "0",
                ])
                continue
            out.extend([
                "0", "LWPOLYLINE", "8", lname,
                "90", str(len(pts)),
                "70", "1" if s.closed else "0",
            ])
            for x, y in pts:
                out.extend(["10", _dxf_num(x), "20", _dxf_num(y)])
    out.extend(["0", "ENDSEC", "0", "EOF", ""])
    return "\n".join(out)


def save_page_dxf(doc: Document, path: str) -> int:
    """导出 CAD DXF，返回有内容的可见对象数。"""
    text = page_to_dxf(doc)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as exc:
        raise OSError(f"DXF 写入失败：{exc}") from exc
    return sum(
        1 for obj in doc.objects
        if obj.visible and any(s.points for s in obj.world_strokes())
    )


def _f(v: float) -> str:
    """mm 数值格式化：3 位小数、去掉多余的 0，保持文件紧凑。"""
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s
