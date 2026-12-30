"""PDF 文档文字提取与保持排版重排。

功能：
    1. 从 PDF 指定页提取文字片段、位置外框（pt，Y 向下）、估算字号及旋转角
       （0° / ±90° / 180°）：
       * 首选 ``pdftotext -bbox-layout``（poppler），配合纯 Python ``BT..Tm..ET``
         旋转角校准；
       * 系统无 ``pdftotext`` 或强制 ``builtin`` 时，使用纯 Python ``_PurePdf``
         文本流 + ``/ToUnicode`` CMap 解析器零依赖提取。
    2. 将提取到的文字用本软件字体链（单线/手写字体）按原排版位置、大小与角度
       重新排版成可书写笔画（保留 ``role="glyph"``），实现所见即所得的书写输出。
"""

from __future__ import annotations

import math
import re
import shutil
import statistics
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

from ..core.geometry import AffineTransform, BBox
from ..core.strokes import Stroke
from ..fonts.builder import TextSpec, resolve_fonts
from ..fonts.layout import layout_text
from ..fonts.manager import FontManager
from .svg_import import normalize_point

#: pt（pdftotext / PDF 用户单位）→ SVG 96dpi 像素换算系数
_PT_TO_PX = 96.0 / 72.0
_MAX_TEXT_XOBJ_DEPTH = 16

# 标准 PDF WinAnsi / Unicode 基本 ASCII 兜底无需额外表，latin-1/cp1252 已覆盖大多数西文


@dataclass
class PdfTextSpan:
    """PDF 页面中的一个文字片段（词或文本行片段）及其排版信息（pt，Y 向下）。"""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    font_size_pt: float = 0.0
    angle_deg: float = 0.0

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0


# ---------------------------------------------------------------------------
# /ToUnicode CMap 与纯 Python BT..ET 文本解析
# ---------------------------------------------------------------------------

def _parse_tounicode_cmap(cmap_bytes: bytes) -> tuple[dict[int, str], int]:
    """解析 PDF `/ToUnicode` CMap 流，返回 ``(编码整数 -> Unicode 字符串, 默认字节宽度)``。"""
    text = cmap_bytes.decode("latin-1", errors="replace")
    mapping: dict[int, str] = {}
    code_bytes = 1

    # 探测 codespacerange 判断单/双字节编码宽度
    m_cs = re.search(
        r"begincodespacerange\s*(.*?)\s*endcodespacerange", text, re.S
    )
    if m_cs:
        hex_toks = re.findall(r"<([0-9A-Fa-f]+)>", m_cs.group(1))
        if hex_toks:
            code_bytes = max(1, min(4, len(hex_toks[0]) // 2))

    def _hex_to_str(h: str) -> str:
        raw = bytes.fromhex(h if len(h) % 2 == 0 else "0" + h)
        if not raw:
            return ""
        if len(raw) >= 2 and len(raw) % 2 == 0:
            try:
                return raw.decode("utf-16-be")
            except UnicodeDecodeError:
                pass
        return raw.decode("latin-1", errors="replace")

    # beginbfchar ... endbfchar: <src> <dst>
    for block in re.finditer(r"beginbfchar\s*(.*?)\s*endbfchar", text, re.S):
        for m in re.finditer(
            r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block.group(1)
        ):
            src = int(m.group(1), 16)
            code_bytes = max(code_bytes, len(m.group(1)) // 2)
            mapping[src] = _hex_to_str(m.group(2))

    # beginbfrange ... endbfrange: <lo> <hi> <start> | [<d1> <d2> ...]
    for block in re.finditer(r"beginbfrange\s*(.*?)\s*endbfrange", text, re.S):
        btext = block.group(1)
        for m in re.finditer(
            r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]+)>|\[(.*?)\])",
            btext,
            re.S,
        ):
            lo = int(m.group(1), 16)
            hi = int(m.group(2), 16)
            code_bytes = max(code_bytes, len(m.group(1)) // 2)
            if hi < lo or (hi - lo) > 4096:
                continue
            if m.group(3) is not None:
                base_val = int(m.group(3), 16)
                out_len = max(2, len(m.group(3)))
                for idx in range(hi - lo + 1):
                    h = f"{base_val + idx:0{out_len}x}"
                    mapping[lo + idx] = _hex_to_str(h)
            elif m.group(4) is not None:
                arr_items = re.findall(r"<([0-9A-Fa-f]+)>", m.group(4))
                for idx, h in enumerate(arr_items):
                    if lo + idx > hi:
                        break
                    mapping[lo + idx] = _hex_to_str(h)

    return mapping, code_bytes


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x3400 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0x3000 <= cp <= 0x303F
        or 0xFF00 <= cp <= 0xFFEF
    )


