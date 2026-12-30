"""PDF 矢量图导入（双引擎：``pdftocairo`` 优先 + 纯 Python PDF 解析兜底）。

策略：
    1. 系统装有 ``pdftocairo``（poppler）且 ``engine="auto"|"pdftocairo"`` 时，
       将目标页转为 SVG 后剔除整页纯白无描边背景矩形，再交由 :func:`.svg_import.import_svg`
       按 1:1 物理尺寸解析（可把内嵌字体一起转成精确矢量路径）。
    2. 未安装 ``pdftocairo`` 或显式指定 ``engine="builtin"`` 时，使用纯 Python
       PDF 内容流解析器（支持 xref / 增量更新 / obj 扫描兜底、``FlateDecode`` 解压、
       页面树、``MediaBox``/``CropBox``/``Rotate``、``q``/``Q``/``cm`` 状态机、
       路径与三次贝塞尔曲线、Form XObject ``Do``、纯白背景填充矩形过滤）。

坐标：PDF 为左下原点 **Y 向上**（单位 pt），导入后统一转为 mm，并将包围盒左下角
平移到原点 ``(0, 0)``，每条笔画打标 ``ROLE_STRUCTURE``。
"""

from __future__ import annotations

import math
import re
import shutil
import struct
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from .. import _native as native_mod
from ..core.geometry import BBox
from ..core.strokes import ROLE_GLYPH, ROLE_STRUCTURE, Stroke
from .pdf_text import (
    _PT_TO_PX,
    PdfTextSpan,
    extract_pdf_text_spans,
    place_pdf_text_spans,
)
from .svg_import import (
    _UNIT_TO_MM,
    import_svg,
    normalize_point,
    parse_svg_geometry,
)

_PT_TO_MM = 25.4 / 72.0
_MAX_XOBJ_DEPTH = 16


@dataclass
class PDFImportResult:
    """PDF 矢量导入结果。"""

    strokes: list[Stroke] = field(default_factory=list)
    width: float = 0.0
    height: float = 0.0
    page_count: int = 1
    page_index: int = 0
    engine: str = ""
    warnings: list[str] = field(default_factory=list)
    text_count: int = 0
    missing_chars: list[str] = field(default_factory=list)
    raw_stroke_count: int = 0

    def bbox(self) -> BBox:
        return BBox.from_points(p for s in self.strokes for p in s.points)


def pdf_available() -> bool:
    """纯 Python 解析器兜底可用，PDF 导入始终返回 True。"""
    return True


def find_pdftocairo() -> Optional[str]:
    return shutil.which("pdftocairo")


# ---------------------------------------------------------------------------
# 页面元信息探测（QtPdf 优先，纯 Python 解析兜底）
# ---------------------------------------------------------------------------

def _qt_pdf_info(path: Path) -> Optional[dict[str, Any]]:
    try:
        from PySide6.QtPdf import QPdfDocument
    except Exception:
        return None
    doc = QPdfDocument()
    try:
        err = doc.load(str(path))
        if err != QPdfDocument.Error.None_:
            return None
        count = int(doc.pageCount())
        if count <= 0:
            return None
        sizes: list[tuple[float, float]] = []
        for i in range(count):
            sz = doc.pagePointSize(i)
            sizes.append((float(sz.width()) * _PT_TO_MM,
                          float(sz.height()) * _PT_TO_MM))
        return {"page_count": count, "sizes_mm": sizes}
    except Exception:
        return None
    finally:
        try:
            doc.close()
        except Exception:
            pass