def _estimate_text_advance_em(text: str) -> float:
    """估算字符串相对 1em 字号的水平宽度系数。"""
    total = 0.0
    for ch in text:
        if ch.isspace():
            total += 0.28
        elif _is_cjk(ch):
            total += 1.0
        elif ch in "ilIj.,:;!'|":
            total += 0.30
        elif ch in "mwMW@%":
            total += 0.80
        elif ch.isupper():
            total += 0.65
        else:
            total += 0.52
    return max(0.3, total)


def _collect_page_fonts(pdf, resources: Optional[dict[str, Any]]
                        ) -> dict[str, tuple[dict[int, str], int, str]]:
    """读取页面资源字典下的 `/Font` CMap 映射与编码类型。"""
    fonts: dict[str, tuple[dict[int, str], int, str]] = {}
    if not isinstance(resources, dict):
        return fonts
    fdict = pdf.resolve(resources.get("/Font"))
    if not isinstance(fdict, dict):
        return fonts
    from .pdf_import import _PdfStream

    for fname, fref in fdict.items():
        fobj = pdf.resolve(fref)
        if not isinstance(fobj, dict):
            continue
        enc_obj = pdf.resolve(fobj.get("/Encoding"))
        enc_name = str(enc_obj) if not isinstance(enc_obj, dict) else str(enc_obj.get("/BaseEncoding", ""))
        tounicode = pdf.resolve(fobj.get("/ToUnicode"))
        cmap: dict[int, str] = {}
        cbytes = 1
        if isinstance(tounicode, _PdfStream):
            try:
                cmap, cbytes = _parse_tounicode_cmap(pdf.decode_stream(tounicode))
            except Exception:
                cmap, cbytes = {}, 1
        elif str(fobj.get("/Subtype", "")) == "/Type0":
            cbytes = 2
        fonts[str(fname)] = (cmap, cbytes, enc_name)
    return fonts


def _decode_pdf_text_operand(
    token: Any, font_info: Optional[tuple[dict[int, str], int, str]], *, is_hex: bool = False
) -> str:
    """按字体 `/ToUnicode` CMap 或编码解码 PDF 字符串操作数。"""
    if is_hex and isinstance(token, str):
        cleaned = re.sub(r"\s+", "", token)
        if len(cleaned) % 2:
            cleaned += "0"
        try:
            raw = bytes.fromhex(cleaned)
        except ValueError:
            raw = token.encode("latin-1", errors="replace")
    elif isinstance(token, bytes):
        raw = token
    elif isinstance(token, str):
        raw = token.encode("latin-1", errors="replace")
    else:
        return ""

    if not raw:
        return ""

    if font_info is not None:
        cmap, cbytes, _enc = font_info
        if cmap:
            step = max(1, cbytes)
            out: list[str] = []
            i = 0
            while i < len(raw):
                chunk = raw[i:i + step]
                code = int.from_bytes(chunk, "big")
                if code in cmap:
                    out.append(cmap[code])
                elif step == 2 and i < len(raw) and raw[i] in cmap:
                    out.append(cmap[raw[i]])
                    i += 1
                    continue
                else:
                    out.append(chunk.decode("latin-1", errors="replace"))
                i += step
            return "".join(out)
        if cbytes == 2 and len(raw) >= 2 and len(raw) % 2 == 0:
            try:
                return raw.decode("utf-16-be")
            except UnicodeDecodeError:
                pass

    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    try:
        return raw.decode("cp1252")
    except Exception:
        return raw.decode("latin-1", errors="replace")


def _tokenize_text_stream(stream: bytes) -> list[tuple[str, Any]]:
    """内容流词法分析（区分 hex 字符串 `<...>` 与字面字符串 `(...)`）。"""
    from .pdf_import import _PdfName, _pdf_parse_object, _pdf_skip_ws

    tokens: list[tuple[str, Any]] = []
    n = len(stream)
    pos = 0
    while pos < n:
        pos = _pdf_skip_ws(stream, pos)
        if pos >= n:
            break
        ch = stream[pos]
        if ch == 0x3C and pos + 1 < n and stream[pos + 1] != 0x3C:  # '<hex>'
            end = stream.find(b">", pos + 1)
            if end < 0:
                tokens.append(("hex", stream[pos + 1:].decode("latin-1", errors="replace")))
                pos = n
            else:
                tokens.append(("hex", stream[pos + 1:end].decode("latin-1", errors="replace")))
                pos = end + 1
            continue
        if ch in (0x5B, 0x28, 0x2F, 0x3C):  # '[' '(' '/' '<<'
            if ch == 0x5B:
                # 自己解析数组以保留内部 hex vs lit 标记
                arr: list[tuple[str, Any]] = []
                pos += 1
                while pos < n:
                    pos = _pdf_skip_ws(stream, pos)
                    if pos >= n:
                        break
                    c2 = stream[pos]
                    if c2 == 0x5D:
                        pos += 1
                        break
                    if c2 == 0x3C and pos + 1 < n and stream[pos + 1] != 0x3C:
                        end = stream.find(b">", pos + 1)
                        if end < 0:
                            arr.append(("hex", stream[pos + 1:].decode("latin-1", errors="replace")))
                            pos = n
                        else:
                            arr.append(("hex", stream[pos + 1:end].decode("latin-1", errors="replace")))
                            pos = end + 1
                    elif c2 == 0x28:
                        obj, pos = _pdf_parse_object(stream, pos)
                        arr.append(("lit", obj))
                    else:
                        obj, pos = _pdf_parse_object(stream, pos)
                        arr.append(("val", obj))
                tokens.append(("arr", arr))
                continue
            obj, pos = _pdf_parse_object(stream, pos)
            if ch == 0x28:
                tokens.append(("lit", obj))
            elif isinstance(obj, _PdfName):
                tokens.append(("name", str(obj)))
            else:
                tokens.append(("val", obj))
            continue

        i = pos
        while i < n and stream[i] not in b" \t\r\n\x00\x0c/<>[]()%{}":
            i += 1
        word = stream[pos:i].decode("latin-1")
        pos = i
        if re.fullmatch(r"[+-]?\d+", word):
            tokens.append(("num", int(word)))
        elif re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)", word):
            tokens.append(("num", float(word)))
        else:
            tokens.append(("op", word))
    return tokens