def pdf_info(path: str | Path) -> dict[str, Any]:
    """返回 PDF 元信息 ``{"page_count": int, "sizes_mm": [(w, h), ...]}``。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到 PDF 文件：{p}")
    info = _qt_pdf_info(p)
    if info is not None:
        return info
    pdf = _PurePdf.from_file(p)
    pages = pdf.pages()
    if not pages:
        raise ValueError("PDF 中不包含任何页面")
    sizes = [pdf.page_size_mm(pg) for pg in pages]
    return {"page_count": len(pages), "sizes_mm": sizes}


def pdf_page_count(path: str | Path) -> int:
    return int(pdf_info(path)["page_count"])


def pdf_page_size_mm(path: str | Path, page_index: int = 0) -> tuple[float, float]:
    info = pdf_info(path)
    count = info["page_count"]
    if page_index < 0 or page_index >= count:
        raise ValueError(f"PDF 页码超出范围：{page_index + 1}（共 {count} 页）")
    return tuple(info["sizes_mm"][page_index])


# ---------------------------------------------------------------------------
# pdftocairo SVG 导出 + 纯白背景矩形剔除
# ---------------------------------------------------------------------------

_WHITE_FILL_TOKENS = frozenset({
    "#fff", "#ffffff", "white", "rgb(100%,100%,100%)", "rgb(255,255,255)",
})


def _is_white_no_stroke(el: ET.Element, parent_style: dict[str, str]) -> bool:
    """判断一个 SVG `<rect>` 或 `<path>` 是否仅为纯白底色填充、无描边元素。"""
    style = dict(parent_style)
    # 先收集属性再覆盖 style 属性
    for k in ("fill", "stroke", "fill-opacity", "stroke-opacity"):
        if k in el.attrib:
            style[k] = el.attrib[k]
    raw_style = el.attrib.get("style", "")
    for decl in raw_style.split(";"):
        if ":" in decl:
            k, v = decl.split(":", 1)
            style[k.strip().lower()] = v.strip()

    fill_val = re.sub(r"\s+", "", style.get("fill", "").lower())
    stroke_val = re.sub(r"\s+", "", style.get("stroke", "none").lower())
    if fill_val not in _WHITE_FILL_TOKENS:
        return False
    if stroke_val not in ("", "none", "transparent"):
        return False
    # 确认几何只是单个闭合矩形（rect 直接满足，path 仅含 1 个 M + L/H/V + Z）
    tag = el.tag.split("}")[-1].lower()
    if tag == "rect":
        return True
    if tag == "path":
        d = el.attrib.get("d", "")
        cmds = re.findall(r"[A-Za-z]", d)
        # 典型矩形路径：M L L L Z（或 pdftocairo 附加闭合回起点 M），无曲线 C/Q/A 即可视为纯白填充矩形
        if (cmds and cmds[0].upper() == "M"
                and all(c.upper() in ("M", "L", "H", "V", "Z") for c in cmds)
                and len(cmds) <= 8):
            return True
    return False


def _strip_white_page_background_svg(svg_path: Path) -> None:
    """原地移除 ``pdftocairo -svg`` 生成的纯白无描边整页背景矩形路径。"""
    try:
        text = svg_path.read_text(encoding="utf-8")
        root = ET.fromstring(text)
    except Exception:
        return

    # 注册 SVG 常见命名空间避免输出 ns0 前缀
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")

    def _walk_strip(parent: ET.Element, inherited_style: dict[str, str]) -> bool:
        changed = False
        cur_style = dict(inherited_style)
        for k in ("fill", "stroke"):
            if k in parent.attrib:
                cur_style[k] = parent.attrib[k]
        raw_style = parent.attrib.get("style", "")
        for decl in raw_style.split(";"):
            if ":" in decl:
                k, v = decl.split(":", 1)
                cur_style[k.strip().lower()] = v.strip()

        to_remove: list[ET.Element] = []
        for child in list(parent):
            ctag = child.tag.split("}")[-1].lower()
            if ctag in ("defs", "clippath", "mask"):
                continue
            if ctag in ("rect", "path") and _is_white_no_stroke(child, cur_style):
                to_remove.append(child)
            elif ctag in ("g", "svg"):
                if _walk_strip(child, cur_style):
                    changed = True
        for child in to_remove:
            parent.remove(child)
            changed = True
        return changed

    if _walk_strip(root, {}):
        svg_path.write_text(
            ET.tostring(root, encoding="unicode"), encoding="utf-8"
        )


def _strip_text_elements_svg(svg_path: Path) -> bool:
    """移除 ``pdftocairo -svg`` 生成的文字字形（``use``/``text``/``tspan``/``defs`` 等）。

    当 PDF 开启「单线字体重排」时，需剥离原有的填充文字轮廓再放入
    ``place_pdf_text_spans`` 产出的单线笔画，避免同一位置出现双层文字。
    """
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")

    def _local(tag) -> str:
        return str(tag).rsplit("}", 1)[-1].lower()

    def _drop(parent: ET.Element) -> None:
        for child in list(parent):
            if _local(child.tag) in ("use", "text", "tspan", "defs", "clippath", "mask"):
                parent.remove(child)
            else:
                _drop(child)

    try:
        tree = ET.parse(str(svg_path))
    except Exception:
        return False
    _drop(tree.getroot())
    try:
        tree.write(str(svg_path), encoding="utf-8", xml_declaration=True)
    except Exception:
        return False
    return True


# ---------------------------------------------------------------------------
# 矢量合理化管道（退化消除 / 三角网格边界提取 / 共线合并 / 开放线拼接）
# ---------------------------------------------------------------------------

def _rdp_iter(pts: Sequence[tuple[float, float]], eps: float) -> list[tuple[float, float]]:
    """迭代版 Douglas-Peucker 折线简化（防大路径递归溢出）。"""
    n = len(pts)
    if n <= 2:
        return list(pts)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b - a <= 1:
            continue
        x0, y0 = pts[a]
        x1, y1 = pts[b]
        dx, dy = x1 - x0, y1 - y0
        l2 = dx * dx + dy * dy
        max_d = -1.0
        max_i = a
        for i in range(a + 1, b):
            px, py = pts[i]
            if l2 < 1e-12:
                d = math.hypot(px - x0, py - y0)
            else:
                t = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / l2))
                d = math.hypot(px - (x0 + t * dx), py - (y0 + t * dy))
            if d > max_d:
                max_d = d
                max_i = i
        if max_d > eps:
            keep[max_i] = True
            stack.append((a, max_i))
            stack.append((max_i, b))
    return [p for p, k in zip(pts, keep) if k]


def _dedup_collinear_segments(
    segs: Sequence[tuple[tuple[float, float], tuple[float, float]]],
    tol: float,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """合并同一条直线上互相重叠/首尾相接的 2 点线段，消除 CAD 重复画线。"""
    # 只按角度归桶，再在桶内按法向截距 d 排序聚类，防止相邻截距跨桶边界漏合并
    ang_buckets: dict[int, list[tuple[float, float, float, float, float, float, float]]] = defaultdict(list)
    out: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for p0, p1 in segs:
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        if math.hypot(dx, dy) < 1e-5:
            continue
        ang = math.atan2(dy, dx)
        if ang < 0.0:
            ang += math.pi
        if ang >= math.pi - 1e-4:
            ang = 0.0
        ux, uy = math.cos(ang), math.sin(ang)
        nx, ny = -uy, ux
        d = nx * p0[0] + ny * p0[1]
        t0 = ux * p0[0] + uy * p0[1]
        t1 = ux * p1[0] + uy * p1[1]
        if t0 > t1:
            t0, t1 = t1, t0
        ang_buckets[round(ang * 500.0)].append((d, t0, t1, ux, uy, nx, ny))

    for items in ang_buckets.values():
        items.sort(key=lambda x: x[0])
        # 先按法向截距连续聚类（距离 <= tol 视为同一直线）
        clusters: list[list[tuple[float, float, float, float, float, float, float]]] = []
        for item in items:
            if clusters and abs(item[0] - clusters[-1][-1][0]) <= tol:
                clusters[-1].append(item)
            else:
                clusters.append([item])

        for cl in clusters:
            cl.sort(key=lambda x: x[1])
            merged: list[tuple[float, float, float, float, float, float, float]] = []
            for d, t0, t1, ux, uy, nx, ny in cl:
                if merged and t0 <= merged[-1][1] + tol:
                    pt0, pt1, pux, puy, pnx, pny, pd = merged[-1]
                    merged[-1] = (pt0, max(pt1, t1), pux, puy, pnx, pny, pd)
                else:
                    merged.append((t0, t1, ux, uy, nx, ny, d))
            for t0, t1, ux, uy, nx, ny, d in merged:
                if t1 - t0 < 1e-5:
                    continue
                out.append((
                    (ux * t0 + nx * d, uy * t0 + ny * d),
                    (ux * t1 + nx * d, uy * t1 + ny * d),
                ))
    return out


def _chain_open_strokes(
    polylines: Sequence[list[tuple[float, float]]],
    tol: float,
) -> list[Stroke]:
    """按端点邻近关系拼接开放折线，减少写字机频繁抬落笔。"""
    if not polylines:
        return []
    q = 1.0 / max(1e-4, tol)

    def _qpt(p: tuple[float, float]) -> tuple[int, int]:
        return (round(p[0] * q), round(p[1] * q))

    adj: dict[tuple[int, int], list[tuple[int, bool]]] = defaultdict(list)
    for idx, pts in enumerate(polylines):
        adj[_qpt(pts[0])].append((idx, True))
        adj[_qpt(pts[-1])].append((idx, False))

    used = [False] * len(polylines)
    out: list[Stroke] = []
    for i in range(len(polylines)):
        if used[i]:
            continue
        used[i] = True
        chain = list(polylines[i])
        while True:
            nxt = None
            for idx, is_start in adj[_qpt(chain[-1])]:
                if not used[idx]:
                    nxt = (idx, is_start)
                    break
            if nxt is None:
                break
            idx, is_start = nxt
            used[idx] = True
            pts = polylines[idx] if is_start else list(reversed(polylines[idx]))
            chain.extend(pts[1:])
        while True:
            nxt = None
            for idx, is_start in adj[_qpt(chain[0])]:
                if not used[idx]:
                    nxt = (idx, is_start)
                    break
            if nxt is None:
                break
            idx, is_start = nxt
            used[idx] = True
            pts = list(reversed(polylines[idx])) if is_start else polylines[idx]
            chain = list(pts[:-1]) + chain

        closed = (
            len(chain) >= 4
            and math.hypot(chain[0][0] - chain[-1][0], chain[0][1] - chain[-1][1]) <= tol
        )
        if closed:
            chain.pop()
        if len(chain) >= 2:
            out.append(Stroke(chain, closed, ROLE_STRUCTURE))
    return out


def optimize_pdf_strokes(
    strokes: Sequence[Stroke],
    *,
    tol_mm: float = 0.02,
    simplify_eps_mm: float = 0.03,
) -> list[Stroke]:
    """清理与合并 PDF 矢量笔画（保留已重排的 ``role="glyph"`` 文字不动）：

    1. 去除闭合路径重复尾点，过滤零面积退化闭合三角形（如 AutoCAD 细边退化片）；
    2. 对三角剖分网格按 ``0.001 mm`` 网格对消内部共享边（偶次边消去、奇次边保留），
       将外部轮廓边首尾拼接并简化冗余共线点（独立三角形仅 1 次出现会完整保留）；
    3. 合并重叠共线 2 点线段并按端点拼接开放折线，大幅减少写字机抬落笔与重复划纸。
    """
    if strokes and native_mod.is_available():
        if any(s.role == ROLE_GLYPH for s in strokes):
            struct_in = [s for s in strokes if s.role != ROLE_GLYPH]
            glyph_kept = [s for s in strokes if s.role == ROLE_GLYPH]
            if not struct_in:
                return glyph_kept
            native_res = native_mod.optimize_pdf_strokes_native(
                struct_in, tol_mm=tol_mm, simplify_eps_mm=simplify_eps_mm
            )
            if native_res is not None:
                return native_res + glyph_kept
        else:
            native_res = native_mod.optimize_pdf_strokes_native(
                strokes, tol_mm=tol_mm, simplify_eps_mm=simplify_eps_mm
            )
            if native_res is not None:
                return native_res

    glyph_strokes: list[Stroke] = []
    tri_edges: Counter[tuple[tuple[int, int], tuple[int, int]]] = Counter()
    tri_edge_pts: dict[tuple[tuple[int, int], tuple[int, int]],
                       tuple[tuple[float, float], tuple[float, float]]] = {}
    q_tri = 1000.0  # 0.001 mm 量化

    def _qpt_tri(p: tuple[float, float]) -> tuple[int, int]:
        return (round(p[0] * q_tri), round(p[1] * q_tri))

    open_2pt: list[tuple[tuple[float, float], tuple[float, float]]] = []
    open_multi: list[list[tuple[float, float]]] = []
    closed_other: list[Stroke] = []
    # 先收集非退化闭合三角形及其最大边长，仅对密集微小网格消边，保护普通几何三角形公共边
    triangles: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float], float, int]] = []

    for s in strokes:
        if s.role == ROLE_GLYPH:
            glyph_strokes.append(s)
            continue
        pts = list(s.points)
        if len(pts) < 2:
            continue
        closed = bool(s.closed)
        # 去除相邻极近重复点
        dedup = [pts[0]]
        for p in pts[1:]:
            if math.hypot(p[0] - dedup[-1][0], p[1] - dedup[-1][1]) > 1e-5:
                dedup.append(p)
        if closed and len(dedup) >= 2 and math.hypot(dedup[0][0] - dedup[-1][0], dedup[0][1] - dedup[-1][1]) < 1e-3:
            dedup.pop()
        if len(dedup) < 2:
            continue
        if closed and len(dedup) < 3:
            # 退化成 2 点闭合线段无面积可丢弃
            continue

        if closed and len(dedup) == 3:
            p0, p1, p2 = dedup
            area2 = abs((p1[0] - p0[0]) * (p2[1] - p0[1]) - (p2[0] - p0[0]) * (p1[1] - p0[1]))
            if area2 < 1e-6:
                continue
            max_edge = max(
                math.hypot(p1[0] - p0[0], p1[1] - p0[1]),
                math.hypot(p2[0] - p1[0], p2[1] - p1[1]),
                math.hypot(p0[0] - p2[0], p0[1] - p2[1]),
            )
            triangles.append((p0, p1, p2, max_edge, s.group))
            continue

        if closed:
            closed_other.append(Stroke(dedup, True, ROLE_STRUCTURE, s.group))
        elif len(dedup) == 2:
            open_2pt.append((dedup[0], dedup[1]))
        else:
            open_multi.append(dedup)

    # 仅当存在密集三角剖分网（闭合三角形总数 >= 16）时，对边长 <= 5mm 的网格执行共享边对消
    mesh_mode = len(triangles) >= 16
    for p0, p1, p2, max_edge, grp in triangles:
        if mesh_mode and max_edge <= 5.0:
            qs = [_qpt_tri(p0), _qpt_tri(p1), _qpt_tri(p2)]
            ps = [p0, p1, p2]
            for i in range(3):
                a, b = qs[i], qs[(i + 1) % 3]
                if a == b:
                    continue
                if a < b:
                    k = (a, b)
                    ep = (ps[i], ps[(i + 1) % 3])
                else:
                    k = (b, a)
                    ep = (ps[(i + 1) % 3], ps[i])
                tri_edges[k] += 1
                if k not in tri_edge_pts:
                    tri_edge_pts[k] = ep
        else:
            closed_other.append(Stroke([p0, p1, p2], True, ROLE_STRUCTURE, grp))

    boundary_strokes: list[Stroke] = []
    if tri_edges:
        b_edges = [k for k, cnt in tri_edges.items() if cnt % 2 == 1]
        adj: dict[tuple[int, int], list[tuple[tuple[int, int], int]]] = defaultdict(list)
        for idx, (a, b) in enumerate(b_edges):
            adj[a].append((b, idx))
            adj[b].append((a, idx))
        used = [False] * len(b_edges)

        def _pt_of(qnode: tuple[int, int], idx: int) -> tuple[float, float]:
            a, _b = b_edges[idx]
            pa, pb = tri_edge_pts[b_edges[idx]]
            return pa if qnode == a else pb

        for pass_idx in (0, 1):
            for node, nbrs in list(adj.items()):
                if pass_idx == 0 and len(nbrs) == 2:
                    continue
                for nxt, eidx in nbrs:
                    if used[eidx]:
                        continue
                    used[eidx] = True
                    chain_q = [node, nxt]
                    chain_p = [_pt_of(node, eidx), _pt_of(nxt, eidx)]
                    cur = nxt
                    while True:
                        found = None
                        for nb, ei in adj[cur]:
                            if not used[ei]:
                                found = (nb, ei)
                                break
                        if found is None:
                            break
                        nb, ei = found
                        used[ei] = True
                        chain_q.append(nb)
                        chain_p.append(_pt_of(nb, ei))
                        cur = nb
                        if cur == node:
                            break
                    is_closed = len(chain_q) >= 3 and chain_q[0] == chain_q[-1]
                    if is_closed:
                        chain_p.pop()
                    if is_closed and len(chain_p) >= 3:
                        pts_s = _rdp_iter(chain_p + [chain_p[0]], simplify_eps_mm)
                        if len(pts_s) >= 4:
                            boundary_strokes.append(Stroke(pts_s[:-1], True, ROLE_STRUCTURE))
                    elif len(chain_p) >= 2:
                        pts_s = _rdp_iter(chain_p, simplify_eps_mm)
                        if len(pts_s) >= 2:
                            boundary_strokes.append(Stroke(pts_s, False, ROLE_STRUCTURE))

    merged_2pt = _dedup_collinear_segments(open_2pt, tol=tol_mm)
    open_all = [[p0, p1] for p0, p1 in merged_2pt] + open_multi
    chained_open = _chain_open_strokes(open_all, tol=tol_mm)

    return chained_open + closed_other + boundary_strokes + glyph_strokes


def _import_via_pdftocairo(
    pdf_path: Path,
    page_index: int,
    target_width_mm: Optional[float],
    tolerance: float,
    page_count: int,
    *,
    effective_text_mode: str = "outline",
    font_names: Optional[Sequence[str]] = None,
    manager: Optional[Any] = None,
    text_scale: float = 1.0,
    optimize: bool = True,
) -> PDFImportResult:
    cairo = find_pdftocairo()
    if not cairo:
        raise RuntimeError("未找到 pdftocairo 命令")

    result = PDFImportResult(
        page_count=page_count, page_index=page_index, engine="pdftocairo"
    )
    page_num = page_index + 1

    spans: list[PdfTextSpan] = []
    if effective_text_mode == "font":
        spans = extract_pdf_text_spans(pdf_path, page_index, force_builtin=False)

    with tempfile.TemporaryDirectory(prefix="ws_pdf_") as tmp:
        out_base = Path(tmp) / "page.svg"
        proc = subprocess.run(
            [cairo, "-svg", "-f", str(page_num), "-l", str(page_num),
             str(pdf_path), str(out_base)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=60,
        )
        candidates = sorted(Path(tmp).glob("page*.svg"))
        if proc.returncode != 0 or not candidates:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(err or f"pdftocairo 退出码 {proc.returncode}")
        svg_file = candidates[0]
        _strip_white_page_background_svg(svg_file)

        if (effective_text_mode == "font" and spans) or effective_text_mode == "none":
            _strip_text_elements_svg(svg_file)

        if effective_text_mode == "font" and spans and manager is not None:
            raw_gfx, warns = parse_svg_geometry(svg_file, tolerance=tolerance)
            result.warnings.extend(warns)
            if raw_gfx or spans:
                ub = BBox.from_points(p for s in raw_gfx for p in s.points)
                for sp in spans:
                    ub.expand((sp.x0 * _PT_TO_PX, sp.y0 * _PT_TO_PX))
                    ub.expand((sp.x1 * _PT_TO_PX, sp.y1 * _PT_TO_PX))
                scale = (float(target_width_mm) / ub.width) if (target_width_mm and ub.width > 1e-9) else _UNIT_TO_MM["px"]
                gfx_strokes = [
                    Stroke([normalize_point(x, y, ub, scale) for x, y in s.points],
                           s.closed, ROLE_STRUCTURE)
                    for s in raw_gfx
                ]
                result.raw_stroke_count = len(gfx_strokes)
                if optimize:
                    gfx_strokes = optimize_pdf_strokes(gfx_strokes)
                missing: set[str] = set()
                text_strokes = place_pdf_text_spans(
                    spans, ub, scale, manager,
                    font_names=font_names,
                    text_scale=text_scale,
                    pt_scale=_PT_TO_PX,
                    flip_y=True,
                    missing_out=missing,
                )
                result.strokes = gfx_strokes + text_strokes
                result.text_count = len(spans)
                result.missing_chars = sorted(missing)
        else:
            svg_res = import_svg(
                svg_file, target_width_mm=target_width_mm,
                tolerance=tolerance, natural_scale=None,
            )
            result.raw_stroke_count = len(svg_res.strokes)
            result.strokes = (
                optimize_pdf_strokes(svg_res.strokes)
                if optimize else svg_res.strokes
            )
            for w in svg_res.warnings:
                if "SVG" in w:
                    result.warnings.append(
                        "PDF 该页未找到可绘制矢量图形（可能是纯扫描位图或仅含纯白底色）"
                    )
                else:
                    result.warnings.append(w)

        if result.strokes:
            nb = BBox.from_points(p for s in result.strokes for p in s.points)
            result.width = nb.width
            result.height = nb.height
        elif not result.warnings:
            result.warnings.append(
                "PDF 该页未找到可绘制矢量图形（可能是纯扫描位图或仅含纯白底色）"
            )
    return result


# ---------------------------------------------------------------------------
# 纯 Python PDF 1.x 解析器与内容流矢量提取引擎
# ---------------------------------------------------------------------------

class _PdfRef:
    __slots__ = ("num", "gen")

    def __init__(self, num: int, gen: int) -> None:
        self.num = num
        self.gen = gen

    def __repr__(self) -> str:
        return f"_PdfRef({self.num}, {self.gen})"


class _PdfStream:
    __slots__ = ("header", "raw")

    def __init__(self, header: dict[str, Any], raw: bytes) -> None:
        self.header = header
        self.raw = raw


class _PdfName(str):
    pass


def _pdf_skip_ws(data: bytes, pos: int) -> int:
    n = len(data)
    while pos < n:
        b = data[pos]
        if b in b" \t\r\n\x00\x0c":
            pos += 1
        elif b == 0x25:  # '%' 注释直到行尾
            while pos < n and data[pos] not in (0x0A, 0x0D):
                pos += 1
        else:
            break
    return pos


def _pdf_read_token(data: bytes, pos: int) -> tuple[Any, int]:
    """从字节串 `pos` 起读取下一个 PDF 词法单元，返回 `(token, new_pos)`。"""
    n = len(data)
    pos = _pdf_skip_ws(data, pos)
    if pos >= n:
        return None, pos

    ch = data[pos]
    if ch == 0x3C:  # '<' 或 '<<'
        if pos + 1 < n and data[pos + 1] == 0x3C:
            return "<<", pos + 2
        end = data.find(b">", pos + 1)
        if end < 0:
            return data[pos:].decode("latin-1"), n
        return data[pos + 1:end].decode("latin-1"), end + 1

    if ch == 0x3E:  # '>' 或 '>>'
        if pos + 1 < n and data[pos + 1] == 0x3E:
            return ">>", pos + 2
        return ">", pos + 1

    if ch in (0x5B, 0x5D):  # '[' 或 ']'
        return chr(ch), pos + 1

    if ch == 0x28:  # '(' 字符串字面量（支持括号嵌套与转义）
        depth = 1
        i = pos + 1
        out = bytearray()
        while i < n and depth > 0:
            c = data[i]
            if c == 0x5C:  # '\'
                i += 1
                if i < n:
                    out.append(data[i])
                    i += 1
                continue
            if c == 0x28:
                depth += 1
                out.append(c)
            elif c == 0x29:
                depth -= 1
                if depth > 0:
                    out.append(c)
            else:
                out.append(c)
            i += 1
        return out.decode("latin-1", errors="replace"), i

    if ch == 0x2F:  # '/Name'
        i = pos + 1
        while i < n and data[i] not in b" \t\r\n\x00\x0c/<>[]()%{}":
            i += 1
        return _PdfName(data[pos:i].decode("latin-1")), i

    # 普通关键字或数字
    i = pos
    while i < n and data[i] not in b" \t\r\n\x00\x0c/<>[]()%{}":
        i += 1
    word = data[pos:i].decode("latin-1")
    return word, i


_MAX_PDF_PARSE_DEPTH = 64
_MAX_PDF_STREAM_BYTES = 64 * 1024 * 1024
_MAX_PDF_STROKES = 200_000


def _pdf_parse_object(data: bytes, pos: int, _depth: int = 0) -> tuple[Any, int]:
    """解析 PDF 对象（字典、数组、流、数字、布尔、引用、名称、字符串）。"""
    if _depth > _MAX_PDF_PARSE_DEPTH:
        return None, pos
    tok, pos = _pdf_read_token(data, pos)
    if tok is None:
        return None, pos
    if tok == "<<":
        d: dict[str, Any] = {}
        while True:
            nxt, pos2 = _pdf_read_token(data, pos)
            if nxt is None or nxt == ">>":
                pos = pos2
                break
            key = str(nxt)
            val, pos = _pdf_parse_object(data, pos2, _depth + 1)
            d[key] = val
        # 检查是否紧跟 stream
        ws = _pdf_skip_ws(data, pos)
        if data[ws:ws + 6] == b"stream":
            sp = ws + 6
            if data[sp:sp + 2] == b"\r\n":
                sp += 2
            elif sp < len(data) and data[sp] in (0x0A, 0x0D):
                sp += 1
            length = d.get("/Length")
            raw_len = length if isinstance(length, int) and length >= 0 else None
            if raw_len is not None and sp + raw_len <= len(data):
                raw_bytes = data[sp:sp + raw_len]
                ep = _pdf_skip_ws(data, sp + raw_len)
                if data[ep:ep + 9] == b"endstream":
                    ep += 9
                return _PdfStream(d, raw_bytes), ep
            end_st = data.find(b"endstream", sp)
            if end_st < 0:
                return _PdfStream(d, data[sp:]), len(data)
            raw_bytes = data[sp:end_st].rstrip(b"\r\n")
            return _PdfStream(d, raw_bytes), end_st + 9
        return d, pos

    if tok == "[":
        arr: list[Any] = []
        while True:
            p_check = _pdf_skip_ws(data, pos)
            if p_check >= len(data):
                pos = p_check
                break
            if data[p_check:p_check + 1] == b"]":
                pos = p_check + 1
                break
            item, pos = _pdf_parse_object(data, pos, _depth + 1)
            arr.append(item)
        return arr, pos

    if isinstance(tok, _PdfName):
        return tok, pos

    if tok == "true":
        return True, pos
    if tok == "false":
        return False, pos
    if tok == "null":
        return None, pos

    # 可能是整数或 `num gen R` 间接引用
    if re.fullmatch(r"[+-]?\d+", str(tok)):
        num = int(tok)
        save_pos = pos
        t2, p2 = _pdf_read_token(data, pos)
        if t2 is not None and re.fullmatch(r"\d+", str(t2)):
            t3, p3 = _pdf_read_token(data, p2)
            if t3 == "R":
                return _PdfRef(num, int(t2)), p3
        return num, save_pos

    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)", str(tok)):
        return float(tok), pos

    return tok, pos


class _UnsupportedBuiltinPdfError(Exception):
    """内置 PDF 解析器遇到暂不支持的加密或流滤镜时抛出，供 auto 模式回退 pdftocairo。"""


class _PurePdf:
    """轻量纯 Python PDF 解析器（聚焦页面结构与矢量路径抽取）。"""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offsets: dict[int, int] = {}
        self.trailer: dict[str, Any] = {}
        self._obj_cache: dict[int, Any] = {}
        self.has_unsupported_filter: bool = False
        self.is_encrypted: bool = False
        self._scan_objects()

    @classmethod
    def from_file(cls, path: Path) -> "_PurePdf":
        raw = path.read_bytes()
        if b"%PDF-" not in raw[:1024]:
            raise ValueError("不是有效的 PDF 文件")
        return cls(raw)

    def _scan_objects(self) -> None:
        """解析 xref 表、ObjStm 压缩对象流并收集 trailer。"""
        data = self.data
        # 1) 扫描全部 `N G obj` 位置作为强韧索引
        for m in re.finditer(rb"(?:^|[\r\n])\s*(\d+)\s+(\d+)\s+obj\b", data):
            num = int(m.group(1))
            obj_start = data.find(m.group(1), m.start())
            self.offsets[num] = obj_start

        # 2) 解析最后有效的传统 trailer（含增量更新）
        for m in re.finditer(rb"\btrailer\s*<<", data):
            pos = m.start() + len("trailer")
            tr_dict, _ = _pdf_parse_object(data, pos)
            if isinstance(tr_dict, dict):
                self.trailer.update(tr_dict)

        # 3) 展开 PDF 1.5+ /Type /ObjStm 压缩对象流与收集 /Type /XRef 中的 /Root
        objstm_ids: list[int] = []
        for num in list(self.offsets):
            obj = self.get_obj(num)
            if isinstance(obj, _PdfStream):
                otype = str(obj.header.get("/Type", ""))
                if otype == "/ObjStm":
                    objstm_ids.append(num)
                elif otype == "/XRef":
                    if "/Root" in obj.header:
                        self.trailer["/Root"] = obj.header["/Root"]
                    if "/Info" in obj.header and "/Info" not in self.trailer:
                        self.trailer["/Info"] = obj.header["/Info"]
                    if "/Encrypt" in obj.header:
                        self.trailer["/Encrypt"] = obj.header["/Encrypt"]
        for oid in objstm_ids:
            try:
                self._unpack_objstm(self.get_obj(oid))
            except Exception:
                continue

        # 4) 兜底：若 trailer 仍无 /Root，在全部对象与已解包 ObjStm 中检索 /Type /Catalog
        if "/Root" not in self.trailer:
            for num, obj in list(self._obj_cache.items()):
                if isinstance(obj, dict) and obj.get("/Type") == "/Catalog":
                    self.trailer["/Root"] = _PdfRef(num, 0)
                    break
        if "/Root" not in self.trailer:
            for num in list(self.offsets):
                obj = self.get_obj(num)
                if isinstance(obj, dict) and obj.get("/Type") == "/Catalog":
                    self.trailer["/Root"] = _PdfRef(num, 0)
                    break
        self.is_encrypted = "/Encrypt" in self.trailer

    def _unpack_objstm(self, st: Any) -> None:
        """解压 PDF 1.5+ ``/Type /ObjStm`` 压缩对象流并将内部对象填入缓存。"""
        if not isinstance(st, _PdfStream):
            return
        n_objs = self.resolve(st.header.get("/N"))
        first = self.resolve(st.header.get("/First"))
        if not isinstance(n_objs, int) or not isinstance(first, int) or n_objs <= 0 or first < 0:
            return
        body = self.decode_stream(st)
        if not body or first > len(body):
            return
        header_tokens = body[:first].decode("latin-1", errors="replace").split()
        pairs_count = min(n_objs, len(header_tokens) // 2)
        for i in range(pairs_count):
            try:
                obj_num = int(header_tokens[2 * i])
                rel_off = int(header_tokens[2 * i + 1])
            except ValueError:
                continue
            if obj_num in self._obj_cache or obj_num in self.offsets:
                continue
            start_off = first + rel_off
            if 0 <= start_off < len(body):
                try:
                    val, _ = _pdf_parse_object(body, start_off)
                    self._obj_cache[obj_num] = val
                except Exception:
                    continue

    def get_obj(self, ref: Any) -> Any:
        if isinstance(ref, _PdfRef):
            num = ref.num
        elif isinstance(ref, int):
            num = ref
        else:
            return ref
        if num in self._obj_cache:
            return self._obj_cache[num]
        off = self.offsets.get(num)
        if off is None:
            return None
        # 跳过 `num gen obj`
        m = re.match(rb"\d+\s+\d+\s+obj\b", self.data[off:off + 64])
        if not m:
            return None
        val, _ = _pdf_parse_object(self.data, off + m.end())
        self._obj_cache[num] = val
        return val

    def resolve(self, val: Any) -> Any:
        seen: set[int] = set()
        while isinstance(val, _PdfRef):
            if val.num in seen:
                return None
            seen.add(val.num)
            nxt = self.get_obj(val)
            if nxt is val:
                break
            val = nxt
        return val

    def decode_stream(self, st: _PdfStream) -> bytes:
        raw = st.raw
        # 若 Stream 的 /Length 当时是间接引用导致边界估计偏长，裁剪末尾空白
        flt = self.resolve(st.header.get("/Filter"))
        filters = flt if isinstance(flt, list) else ([flt] if flt else [])
        out = raw
        for f in filters:
            fname = str(f)
            if fname == "/FlateDecode":
                decomp = zlib.decompressobj()
                try:
                    out = decomp.decompress(out, _MAX_PDF_STREAM_BYTES + 1)
                except zlib.error:
                    # 容错尝试剥离尾部换行后再解压
                    decomp = zlib.decompressobj()
                    out = decomp.decompress(out.rstrip(b"\r\n"), _MAX_PDF_STREAM_BYTES + 1)
                if len(out) > _MAX_PDF_STREAM_BYTES or decomp.unconsumed_tail:
                    raise _UnsupportedBuiltinPdfError("PDF 流解压结果超过 64MB 安全上限")
            elif fname == "/ASCIIHexDecode":
                cleaned = re.sub(rb"\s+", b"", out).split(b">")[0]
                if len(cleaned) % 2:
                    cleaned += b"0"
                out = bytes.fromhex(cleaned.decode("ascii"))
            elif fname:
                # 其它过滤器暂不支持时标记并原样保留
                self.has_unsupported_filter = True
        return out

    def pages(self) -> list[dict[str, Any]]:
        """遍历 `/Root → /Pages` 树，返回展开继承属性的页面字典列表。"""
        root = self.resolve(self.trailer.get("/Root"))
        if not isinstance(root, dict):
            return []
        pages_root = self.resolve(root.get("/Pages"))
        if not isinstance(pages_root, dict):
            return []

        result: list[dict[str, Any]] = []
        visited: set[int] = set()

        def _walk(node_ref: Any, inherited: dict[str, Any]) -> None:
            if isinstance(node_ref, _PdfRef):
                if node_ref.num in visited:
                    return
                visited.add(node_ref.num)
            node = self.resolve(node_ref)
            if not isinstance(node, dict):
                return
            merged = dict(inherited)
            for k in ("/MediaBox", "/CropBox", "/Resources", "/Rotate"):
                if k in node:
                    merged[k] = node[k]
            ntype = str(node.get("/Type", ""))
            if ntype == "/Page" or "/Kids" not in node:
                page_dict = dict(merged)
                page_dict.update(node)
                result.append(page_dict)
                return
            kids = self.resolve(node.get("/Kids"))
            if isinstance(kids, list):
                for kid in kids:
                    _walk(kid, merged)

        _walk(root.get("/Pages"), {})
        return result

    def page_box_pt(self, page: dict[str, Any]) -> tuple[float, float, float, float]:
        box = self.resolve(page.get("/CropBox") or page.get("/MediaBox"))
        if isinstance(box, list) and len(box) >= 4:
            vals = [float(self.resolve(x)) for x in box[:4]]
            x0, x1 = min(vals[0], vals[2]), max(vals[0], vals[2])
            y0, y1 = min(vals[1], vals[3]), max(vals[1], vals[3])
            return (x0, y0, x1, y1)
        return (0.0, 0.0, 595.28, 841.89)

    def page_size_mm(self, page: dict[str, Any]) -> tuple[float, float]:
        x0, y0, x1, y1 = self.page_box_pt(page)
        w = max(1.0, x1 - x0)
        h = max(1.0, y1 - y0)
        rot = int(self.resolve(page.get("/Rotate")) or 0) % 360
        if rot in (90, 270):
            w, h = h, w
        return (w * _PT_TO_MM, h * _PT_TO_MM)

    def page_content_bytes(self, page: dict[str, Any]) -> bytes:
        contents = self.resolve(page.get("/Contents"))
        if contents is None:
            return b""
        if isinstance(contents, _PdfStream):
            return self.decode_stream(contents)
        if isinstance(contents, list):
            parts: list[bytes] = []
            for item in contents:
                st = self.resolve(item)
                if isinstance(st, _PdfStream):
                    parts.append(self.decode_stream(st))
            return b"\n".join(parts)
        return b""


def _tokenize_content_stream(stream: bytes) -> list[Any]:
    """将 PDF 内容流字节拆分为数字、名称、字符串、数组与操作符词法序列。"""
    tokens: list[Any] = []
    n = len(stream)
    pos = 0
    while pos < n:
        pos = _pdf_skip_ws(stream, pos)
        if pos >= n:
            break
        ch = stream[pos]
        if ch in (0x5B, 0x3C, 0x28, 0x2F):  # '[' '<' '(' '/'
            obj, pos = _pdf_parse_object(stream, pos)
            tokens.append(obj)
            continue
        i = pos
        while i < n and stream[i] not in b" \t\r\n\x00\x0c/<>[]()%{}":
            i += 1
        word = stream[pos:i].decode("latin-1")
        pos = i
        if word == "BI":
            # 跳过内联图像字典与二进制负载 `BI ... ID ... EI`
            while pos < n:
                pos = _pdf_skip_ws(stream, pos)
                if pos >= n:
                    break
                c = stream[pos]
                if c in (0x5B, 0x3C, 0x28, 0x2F):
                    _, pos = _pdf_parse_object(stream, pos)
                    continue
                j = pos
                while j < n and stream[j] not in b" \t\r\n\x00\x0c/<>[]()%{}":
                    j += 1
                if j == pos:
                    pos += 1
                    continue
                if stream[pos:j] == b"ID":
                    pos = j
                    if pos < n:
                        if stream[pos:pos + 2] == b"\r\n":
                            pos += 2
                        elif stream[pos] in b" \t\r\n\x00\x0c":
                            pos += 1
                    break
                pos = j
            while pos + 2 <= n:
                if (
                    stream[pos:pos + 2] == b"EI"
                    and pos > 0
                    and stream[pos - 1] in b" \t\r\n\x00\x0c"
                    and (pos + 2 == n or stream[pos + 2] in b" \t\r\n\x00\x0c/<>[]()%{} ")
                ):
                    pos += 2
                    break
                pos += 1
            else:
                pos = n
            continue
        if re.fullmatch(r"[+-]?\d+", word):
            tokens.append(int(word))
        elif re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)", word):
            tokens.append(float(word))
        else:
            tokens.append(word)
    return tokens


def _cubic_bezier_flatten(p0: tuple[float, float], p1: tuple[float, float],
                          p2: tuple[float, float], p3: tuple[float, float],
                          tolerance_pt: float) -> list[tuple[float, float]]:
    """自适应离散三次贝塞尔曲线为折线点列（不含起点 `p0`）。"""
    dx, dy = p3[0] - p0[0], p3[1] - p0[1]
    chord = math.hypot(dx, dy)
    if chord < 1e-6 and math.hypot(p1[0] - p0[0], p1[1] - p0[1]) < 1e-6:
        return [p3]
    poly_len = (
        math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        + math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        + math.hypot(p3[0] - p2[0], p3[1] - p2[1])
    )
    # 贴弦直线检测
    if abs(poly_len - chord) <= max(1e-5, tolerance_pt * 0.05):
        return [p3]
    n = max(4, min(64, int(poly_len / max(0.25, tolerance_pt * 3.0)) + 2))
    pts: list[tuple[float, float]] = []
    for k in range(1, n + 1):
        t = k / n
        mt = 1.0 - t
        a = mt * mt * mt
        b = 3.0 * mt * mt * t
        c = 3.0 * mt * t * t
        d = t * t * t
        pts.append((
            a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
            a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1],
        ))
    return pts


def _mat_mul(m_cur: tuple[float, float, float, float, float, float],
             m_new: tuple[float, float, float, float, float, float]
             ) -> tuple[float, float, float, float, float, float]:
    """PDF `cm` 矩阵组合：点先乘 `m_new`，再乘 `m_cur`。"""
    a1, b1, c1, d1, e1, f1 = m_cur
    a2, b2, c2, d2, e2, f2 = m_new
    return (
        a2 * a1 + b2 * c1,
        a2 * b1 + b2 * d1,
        c2 * a1 + d2 * c1,
        c2 * b1 + d2 * d1,
        e2 * a1 + f2 * c1 + e1,
        e2 * b1 + f2 * d1 + f1,
    )


def _apply_ctm(p: tuple[float, float],
               m: tuple[float, float, float, float, float, float]
               ) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * p[0] + c * p[1] + e, b * p[0] + d * p[1] + f)


def _interpret_content_stream(
    pdf: _PurePdf,
    stream: bytes,
    resources: Optional[dict[str, Any]],
    init_ctm: tuple[float, float, float, float, float, float],
    tolerance_pt: float,
    depth: int,
    out: list[Stroke],
    has_text: list[bool],
    visiting: Optional[set[int]] = None,
) -> None:
    """解释单个 PDF 内容流（页内容或 Form XObject），收集路径为 pt 笔画。"""
    if len(out) >= _MAX_PDF_STROKES:
        return
    if visiting is None:
        visiting = set()
    tokens = _tokenize_content_stream(stream)
    stack: list[tuple[tuple[float, float, float, float, float, float], bool]] = []
    ctm = init_ctm
    fill_is_white = False

    # 当前正在构建的路径子路径列表：[(points, closed, is_rect)]
    subpaths: list[tuple[list[tuple[float, float]], bool, bool]] = []
    cur_pts: list[tuple[float, float]] = []
    cur_closed = False
    cur_is_rect = False
    in_text = False
    operands: list[Any] = []

    def _finish_cur() -> None:
        nonlocal cur_pts, cur_closed, cur_is_rect
        if len(cur_pts) >= 2:
            subpaths.append((cur_pts, cur_closed, cur_is_rect))
        cur_pts = []
        cur_closed = False
        cur_is_rect = False

    def _is_axis_aligned_rect(pts: list[tuple[float, float]]) -> bool:
        """判断闭环或未闭合 4/5 点路径是否构成轴对齐矩形（如 `m l l l h` 白底）。"""
        verts = list(pts)
        if len(verts) >= 2 and math.hypot(verts[0][0] - verts[-1][0], verts[0][1] - verts[-1][1]) < 1e-3:
            verts.pop()
        if len(verts) != 4:
            return False
        for i in range(4):
            a = verts[i]
            b = verts[(i + 1) % 4]
            dx = abs(b[0] - a[0])
            dy = abs(b[1] - a[1])
            if not (dx < 1e-3 or dy < 1e-3):
                return False
        return True

    def _emit_path(do_stroke: bool, do_fill: bool, close_first: bool) -> None:
        nonlocal subpaths, cur_pts, cur_closed, cur_is_rect
        _finish_cur()
        if close_first and subpaths:
            last_pts, _, is_r = subpaths[-1]
            subpaths[-1] = (last_pts, True, is_r)
        for pts, closed, is_rect in subpaths:
            # 跳过纯白背景填充且不描边的矩形（兼容 re 与 m l l l h 写法）
            if fill_is_white and do_fill and not do_stroke and (
                is_rect or (closed and _is_axis_aligned_rect(pts))
            ):
                continue
            wpts = [_apply_ctm(p, ctm) for p in pts]
            if len(wpts) >= 2:
                out.append(Stroke(wpts, closed, ROLE_STRUCTURE))
        subpaths = []
        cur_pts = []
        cur_closed = False
        cur_is_rect = False

    for tok in tokens:
        if not isinstance(tok, str) or isinstance(tok, _PdfName):
            operands.append(tok)
            continue

        op = tok
        # 文本状态标记（纯内置引擎不展开字体轮廓，记录给 warning）
        if op == "BT":
            in_text = True
            operands.clear()
            continue
        if op == "ET":
            in_text = False
            operands.clear()
            continue
        if in_text and op in ("Tj", "TJ", "'", '"'):
            has_text[0] = True
            operands.clear()
            continue

        if op == "q":
            stack.append((ctm, fill_is_white))
        elif op == "Q":
            if stack:
                ctm, fill_is_white = stack.pop()
        elif op == "cm" and len(operands) >= 6:
            m = tuple(float(x) for x in operands[-6:])
            ctm = _mat_mul(ctm, m)  # type: ignore[arg-type]
        elif op == "rg" and len(operands) >= 3:
            r, g, b = (float(x) for x in operands[-3:])
            fill_is_white = (r >= 0.99 and g >= 0.99 and b >= 0.99)
        elif op == "g" and len(operands) >= 1:
            fill_is_white = float(operands[-1]) >= 0.99
        elif op == "k" and len(operands) >= 4:
            c_, m_, y_, k_ = (float(x) for x in operands[-4:])
            fill_is_white = (c_ <= 0.01 and m_ <= 0.01 and y_ <= 0.01 and k_ <= 0.01)
        elif op == "RG" or op == "G" or op == "K":
            pass
        elif op == "m" and len(operands) >= 2:
            _finish_cur()
            cur_pts = [(float(operands[-2]), float(operands[-1]))]
        elif op == "l" and len(operands) >= 2:
            if not cur_pts:
                cur_pts = [(float(operands[-2]), float(operands[-1]))]
            else:
                cur_pts.append((float(operands[-2]), float(operands[-1])))
        elif op == "c" and len(operands) >= 6:
            if cur_pts:
                p0 = cur_pts[-1]
                p1 = (float(operands[-6]), float(operands[-5]))
                p2 = (float(operands[-4]), float(operands[-3]))
                p3 = (float(operands[-2]), float(operands[-1]))
                cur_pts.extend(_cubic_bezier_flatten(p0, p1, p2, p3, tolerance_pt))
        elif op == "v" and len(operands) >= 4:
            if cur_pts:
                p0 = cur_pts[-1]
                p2 = (float(operands[-4]), float(operands[-3]))
                p3 = (float(operands[-2]), float(operands[-1]))
                cur_pts.extend(_cubic_bezier_flatten(p0, p0, p2, p3, tolerance_pt))
        elif op == "y" and len(operands) >= 4:
            if cur_pts:
                p0 = cur_pts[-1]
                p1 = (float(operands[-4]), float(operands[-3]))
                p3 = (float(operands[-2]), float(operands[-1]))
                cur_pts.extend(_cubic_bezier_flatten(p0, p1, p3, p3, tolerance_pt))
        elif op == "re" and len(operands) >= 4:
            _finish_cur()
            rx, ry, rw, rh = (float(x) for x in operands[-4:])
            subpaths.append((
                [(rx, ry), (rx + rw, ry), (rx + rw, ry + rh), (rx, ry + rh)],
                True, True,
            ))
        elif op == "h":
            if cur_pts:
                cur_closed = True
                _finish_cur()
        elif op in ("S",):
            _emit_path(do_stroke=True, do_fill=False, close_first=False)
        elif op in ("s",):
            _emit_path(do_stroke=True, do_fill=False, close_first=True)
        elif op in ("f", "F", "f*"):
            _emit_path(do_stroke=False, do_fill=True, close_first=True)
        elif op in ("B", "B*"):
            _emit_path(do_stroke=True, do_fill=True, close_first=False)
        elif op in ("b", "b*"):
            _emit_path(do_stroke=True, do_fill=True, close_first=True)
        elif op == "n":
            subpaths = []
            cur_pts = []
            cur_closed = False
            cur_is_rect = False
        elif op == "Do" and operands and depth < _MAX_XOBJ_DEPTH and len(out) < _MAX_PDF_STROKES:
            xname = str(operands[-1])
            if isinstance(resources, dict):
                xobjs = pdf.resolve(resources.get("/XObject"))
                if isinstance(xobjs, dict):
                    raw_xobj = xobjs.get(xname)
                    xobj = pdf.resolve(raw_xobj)
                    if isinstance(xobj, _PdfStream) and str(xobj.header.get("/Subtype", "")) == "/Form":
                        xid = id(xobj)
                        if xid not in visiting:
                            fmat_raw = pdf.resolve(xobj.header.get("/Matrix"))
                            if isinstance(fmat_raw, list) and len(fmat_raw) >= 6:
                                fmat = tuple(float(pdf.resolve(v)) for v in fmat_raw[:6])
                                sub_ctm = _mat_mul(ctm, fmat)  # type: ignore[arg-type]
                            else:
                                sub_ctm = ctm
                            sub_res = pdf.resolve(xobj.header.get("/Resources")) or resources
                            visiting.add(xid)
                            try:
                                _interpret_content_stream(
                                    pdf, pdf.decode_stream(xobj), sub_res,
                                    sub_ctm, tolerance_pt, depth + 1, out, has_text,
                                    visiting=visiting,
                                )
                            finally:
                                visiting.discard(xid)
        operands.clear()


def _rotate_pt(x: float, y: float, rot: int) -> tuple[float, float]:
    """按 PDF 页面 `/Rotate`（顺时针角度）旋转点坐标。"""
    if rot == 90:
        return (y, -x)
    if rot == 180:
        return (-x, -y)
    if rot == 270:
        return (-y, x)
    return (x, y)


def _pack_page_xobjects_blob(pdf: _PurePdf, resources: Any) -> bytes:
    """将页面及嵌套 Form XObject 资源树打包为 Rust 原生解析器可读取的二进制表。"""
    if not isinstance(resources, dict):
        return b""

    defs: list[tuple[tuple[float, float, float, float, float, float], bytes, Optional[dict[str, int]]]] = []
    seen_key_to_idx: dict[tuple[Any, ...], int] = {}

    def _collect_map(res_dict: dict[str, Any], depth: int) -> dict[str, int]:
        if depth > _MAX_XOBJ_DEPTH or not isinstance(res_dict, dict):
            return {}
        xobjs = pdf.resolve(res_dict.get("/XObject"))
        if not isinstance(xobjs, dict):
            return {}
        name_map: dict[str, int] = {}
        for raw_name, raw_val in xobjs.items():
            key_ref = (
                ("ref", raw_val.num, raw_val.gen)
                if isinstance(raw_val, _PdfRef)
                else None
            )
            xobj = pdf.resolve(raw_val)
            if not isinstance(xobj, _PdfStream) or str(xobj.header.get("/Subtype", "")) != "/Form":
                continue
            dedup_key = key_ref if key_ref is not None else ("id", id(xobj))
            if dedup_key in seen_key_to_idx:
                name_map[str(raw_name)] = seen_key_to_idx[dedup_key]
                continue
            idx = len(defs)
            seen_key_to_idx[dedup_key] = idx
            defs.append(((1.0, 0.0, 0.0, 1.0, 0.0, 0.0), b"", None))
            fmat_raw = pdf.resolve(xobj.header.get("/Matrix"))
            if isinstance(fmat_raw, list) and len(fmat_raw) >= 6:
                fmat: tuple[float, float, float, float, float, float] = tuple(
                    float(pdf.resolve(v)) for v in fmat_raw[:6]
                )  # type: ignore[assignment]
            else:
                fmat = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
            sub_stream = pdf.decode_stream(xobj)
            sub_res = pdf.resolve(xobj.header.get("/Resources"))
            own_map: Optional[dict[str, int]] = None
            if isinstance(sub_res, dict):
                own_map = _collect_map(sub_res, depth + 1)
            defs[idx] = (fmat, sub_stream, own_map)
            name_map[str(raw_name)] = idx
        return name_map

    root_map = _collect_map(resources, 0)
    if not root_map and not defs:
        return b""

    buf = bytearray()
    buf.extend(struct.pack("<I", len(root_map)))
    for nm, xidx in root_map.items():
        nb = nm.encode("latin-1", "replace")
        buf.extend(struct.pack("<I", len(nb)))
        buf.extend(nb)
        buf.extend(struct.pack("<I", xidx))
    buf.extend(struct.pack("<I", len(defs)))
    for fmat, sbytes, own_map in defs:
        buf.extend(
            struct.pack(
                "<6dI",
                fmat[0], fmat[1], fmat[2], fmat[3], fmat[4], fmat[5],
                len(sbytes),
            )
        )
        buf.extend(sbytes)
        if own_map is None:
            buf.append(0)
        else:
            buf.append(1)
            buf.extend(struct.pack("<I", len(own_map)))
            for nm, xidx in own_map.items():
                nb = nm.encode("utf-8")
                buf.extend(struct.pack("<I", len(nb)))
                buf.extend(nb)
                buf.extend(struct.pack("<I", xidx))
    return bytes(buf)


def _import_via_builtin(
    pdf_path: Path,
    page_index: int,
    target_width_mm: Optional[float],
    tolerance: float,
    *,
    effective_text_mode: str = "outline",
    font_names: Optional[Sequence[str]] = None,
    manager: Optional[Any] = None,
    text_scale: float = 1.0,
    optimize: bool = True,
    reject_unsupported: bool = False,
) -> PDFImportResult:
    pdf = _PurePdf.from_file(pdf_path)
    if reject_unsupported and pdf.is_encrypted:
        raise _UnsupportedBuiltinPdfError("PDF 已加密")
    pages = pdf.pages()
    count = len(pages)
    if count <= 0:
        raise ValueError("PDF 中不包含任何页面")
    if page_index < 0 or page_index >= count:
        raise ValueError(f"PDF 页码超出范围：{page_index + 1}（共 {count} 页）")

    page = pages[page_index]
    rot = int(pdf.resolve(page.get("/Rotate")) or 0) % 360
    res = pdf.resolve(page.get("/Resources"))
    content = pdf.page_content_bytes(page)
    if reject_unsupported and pdf.has_unsupported_filter:
        raise _UnsupportedBuiltinPdfError("PDF 包含不支持的流滤镜")
    tol_pt = max(0.05, float(tolerance) / _PT_TO_MM)

    x0_b, y0_b, x1_b, y1_b = pdf.page_box_pt(page)
    page_w_pt = max(1.0, x1_b - x0_b)
    page_h_pt = max(1.0, y1_b - y0_b)
    if rot in (90, 270):
        page_w_pt, page_h_pt = page_h_pt, page_w_pt
    _ = page_w_pt

    if native_mod.is_available():
        xobj_blob = _pack_page_xobjects_blob(pdf, res)
        if reject_unsupported and pdf.has_unsupported_filter:
            raise _UnsupportedBuiltinPdfError("PDF XObject 包含不支持的流滤镜")
        native_out = native_mod.interpret_pdf_stream_native(
            content,
            xobj_blob,
            rotate_deg=rot,
            tolerance_pt=tol_pt,
            target_width_mm=target_width_mm,
            extra_bbox=None,
            optimize=optimize,
        )
        if native_out is not None:
            gfx_strokes, meta = native_out
            result = PDFImportResult(page_count=count, page_index=page_index, engine="builtin")
            has_text_flag = bool(meta.get("has_text", False))
            spans_native: list[PdfTextSpan] = []
            if effective_text_mode == "font" and manager is not None and has_text_flag:
                spans_native = extract_pdf_text_spans(pdf_path, page_index, force_builtin=True)
                if spans_native:
                    ex0 = min(x0_b + min(sp.x0, sp.x1) for sp in spans_native)
                    ex1 = max(x0_b + max(sp.x0, sp.x1) for sp in spans_native)
                    ey0 = min(y0_b + (page_h_pt - max(sp.y0, sp.y1)) for sp in spans_native)
                    ey1 = max(y0_b + (page_h_pt - min(sp.y0, sp.y1)) for sp in spans_native)
                    box_arr = meta.get("box_pt") or [0.0, 0.0, 0.0, 0.0]
                    bx0, by0, bx1, by1 = (
                        float(box_arr[0]), float(box_arr[1]),
                        float(box_arr[2]), float(box_arr[3]),
                    )
                    if (
                        not gfx_strokes
                        or ex0 < bx0 - 1e-6
                        or ey0 < by0 - 1e-6
                        or ex1 > bx1 + 1e-6
                        or ey1 > by1 + 1e-6
                    ):
                        rerun = native_mod.interpret_pdf_stream_native(
                            content,
                            xobj_blob,
                            rotate_deg=rot,
                            tolerance_pt=tol_pt,
                            target_width_mm=target_width_mm,
                            extra_bbox=(ex0, ey0, ex1, ey1),
                            optimize=optimize,
                        )
                        if rerun is not None:
                            gfx_strokes, meta = rerun
            if not (effective_text_mode == "font" and manager is not None):
                if has_text_flag and effective_text_mode != "none":
                    result.warnings.append(
                        "内置 PDF 解析器未展开嵌字文本轮廓；传入字体管理器可单线重排文字，"
                        "或安装 poppler (pdftocairo) 导入原始文字轮廓"
                    )
            if not gfx_strokes and not spans_native:
                result.warnings.append(
                    "PDF 该页未找到可绘制矢量路径（可能是纯扫描位图或需 pdftocairo 转换）"
                )
                return result
            result.raw_stroke_count = int(meta.get("raw_stroke_count", len(gfx_strokes)))
            text_strokes: list[Stroke] = []
            if spans_native and manager is not None:
                box_arr = meta.get("box_pt") or [0.0, 0.0, 0.0, 0.0]
                box_pt = BBox(
                    float(box_arr[0]), float(box_arr[1]),
                    float(box_arr[2]), float(box_arr[3]),
                )
                scale = float(meta.get("scale", _PT_TO_MM))
                shifted_spans = [
                    PdfTextSpan(
                        sp.text, sp.x0 + x0_b, sp.y0, sp.x1 + x0_b, sp.y1,
                        sp.font_size_pt, sp.angle_deg,
                    )
                    for sp in spans_native
                ]
                missing: set[str] = set()
                text_strokes = place_pdf_text_spans(
                    shifted_spans, box_pt, scale, manager,
                    font_names=font_names,
                    text_scale=text_scale,
                    pt_scale=1.0,
                    page_height_pt=y0_b + page_h_pt,
                    flip_y=False,
                    missing_out=missing,
                )
                result.text_count = len(spans_native)
                result.missing_chars = sorted(missing)
            result.strokes = gfx_strokes + text_strokes
            if text_strokes:
                nb = BBox.from_points(p for s in result.strokes for p in s.points)
                result.width = nb.width
                result.height = nb.height
            elif result.strokes:
                result.width = float(meta.get("width", 0.0))
                result.height = float(meta.get("height", 0.0))
            return result

    raw_pt: list[Stroke] = []
    has_text = [False]
    _interpret_content_stream(
        pdf,
        content,
        res if isinstance(res, dict) else None,
        (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
        tol_pt,
        0,
        raw_pt,
        has_text,
    )
    if reject_unsupported and pdf.has_unsupported_filter:
        raise _UnsupportedBuiltinPdfError("PDF 包含不支持的流滤镜")

    result = PDFImportResult(page_count=count, page_index=page_index, engine="builtin")

    if rot in (90, 180, 270) and raw_pt:
        raw_pt = [Stroke([_rotate_pt(x, y, rot) for x, y in s.points],
                         s.closed, ROLE_STRUCTURE)
                  for s in raw_pt]

    spans: list[PdfTextSpan] = []
    if effective_text_mode == "font" and manager is not None:
        spans = extract_pdf_text_spans(pdf_path, page_index, force_builtin=True)
    elif has_text[0] and effective_text_mode != "none":
        result.warnings.append(
            "内置 PDF 解析器未展开嵌字文本轮廓；传入字体管理器可单线重排文字，"
            "或安装 poppler (pdftocairo) 导入原始文字轮廓"
        )

    if not raw_pt and not spans:
        result.warnings.append(
            "PDF 该页未找到可绘制矢量路径（可能是纯扫描位图或需 pdftocairo 转换）"
        )
        return result

    # 对齐基准框：合并图形点与文字框（统一转换为页面 Y 向上 pt 坐标）
    x0_b, y0_b, x1_b, y1_b = pdf.page_box_pt(page)
    page_w_pt = max(1.0, x1_b - x0_b)
    page_h_pt = max(1.0, y1_b - y0_b)
    if rot in (90, 270):
        page_w_pt, page_h_pt = page_h_pt, page_w_pt
    _ = page_w_pt

    # 注意：raw_pt 未扣减 x0_b/y0_b（大多数 PDF 为 0），若有旋转其参考坐标系一致
    # 当有文字 spans 时，将 span 的页面 Y 向下坐标转换为与图形一致的 Y 向上 pt 坐标系
    box_pt = BBox.from_points(p for s in raw_pt for p in s.points)
    if spans:
        for sp in spans:
            box_pt.expand((x0_b + sp.x0, y0_b + (page_h_pt - sp.y1)))
            box_pt.expand((x0_b + sp.x1, y0_b + (page_h_pt - sp.y0)))

    if target_width_mm and target_width_mm > 0 and box_pt.width > 1e-9:
        scale = float(target_width_mm) / box_pt.width
    else:
        scale = _PT_TO_MM

    gfx_strokes: list[Stroke] = []
    for s in raw_pt:
        pts = [((x - box_pt.x0) * scale, (y - box_pt.y0) * scale)
               for x, y in s.points]
        gfx_strokes.append(Stroke(pts, s.closed, ROLE_STRUCTURE))

    result.raw_stroke_count = len(gfx_strokes)
    if optimize and gfx_strokes:
        gfx_strokes = optimize_pdf_strokes(gfx_strokes)

    text_strokes: list[Stroke] = []
    if spans and manager is not None:
        # 把 span 坐标偏移与 box_pt 原点对齐
        shifted_spans = [
            PdfTextSpan(
                sp.text, sp.x0 + x0_b, sp.y0, sp.x1 + x0_b, sp.y1,
                sp.font_size_pt, sp.angle_deg,
            )
            for sp in spans
        ]
        missing: set[str] = set()
        text_strokes = place_pdf_text_spans(
            shifted_spans, box_pt, scale, manager,
            font_names=font_names,
            text_scale=text_scale,
            pt_scale=1.0,
            page_height_pt=y0_b + page_h_pt,
            flip_y=False,
            missing_out=missing,
        )
        result.text_count = len(spans)
        result.missing_chars = sorted(missing)

    result.strokes = gfx_strokes + text_strokes
    if result.strokes:
        nb = BBox.from_points(p for s in result.strokes for p in s.points)
        result.width = nb.width
        result.height = nb.height
    return result


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def import_pdf(
    path: str | Path,
    page_index: int = 0,
    target_width_mm: Optional[float] = None,
    tolerance: float = 0.1,
    engine: str = "auto",
    text_mode: str = "auto",
    font_names: Optional[Sequence[str]] = None,
    manager: Optional[Any] = None,
    text_scale: float = 1.0,
    optimize: bool = True,
) -> PDFImportResult:
    """导入 PDF 指定页（0-based）的矢量图形与文档文字为笔画（mm，Y 向上）。

    参数：
        engine: ``"auto"``（优先 ``pdftocairo``，不可用或失败时回退内置解析）、
            ``"pdftocairo"``、``"builtin"``。
        text_mode: ``"auto"``（传入 ``manager`` 时自动单线字体重排，否则保留轮廓）、
            ``"font"``（提取文档文字并用本软件单线字体重排，保持排版与角度）、
            ``"outline"``（保留 PDF 原始文字轮廓）、``"none"``（忽略文字仅图形）。
        font_names / manager / text_scale: 单线字体重排用的字体链、字体管理器与字号缩放。
        optimize: 为 True 时执行退化清理、三角网格外轮廓提取与共线线段去重合并。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到 PDF 文件：{p}")
    if engine not in ("auto", "pdftocairo", "builtin"):
        raise ValueError(f"不支持的 PDF 解析引擎：{engine}")
    if text_mode not in ("auto", "font", "outline", "none"):
        raise ValueError(f"不支持的 PDF 文字模式：{text_mode}")

    info = pdf_info(p)
    page_count = int(info["page_count"])
    if page_index < 0 or page_index >= page_count:
        raise ValueError(f"PDF 页码超出范围：{page_index + 1}（共 {page_count} 页）")

    eff_mode = ("font" if manager is not None else "outline") if text_mode == "auto" else text_mode

    if engine == "builtin":
        if eff_mode == "outline" and manager is not None:
            eff_mode = "font"
        return _import_via_builtin(
            p, page_index, target_width_mm, tolerance,
            effective_text_mode=eff_mode, font_names=font_names,
            manager=manager, text_scale=text_scale, optimize=optimize,
        )

    cairo = find_pdftocairo()
    if engine == "auto" and native_mod.is_available() and not (eff_mode == "outline" and cairo):
        b_mode = "font" if (eff_mode == "outline" and not cairo and manager is not None) else eff_mode
        try:
            res = _import_via_builtin(
                p, page_index, target_width_mm, tolerance,
                effective_text_mode=b_mode, font_names=font_names,
                manager=manager, text_scale=text_scale, optimize=optimize,
                reject_unsupported=bool(cairo),
            )
            need_outline_fallback = (
                eff_mode == "outline"
                and any("未展开嵌字文本轮廓" in w for w in res.warnings)
            )
            empty_res = (not res.strokes and res.text_count == 0)
            if not need_outline_fallback and not empty_res:
                return res
            if not cairo:
                return res
        except Exception:
            if not cairo:
                raise

    if cairo:
        try:
            return _import_via_pdftocairo(
                p, page_index, target_width_mm, tolerance, page_count,
                effective_text_mode=eff_mode, font_names=font_names,
                manager=manager, text_scale=text_scale, optimize=optimize,
            )
        except Exception as exc:
            if engine == "pdftocairo":
                raise ValueError(f"pdftocairo 解析 PDF 失败：{exc}") from exc
            b_mode = "font" if (eff_mode == "outline" and manager is not None) else eff_mode
            res = _import_via_builtin(
                p, page_index, target_width_mm, tolerance,
                effective_text_mode=b_mode, font_names=font_names,
                manager=manager, text_scale=text_scale, optimize=optimize,
            )
            res.warnings.insert(0, f"pdftocairo 转换失败，已回退内置解析：{exc}")
            return res

    if engine == "pdftocairo":
        raise RuntimeError("系统未安装 pdftocairo（poppler），无法使用指定引擎")
    b_mode = "font" if (eff_mode == "outline" and manager is not None) else eff_mode
    return _import_via_builtin(
        p, page_index, target_width_mm, tolerance,
        effective_text_mode=b_mode, font_names=font_names,
        manager=manager, text_scale=text_scale, optimize=optimize,
    )