def _extract_builtin_spans(pdf, page: dict[str, Any]) -> list[PdfTextSpan]:
    """纯 Python 解析页面内 `BT ... ET` 文字流与位置、旋转角、字号（pt，Y 向下）。"""
    from .pdf_import import _PdfStream, _mat_mul

    x0_b, y0_b, x1_b, y1_b = pdf.page_box_pt(page)
    page_w_pt = max(1.0, x1_b - x0_b)
    page_h_pt = max(1.0, y1_b - y0_b)
    rot = int(pdf.resolve(page.get("/Rotate")) or 0) % 360
    res = pdf.resolve(page.get("/Resources"))
    content = pdf.page_content_bytes(page)
    if not content:
        return []

    spans: list[PdfTextSpan] = []

    def _to_page_down(px: float, py: float) -> tuple[float, float]:
        # 将 MediaBox/CropBox 内 pt 坐标按旋转映射到最终页面左上原点 Y 向下坐标
        lx, ly = px - x0_b, py - y0_b
        if rot == 90:
            rx, ry = page_h_pt - ly, lx
            return (rx, page_w_pt - ry)
        if rot == 180:
            return (page_w_pt - lx, ly)
        if rot == 270:
            rx, ry = ly, page_w_pt - lx
            return (rx, page_w_pt - ry)
        return (lx, page_h_pt - ly)

    def _walk_stream(stream_bytes: bytes, cur_res: Optional[dict[str, Any]],
                     init_ctm: tuple[float, float, float, float, float, float],
                     depth: int) -> None:
        fonts = _collect_page_fonts(pdf, cur_res)
        toks = _tokenize_text_stream(stream_bytes)
        stack: list[tuple[tuple[float, float, float, float, float, float], str, float, float]] = []
        ctm = init_ctm
        cur_font = ""
        font_sz = 10.0
        leading = 0.0
        tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        tlm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        in_text = False
        operands: list[tuple[str, Any]] = []

        def _emit_str(txt: str) -> None:
            nonlocal tm
            s_clean = txt.strip()
            if not s_clean:
                return
            m = _mat_mul(ctm, tm)
            ux, uy = m[4], m[5]
            sx = math.hypot(m[0], m[1]) or 1.0
            sy = math.hypot(m[2], m[3]) or sx
            eff_sz = max(1.0, abs(font_sz) * sy)
            ang = (math.degrees(math.atan2(m[1], m[0])) + float(rot)) % 360.0
            if ang > 180.0:
                ang -= 360.0

            adv_pt = _estimate_text_advance_em(s_clean) * max(1.0, abs(font_sz)) * sx
            # 计算文本四角点（本地从基线 (0, -0.2*sz) 到 (adv, +0.9*sz)）再映射到 page_down
            h_desc = -0.18 * eff_sz
            h_asc = 0.88 * eff_sz
            rad = math.radians(math.degrees(math.atan2(m[1], m[0])))
            ca, sa = math.cos(rad), math.sin(rad)
            corners = []
            for lx, ly in ((0.0, h_desc), (adv_pt, h_desc), (adv_pt, h_asc), (0.0, h_asc)):
                wx = ux + lx * ca - ly * sa
                wy = uy + lx * sa + ly * ca
                corners.append(_to_page_down(wx, wy))
            xs = [c[0] for c in corners]
            ys = [c[1] for c in corners]
            spans.append(PdfTextSpan(
                text=s_clean,
                x0=min(xs), y0=min(ys), x1=max(xs), y1=max(ys),
                font_size_pt=eff_sz,
                angle_deg=ang,
            ))
            # 近似前移 tm 原点，便于同一行连续 Tj 拼接定位
            dx_local = _estimate_text_advance_em(txt) * abs(font_sz)
            tm = (tm[0], tm[1], tm[2], tm[3], tm[4] + dx_local * tm[0], tm[5] + dx_local * tm[1])

        for kind, val in toks:
            if kind != "op":
                operands.append((kind, val))
                continue
            op = val
            if op == "q":
                stack.append((ctm, cur_font, font_sz, leading))
            elif op == "Q":
                if stack:
                    ctm, cur_font, font_sz, leading = stack.pop()
            elif op == "cm" and len(operands) >= 6:
                m = tuple(float(x[1]) for x in operands[-6:])
                ctm = _mat_mul(ctm, m)  # type: ignore[arg-type]
            elif op == "BT":
                in_text = True
                tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
                tlm = tm
            elif op == "ET":
                in_text = False
            elif op == "Tf" and len(operands) >= 2:
                cur_font = str(operands[-2][1])
                font_sz = float(operands[-1][1])
            elif op == "TL" and len(operands) >= 1:
                leading = float(operands[-1][1])
            elif in_text and op == "Tm" and len(operands) >= 6:
                tm = tuple(float(x[1]) for x in operands[-6:])  # type: ignore[assignment]
                tlm = tm
            elif in_text and op in ("Td", "TD") and len(operands) >= 2:
                tx, ty = float(operands[-2][1]), float(operands[-1][1])
                if op == "TD":
                    leading = -ty
                tlm = _mat_mul(tlm, (1.0, 0.0, 0.0, 1.0, tx, ty))
                tm = tlm
            elif in_text and op == "T*":
                tlm = _mat_mul(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -leading))
                tm = tlm
            elif in_text and op in ("Tj", "'", '"') and operands:
                if op in ("'", '"'):
                    tlm = _mat_mul(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -leading))
                    tm = tlm
                okind, oval = operands[-1]
                finfo = fonts.get(cur_font)
                txt = _decode_pdf_text_operand(oval, finfo, is_hex=(okind == "hex"))
                _emit_str(txt)
            elif in_text and op == "TJ" and operands and operands[-1][0] == "arr":
                finfo = fonts.get(cur_font)
                parts: list[str] = []
                for ak, av in operands[-1][1]:
                    if ak in ("lit", "hex"):
                        parts.append(_decode_pdf_text_operand(av, finfo, is_hex=(ak == "hex")))
                    elif ak == "val" and isinstance(av, (int, float)) and av < -180:
                        parts.append(" ")
                _emit_str("".join(parts))
            elif op == "Do" and operands and depth < _MAX_TEXT_XOBJ_DEPTH:
                xname = str(operands[-1][1])
                if isinstance(cur_res, dict):
                    xobjs = pdf.resolve(cur_res.get("/XObject"))
                    if isinstance(xobjs, dict):
                        xobj = pdf.resolve(xobjs.get(xname))
                        if isinstance(xobj, _PdfStream) and str(xobj.header.get("/Subtype", "")) == "/Form":
                            fmat_raw = pdf.resolve(xobj.header.get("/Matrix"))
                            if isinstance(fmat_raw, list) and len(fmat_raw) >= 6:
                                fmat = tuple(float(pdf.resolve(v)) for v in fmat_raw[:6])
                                sub_ctm = _mat_mul(ctm, fmat)  # type: ignore[arg-type]
                            else:
                                sub_ctm = ctm
                            sub_res = pdf.resolve(xobj.header.get("/Resources")) or cur_res
                            _walk_stream(
                                pdf.decode_stream(xobj),
                                sub_res if isinstance(sub_res, dict) else cur_res,
                                sub_ctm,
                                depth + 1,
                            )
            operands.clear()

    _walk_stream(content, res if isinstance(res, dict) else None,
                 (1.0, 0.0, 0.0, 1.0, 0.0, 0.0), 0)
    return spans


def extract_pdf_text_spans_builtin(pdf_path: str | Path,
                                   page_index: int = 0) -> list[PdfTextSpan]:
    """纯 Python 零外部依赖解析 PDF 指定页中的文字及其位置/角度。"""
    from .pdf_import import _PurePdf

    pdf = _PurePdf.from_file(Path(pdf_path))
    pages = pdf.pages()
    if page_index < 0 or page_index >= len(pages):
        return []
    return _extract_builtin_spans(pdf, pages[page_index])


# ---------------------------------------------------------------------------
# pdftotext -bbox-layout 精确行/词解析 + 旋转校准
# ---------------------------------------------------------------------------

def _tag_name(el: ET.Element) -> str:
    return el.tag.split("}")[-1].lower()


def _extract_pdftotext_spans(pdf_path: Path, page_index: int) -> Optional[list[PdfTextSpan]]:
    """调用 ``pdftotext -bbox-layout`` 提取文字外框；不可用或失败返回 None。"""
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    pnum = page_index + 1
    try:
        proc = subprocess.run(
            [exe, "-f", str(pnum), "-l", str(pnum), "-bbox-layout", str(pdf_path), "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=60,
        )
    except Exception:
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None

    try:
        root = ET.fromstring(proc.stdout)
    except ET.ParseError:
        return None

    pages_el = [el for el in root.iter() if _tag_name(el) == "page"]
    if not pages_el:
        return []
    page_el = pages_el[0]

    # 先解析 XML 所有行，检查是否含有文字及疑似竖排/旋转行
    parsed_lines: list[tuple[list[tuple[float, float, float, float, str]],
                             float, float, float, float, bool, float]] = []
    need_builtin_angle = False

    for line_el in (el for el in page_el.iter() if _tag_name(el) == "line"):
        word_els = [w for w in line_el if _tag_name(w) == "word"]
        words_raw: list[tuple[float, float, float, float, str]] = []
        for w in word_els:
            txt = (w.text or "").strip()
            if not txt:
                continue
            try:
                wx0 = float(w.attrib["xMin"])
                wy0 = float(w.attrib["yMin"])
                wx1 = float(w.attrib["xMax"])
                wy1 = float(w.attrib["yMax"])
            except (KeyError, ValueError):
                continue
            if wx1 <= wx0 or wy1 <= wy0:
                continue
            words_raw.append((wx0, wy0, wx1, wy1, txt))
        if not words_raw:
            continue

        lx0 = min(w[0] for w in words_raw)
        ly0 = min(w[1] for w in words_raw)
        lx1 = max(w[2] for w in words_raw)
        ly1 = max(w[3] for w in words_raw)
        lw = lx1 - lx0
        lh = ly1 - ly0

        angle = 0.0
        vertical_flag = False
        if len(words_raw) >= 2:
            dx_span = abs((words_raw[-1][0] + words_raw[-1][2]) * 0.5
                          - (words_raw[0][0] + words_raw[0][2]) * 0.5)
            dy_span = ((words_raw[-1][1] + words_raw[-1][3]) * 0.5
                       - (words_raw[0][1] + words_raw[0][3]) * 0.5)
            if abs(dy_span) > dx_span * 1.5 and abs(dy_span) > 1e-3:
                vertical_flag = True
                angle = 90.0 if dy_span < 0 else -90.0
        elif lh > lw * 1.5 and len(words_raw[0][4]) >= 2:
            vertical_flag = True
            angle = 90.0

        if vertical_flag:
            need_builtin_angle = True
        parsed_lines.append((words_raw, lx0, ly0, lx1, ly1, vertical_flag, angle))

    if not parsed_lines:
        # pdftotext 已确认页面无任何文本：直接返回空表，不再重复扫描大内容流
        return []

    # 仅在确有疑似旋转行时，才按需用内置流精确校准角度（区分 +90 / -90 / 180）
    builtin_orientations: list[tuple[float, float, float]] = []
    if need_builtin_angle:
        try:
            for bs in extract_pdf_text_spans_builtin(pdf_path, page_index):
                if abs(bs.angle_deg) > 1.0:
                    builtin_orientations.append(
                        ((bs.x0 + bs.x1) * 0.5, (bs.y0 + bs.y1) * 0.5, bs.angle_deg)
                    )
        except Exception:
            builtin_orientations = []

    spans: list[PdfTextSpan] = []
    for words_raw, lx0, ly0, lx1, ly1, vertical_flag, angle in parsed_lines:
        lw = lx1 - lx0
        lh = ly1 - ly0
        if builtin_orientations and vertical_flag:
            lcx = (lx0 + lx1) * 0.5
            lcy = (ly0 + ly1) * 0.5
            tol_match = max(lw, lh, 12.0) * 0.75
            best = None
            best_d = tol_match
            for bx, by, bang in builtin_orientations:
                d = math.hypot(bx - lcx, by - lcy)
                if d < best_d:
                    best_d = d
                    best = bang
            if best is not None:
                angle = best
                vertical_flag = abs(abs(angle) - 90.0) < 25.0

        if vertical_flag:
            line_sz = statistics.median(w[2] - w[0] for w in words_raw)
        else:
            line_sz = statistics.median(w[3] - w[1] for w in words_raw)

        for wx0, wy0, wx1, wy1, txt in words_raw:
            spans.append(PdfTextSpan(
                text=txt,
                x0=wx0, y0=wy0, x1=wx1, y1=wy1,
                font_size_pt=float(line_sz),
                angle_deg=float(angle),
            ))

    return spans


def extract_pdf_text_spans(pdf_path: str | Path, page_index: int = 0, *,
                           force_builtin: bool = False) -> list[PdfTextSpan]:
    """从 PDF 指定页提取文字片段与排版信息。

    优先使用 ``pdftotext -bbox-layout``（高精度真实字形框）；缺失或失败时
    回退纯 Python 内容流 + ``/ToUnicode`` 解析器；确认无文字则直接返回 ``[]``。
    """
    p = Path(pdf_path)
    if not p.exists():
        return []
    if not force_builtin and shutil.which("pdftotext"):
        spans = _extract_pdftotext_spans(p, page_index)
        if spans is not None:
            return spans
    try:
        return extract_pdf_text_spans_builtin(p, page_index)
    except Exception:
        return []


# ---------------------------------------------------------------------------
# 单线字体重排（保持原排版位置、行字号与旋转角度）
# ---------------------------------------------------------------------------

def _default_fonts(manager: FontManager,
                   font_names: Optional[Sequence[str]]) -> list:
    if manager is None:
        return []
    names = list(font_names or [])
    if names:
        fonts = resolve_fonts(TextSpec(font_names=names), manager)
        if fonts:
            return fonts
    # 默认：中文单线 + 英文 Hershey
    pick: list[str] = []
    for e in manager.entries():
        if e.kind == "stroke-json":
            pick.append(e.name)
            break
    for cand in ("futural", "futuram", "scripts"):
        if manager.get_entry(cand):
            pick.append(cand)
            break
    return resolve_fonts(TextSpec(font_names=pick), manager)


def _layout_span(text: str, fonts: list, size_mm: float
                 ) -> tuple[list[Stroke], BBox, list[str]]:
    if not fonts or not text:
        return [], BBox(), []
    spec = TextSpec(text=text, size=size_mm)
    lay = layout_text(text, fonts, spec.to_style(), origin=(0.0, 0.0))
    strokes = lay.strokes()
    box = BBox.from_points(p for s in strokes for p in s.points)
    return strokes, box, list(getattr(lay, "missing", []) or [])


def place_pdf_text_spans(
    spans: Sequence[PdfTextSpan],
    box: BBox,
    scale: float,
    manager: FontManager,
    *,
    font_names: Optional[Sequence[str]] = None,
    text_scale: float = 1.0,
    pt_scale: float = _PT_TO_PX,
    page_height_pt: float = 0.0,
    flip_y: bool = True,
    missing_out: Optional[set[str]] = None,
) -> list[Stroke]:
    """将提取出的 PDF 文字按原排版坐标、字号与旋转角用本软件字体重排为笔画。

    参数：
        box, scale: 与同一页图形共享的归一化包围盒与缩放系数。
        flip_y: ``True`` 表示 ``box`` 来自 SVG 用户坐标（Y 向下，``pt_scale=96/72``）；
                ``False`` 表示 ``box`` 来自内置 PDF 坐标（Y 向上 pt，需传 ``page_height_pt``
                将 ``PdfTextSpan`` 的 Y 向下 pt 翻成 Y 向上 pt 后再映射）。
    """
    if not spans:
        return []
    fonts = _default_fonts(manager, font_names)
    if not fonts:
        return []

    out: list[Stroke] = []
    for sp in spans:
        if flip_y:
            mx0, my0 = normalize_point(sp.x0 * pt_scale, sp.y0 * pt_scale, box, scale)
            mx1, my1 = normalize_point(sp.x1 * pt_scale, sp.y1 * pt_scale, box, scale)
        else:
            # spans 是 Y 向下 pt → 转 Y 向上 pt: y_up = page_height_pt - y_down
            uy0 = page_height_pt - sp.y1
            uy1 = page_height_pt - sp.y0
            mx0 = (sp.x0 - box.x0) * scale
            mx1 = (sp.x1 - box.x0) * scale
            my0 = (uy0 - box.y0) * scale
            my1 = (uy1 - box.y0) * scale

        bx0, bx1 = min(mx0, mx1), max(mx0, mx1)
        by0, by1 = min(my0, my1), max(my0, my1)
        w_mm = bx1 - bx0
        h_mm = by1 - by0
        if w_mm <= 1e-6 or h_mm <= 1e-6:
            continue

        ang = float(sp.angle_deg or 0.0)
        is_vert = abs(abs(ang) - 90.0) < 25.0
        span_len = h_mm if is_vert else w_mm
        raw_line_h = (sp.font_size_pt * pt_scale * scale) if sp.font_size_pt > 0 else (w_mm if is_vert else h_mm)
        line_h = min(raw_line_h, (w_mm if is_vert else h_mm) * 1.15) if raw_line_h > 0 else (w_mm if is_vert else h_mm)

        # PDF 框高含上下行留白，乘 0.80 贴近真实字身高度
        size_mm = max(0.8, line_h * 0.80 * float(text_scale or 1.0))
        strokes, ink, missing = _layout_span(sp.text, fonts, size_mm)
        if missing and missing_out is not None:
            missing_out.update(missing)
        if not strokes or ink.is_empty:
            continue

        # 仅当重排后明显超出原词框宽度时才微缩（防重叠/出列），不把短词强行拉宽变形
        k = 1.0
        if ink.width > span_len * 1.04 and span_len > 1e-4:
            k = max(0.25, span_len / ink.width)

        # 绕墨迹中心做等比缩放与旋转
        icx = (ink.x0 + ink.x1) * 0.5
        icy = (ink.y0 + ink.y1) * 0.5
        rad = math.radians(ang)
        ca, sa = math.cos(rad), math.sin(rad)

        def _xform(pt: tuple[float, float]) -> tuple[float, float]:
            dx = (pt[0] - icx) * k
            dy = (pt[1] - icy) * k
            return (dx * ca - dy * sa, dx * sa + dy * ca)

        # 计算旋转后水平/垂直方向边界，对齐原词框（左/始端对齐 + 副轴居中）
        xformed_strokes: list[tuple[list[tuple[float, float]], Stroke]] = []
        rbox = BBox()
        for s in strokes:
            pts = [_xform(p) for p in s.points]
            xformed_strokes.append((pts, s))
            for p in pts:
                rbox.expand(p)

        if rbox.is_empty:
            continue

        cx = (bx0 + bx1) * 0.5
        cy = (by0 + by1) * 0.5
        rcx = (rbox.x0 + rbox.x1) * 0.5
        rcy = (rbox.y0 + rbox.y1) * 0.5

        if abs(ang) < 5.0 and len(sp.text.strip()) > 1:
            # 水平多字符：左边缘对齐词框左边缘 + 垂直居中，更符合表格与段落左对齐
            tx = bx0 - rbox.x0
            ty = cy - rcy
        else:
            # 旋转或单字符：中心重合保证不偏离基准线
            tx = cx - rcx
            ty = cy - rcy

        # 若用 AffineTransform 也一致；直接平移最轻量
        _ = AffineTransform  # 保持显式导入用途清晰
        for pts, s in xformed_strokes:
            ws = [w * k for w in s.widths] if s.widths is not None else None
            out.append(
                Stroke(
                    [(x + tx, y + ty) for x, y in pts],
                    s.closed,
                    s.role,
                    s.group,
                    ws,
                )
            )
    return out
