"""CAD DXF 矢量图导入。

纯 Python 实现的 2D ASCII DXF 解析器（零新增强制外部依赖；遇到二进制 DXF 时
若环境安装了 ``ezdxf`` 会自动尝试兜底，否则给出可读提示）。

支持实体与特性：
    * ``HEADER`` 单位检测（``$INSUNITS`` / ``$MEASUREMENT``）与手工单位覆写
    * ``TABLES`` → ``LAYER`` 图层状态识别（自动跳过关闭/冻结图层）与按图层过滤
    * ``LINE`` / ``LWPOLYLINE``（含 ``bulge`` 圆弧凸度） / ``POLYLINE`` + ``VERTEX``
    * ``CIRCLE`` / ``ARC`` / ``ELLIPSE`` / ``SPLINE``（B-Spline / NURBS 精确求值）
    * ``SOLID`` / ``TRACE`` / ``3DFACE``（含 ``SOLID``/``TRACE`` Z 字顶点顺序修正）
    * ``INSERT`` + ``BLOCK``（块递归展开、阵列、旋转、缩放、基点偏移）
    * OCS 挤出向量 ``(0, 0, -1)`` 镜像处理与 UTF-8 / GBK (GB18030) 中文图层容错

坐标：DXF 为 **Y 向上**（与项目内部一致），导入后将图形包围盒左下角平移到原点 ``(0, 0)``，
并按 ``ROLE_STRUCTURE`` 打标以保留几何精度。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from .. import _native as native_mod
from ..core.geometry import BBox
from ..core.strokes import ROLE_STRUCTURE, Stroke

# 常用长度单位 → mm
DXF_UNIT_TO_MM: dict[str, float] = {
    "mm": 1.0,
    "cm": 10.0,
    "m": 1000.0,
    "in": 25.4,
    "ft": 304.8,
    "pt": 25.4 / 72.0,
}

# AutoCAD $INSUNITS 组码 70 枚举 → (单位名, 换算 mm 系数)
_INSUNITS_MAP: dict[int, tuple[str, float]] = {
    0: ("unitless", 1.0),
    1: ("in", 25.4),
    2: ("ft", 304.8),
    3: ("mi", 1_609_344.0),
    4: ("mm", 1.0),
    5: ("cm", 10.0),
    6: ("m", 1000.0),
    7: ("km", 1_000_000.0),
    8: ("uin", 25.4e-6),
    9: ("mil", 25.4e-3),
    10: ("yd", 914.4),
    11: ("A", 1e-7),
    12: ("nm", 1e-6),
    13: ("um", 1e-3),
    14: ("dm", 100.0),
    15: ("dam", 10_000.0),
    16: ("hm", 100_000.0),
    17: ("Gm", 1e12),
    18: ("au", 1.495978707e14),
    19: ("ly", 9.4607304725808e18),
    20: ("pc", 3.085677581491367e19),
}

_DRAWABLE_TYPES = frozenset({
    "LINE", "LWPOLYLINE", "POLYLINE", "CIRCLE", "ARC",
    "ELLIPSE", "SPLINE", "SOLID", "TRACE", "3DFACE", "INSERT",
})

_MAX_INSERT_DEPTH = 16
_MAX_DXF_STROKES = 200_000


@dataclass
class DXFImportResult:
    """DXF 矢量导入结果。"""

    strokes: list[Stroke] = field(default_factory=list)
    width: float = 0.0
    height: float = 0.0
    layers: list[str] = field(default_factory=list)
    unit_name: str = "mm"
    unit_scale: float = 1.0
    warnings: list[str] = field(default_factory=list)

    def bbox(self) -> BBox:
        return BBox.from_points(p for s in self.strokes for p in s.points)


def dxf_available() -> bool:
    """纯 Python DXF 解析器始终可用。"""
    return True


def _decode_dxf_bytes(raw: bytes) -> str:
    """兼容 UTF-8 BOM、UTF-8、GB18030 与 CP1252 解码 ASCII DXF。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _tokenize_pairs(text: str) -> list[tuple[int, str]]:
    """把 ASCII DXF 文本切成 `(组码, 值字符串)` 序列。"""
    lines = text.splitlines()
    pairs: list[tuple[int, str]] = []
    n = len(lines)
    i = 0
    while i + 1 < n:
        code_str = lines[i].strip()
        val_str = lines[i + 1].rstrip("\r\n")
        i += 2
        if not code_str:
            continue
        try:
            code = int(code_str)
        except ValueError as exc:
            raise ValueError(f"DXF 格式错误（非整型组码 {code_str!r}）") from exc
        pairs.append((code, val_str.strip() if code != 1 and code != 2 else val_str.strip()))
    return pairs


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


@dataclass
class _LayerInfo:
    name: str
    frozen: bool = False
    off: bool = False


@dataclass
class _DxfEntity:
    etype: str
    pairs: list[tuple[int, str]]
    sub_entities: list["_DxfEntity"] = field(default_factory=list)
    layer: str = "0"
    space: int = 0

    def first(self, code: int, default: Any = None) -> Any:
        for c, v in self.pairs:
            if c == code:
                return v
        return default

    def all(self, code: int) -> list[str]:
        return [v for c, v in self.pairs if c == code]


@dataclass
class _BlockDef:
    name: str
    base_x: float = 0.0
    base_y: float = 0.0
    entities: list[_DxfEntity] = field(default_factory=list)


@dataclass
class _ParsedDxf:
    unit_name: str = "mm"
    unit_scale: float = 1.0
    layers_meta: dict[str, _LayerInfo] = field(default_factory=dict)
    blocks: dict[str, _BlockDef] = field(default_factory=dict)
    entities: list[_DxfEntity] = field(default_factory=list)


def _read_entities_stream(pairs: list[tuple[int, str]], start: int,
                          stop_values: tuple[str, ...]) -> tuple[list[_DxfEntity], int]:
    """从 `start` 起读取一组实体（含 `POLYLINE` 的 `VERTEX ... SEQEND`），遇 `stop_values` 停。"""
    entities: list[_DxfEntity] = []
    n = len(pairs)
    i = start
    cur_type: Optional[str] = None
    cur_pairs: list[tuple[int, str]] = []
    cur_polyline: Optional[_DxfEntity] = None

    def _flush() -> None:
        nonlocal cur_type, cur_pairs, cur_polyline
        if cur_type is None:
            return
        layer = "0"
        space = 0
        for c, v in cur_pairs:
            if c == 8 and v:
                layer = v
            elif c == 67:
                space = _to_int(v, 0)
        ent = _DxfEntity(etype=cur_type, pairs=cur_pairs, layer=layer, space=space)
        if cur_polyline is not None:
            if cur_type == "VERTEX":
                cur_polyline.sub_entities.append(ent)
            elif cur_type == "SEQEND":
                entities.append(cur_polyline)
                cur_polyline = None
            else:
                # 兼容异常缺少 SEQEND 的情况：先提交多段线再按常规实体处理
                entities.append(cur_polyline)
                cur_polyline = None
                entities.append(ent)
        elif cur_type == "POLYLINE":
            cur_polyline = ent
        else:
            entities.append(ent)
        cur_type = None
        cur_pairs = []

    while i < n:
        code, val = pairs[i]
        if code == 0:
            _flush()
            uval = val.upper()
            if uval in stop_values:
                if cur_polyline is not None:
                    entities.append(cur_polyline)
                    cur_polyline = None
                return entities, i
            cur_type = uval
            cur_pairs = []
        else:
            if cur_type is not None:
                cur_pairs.append((code, val))
        i += 1

    _flush()
    if cur_polyline is not None:
        entities.append(cur_polyline)
    return entities, i


def _parse_dxf_pairs(pairs: list[tuple[int, str]]) -> _ParsedDxf:
    """解析成对 DXF 组码，得到 HEADER/TABLES/BLOCKS/ENTITIES 结构。"""
    doc = _ParsedDxf()
    insunits: Optional[int] = None
    measurement: Optional[int] = None

    n = len(pairs)
    i = 0
    while i < n:
        code, val = pairs[i]
        if code == 0 and val.upper() == "SECTION":
            i += 1
            if i >= n:
                break
            sec_code, sec_name = pairs[i]
            sec = sec_name.upper() if sec_code == 2 else ""
            i += 1
            if sec == "HEADER":
                cur_var = ""
                while i < n:
                    c, v = pairs[i]
                    if c == 0 and v.upper() == "ENDSEC":
                        i += 1
                        break
                    if c == 9:
                        cur_var = v.upper()
                    elif cur_var == "$INSUNITS" and c == 70:
                        insunits = _to_int(v, 0)
                    elif cur_var == "$MEASUREMENT" and c == 70:
                        measurement = _to_int(v, 1)
                    i += 1
            elif sec == "TABLES":
                in_layer_table = False
                in_layer_entry = False
                l_name = ""
                l_flags = 0
                l_color = 7
                while i < n:
                    c, v = pairs[i]
                    if c == 0 and v.upper() == "ENDSEC":
                        if in_layer_entry and l_name:
                            doc.layers_meta[l_name.casefold()] = _LayerInfo(
                                name=l_name,
                                frozen=bool(l_flags & 1),
                                off=(l_color < 0),
                            )
                        i += 1
                        break
                    if c == 0:
                        uv = v.upper()
                        if in_layer_entry and l_name:
                            doc.layers_meta[l_name.casefold()] = _LayerInfo(
                                name=l_name,
                                frozen=bool(l_flags & 1),
                                off=(l_color < 0),
                            )
                        in_layer_entry = False
                        if uv == "TABLE":
                            in_layer_table = False
                        elif uv == "ENDTAB":
                            in_layer_table = False
                        elif uv == "LAYER" and in_layer_table:
                            in_layer_entry = True
                            l_name, l_flags, l_color = "", 0, 7
                    elif c == 2 and not in_layer_entry and v.upper() == "LAYER":
                        in_layer_table = True
                    elif in_layer_entry:
                        if c == 2:
                            l_name = v
                        elif c == 70:
                            l_flags = _to_int(v, 0)
                        elif c == 62:
                            l_color = _to_int(v, 7)
                    i += 1
            elif sec == "BLOCKS":
                while i < n:
                    c, v = pairs[i]
                    if c == 0 and v.upper() == "ENDSEC":
                        i += 1
                        break
                    if c == 0 and v.upper() == "BLOCK":
                        i += 1
                        bname = ""
                        bx, by = 0.0, 0.0
                        while i < n:
                            bc, bv = pairs[i]
                            if bc == 0:
                                break
                            if bc == 2:
                                bname = bv
                            elif bc == 3 and not bname:
                                bname = bv
                            elif bc == 10:
                                bx = _to_float(bv)
                            elif bc == 20:
                                by = _to_float(bv)
                            i += 1
                        ents, i = _read_entities_stream(pairs, i, ("ENDBLK", "ENDSEC"))
                        if bname:
                            doc.blocks[bname] = _BlockDef(
                                name=bname, base_x=bx, base_y=by, entities=ents
                            )
                        if i < n and pairs[i][1].upper() == "ENDBLK":
                            # 跳过 ENDBLK 自带组码直到下一个 0
                            i += 1
                            while i < n and pairs[i][0] != 0:
                                i += 1
                        continue
                    i += 1
            elif sec == "ENTITIES":
                ents, i = _read_entities_stream(pairs, i, ("ENDSEC",))
                doc.entities.extend(ents)
                if i < n and pairs[i][1].upper() == "ENDSEC":
                    i += 1
            else:
                while i < n:
                    c, v = pairs[i]
                    i += 1
                    if c == 0 and v.upper() == "ENDSEC":
                        break
        else:
            i += 1

    # 决定单位与换算系数
    if insunits is not None:
        if insunits == 0 and measurement == 0:
            doc.unit_name, doc.unit_scale = "in", 25.4
        else:
            doc.unit_name, doc.unit_scale = _INSUNITS_MAP.get(insunits, ("mm", 1.0))
    elif measurement == 0:
        doc.unit_name, doc.unit_scale = "in", 25.4
    else:
        doc.unit_name, doc.unit_scale = "mm", 1.0

    return doc


# ---------------------------------------------------------------------------
# 几何图元离散
# ---------------------------------------------------------------------------

def _arc_segments_count(radius: float, sweep_rad: float, tolerance: float) -> int:
    """按圆弧弦高容差计算离散分段数（自动夹紧在合理范围）。"""
    tol = max(1e-3, float(tolerance))
    r = max(1e-6, abs(float(radius)))
    if r <= tol:
        max_step = math.pi / 6.0
    else:
        cos_v = max(-1.0, min(1.0, 1.0 - tol / r))
        max_step = max(2.0 * math.acos(cos_v), math.pi / 256.0)
    n = int(math.ceil(abs(sweep_rad) / max_step))
    min_n = max(6, int(math.ceil(abs(sweep_rad) / (math.pi / 12.0))))
    return max(min_n, min(512, n))


def _bulge_arc_points(p0: tuple[float, float], p1: tuple[float, float],
                      bulge: float, tolerance: float) -> list[tuple[float, float]]:
    """把多段线顶点间带 ``bulge`` 的圆弧展开为中间点到终点 ``p1`` 的点列。"""
    if abs(bulge) < 1e-9:
        return [p1]
    x0, y0 = p0
    x1, y1 = p1
    dx, dy = x1 - x0, y1 - y0
    chord = math.hypot(dx, dy)
    if chord < 1e-9:
        return [p1]
    theta = 4.0 * math.atan(bulge)
    sin_half = math.sin(abs(theta) / 2.0)
    if sin_half < 1e-9:
        return [p1]
    radius = (chord / 2.0) / sin_half
    # 弦中点到圆心距离（按 bulge 符号决定左右偏置）
    cot_half = math.cos(theta / 2.0) / math.sin(theta / 2.0)
    mx, my = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    cx = mx - dy * 0.5 * cot_half
    cy = my + dx * 0.5 * cot_half
    start_ang = math.atan2(y0 - cy, x0 - cx)
    steps = _arc_segments_count(radius, theta, tolerance)
    pts: list[tuple[float, float]] = []
    for k in range(1, steps):
        ang = start_ang + theta * (k / steps)
        pts.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
    pts.append(p1)
    return pts


def _expand_poly_with_bulge(verts: list[tuple[float, float, float]],
                            closed: bool, tolerance: float) -> list[tuple[float, float]]:
    """将带 ``(x, y, bulge)`` 的顶点序列展开成折线点列。"""
    if len(verts) < 2:
        return [(v[0], v[1]) for v in verts]
    pts: list[tuple[float, float]] = [(verts[0][0], verts[0][1])]
    n = len(verts)
    for i in range(n - 1):
        p0 = (verts[i][0], verts[i][1])
        p1 = (verts[i + 1][0], verts[i + 1][1])
        pts.extend(_bulge_arc_points(p0, p1, verts[i][2], tolerance))
    if closed and abs(verts[-1][2]) >= 1e-9:
        p0 = (verts[-1][0], verts[-1][1])
        p1 = (verts[0][0], verts[0][1])
        arc_pts = _bulge_arc_points(p0, p1, verts[-1][2], tolerance)
        # 末点回到首点时去掉重复的终点，交由 Stroke.closed=True 闭合
        if len(arc_pts) > 1:
            pts.extend(arc_pts[:-1])
    return pts


def _eval_bspline(degree: int, knots: list[float],
                  ctrl_pts: list[tuple[float, float]],
                  weights: list[float],
                  closed: bool,
                  tolerance: float) -> list[tuple[float, float]]:
    """使用 Cox-de Boor 算法对 B-Spline / NURBS 曲线采样求值。"""
    m = len(ctrl_pts)
    if m < 2:
        return list(ctrl_pts)
    p = max(1, min(degree, m - 1))

    if closed and (len(knots) < m + p + 1):
        # 闭合样条补充环绕控制点与均匀节点向量
        wrap_pts = list(ctrl_pts) + ctrl_pts[:p]
        wrap_w = (list(weights) + weights[:p]) if len(weights) == m else [1.0] * len(wrap_pts)
        n_ctrl = len(wrap_pts)
        knots_u = [float(i) for i in range(n_ctrl + p + 1)]
        t_min, t_max = knots_u[p], knots_u[n_ctrl]
        ctrl_pts_use = wrap_pts
        weights_use = wrap_w
    else:
        ctrl_pts_use = list(ctrl_pts)
        n_ctrl = len(ctrl_pts_use)
        weights_use = list(weights) if len(weights) == n_ctrl else [1.0] * n_ctrl
        if len(knots) == n_ctrl + p + 1:
            knots_u = list(knots)
        else:
            # 自动生成 clamped 均匀节点向量
            interior = n_ctrl - p - 1
            knots_u = ([0.0] * (p + 1)
                       + [float(i + 1) for i in range(max(0, interior))]
                       + [float(max(1, interior + 1))] * (p + 1))
        t_min, t_max = knots_u[p], knots_u[n_ctrl]

    if t_max <= t_min + 1e-12:
        return list(ctrl_pts)

    # 估计控制多边形总长以确定采样点数
    poly_len = sum(
        math.hypot(ctrl_pts_use[i + 1][0] - ctrl_pts_use[i][0],
                   ctrl_pts_use[i + 1][1] - ctrl_pts_use[i][1])
        for i in range(len(ctrl_pts_use) - 1)
    )
    samples = max(24, min(512, int(poly_len / max(0.05, tolerance * 2.0)) + 16))

    def _basis_point(t: float) -> tuple[float, float]:
        # 对 clamped 末尾直接返回最后控制点防止区间左闭右开丢失末端
        if t >= t_max - 1e-12:
            if closed:
                pass
            else:
                return ctrl_pts_use[-1]
        # 找到满足 knots_u[k] <= t < knots_u[k+1] 的区间下标 k
        k = p
        for idx in range(p, n_ctrl):
            if knots_u[idx] <= t < knots_u[idx + 1]:
                k = idx
                break
        else:
            k = n_ctrl - 1

        # 递推计算非零基函数 N_{i,p}(t)
        basis = [0.0] * (p + 1)
        basis[0] = 1.0
        for d in range(1, p + 1):
            saved = 0.0
            for r in range(d):
                left_k = knots_u[k - d + 1 + r]
                right_k = knots_u[k + 1 + r]
                denom = right_k - left_k
                if abs(denom) < 1e-15:
                    basis[r] = saved
                    saved = 0.0
                    continue
                temp = basis[r] / denom
                basis[r] = saved + (right_k - t) * temp
                saved = (t - left_k) * temp
            basis[d] = saved

        wx = wy = wsum = 0.0
        for r in range(p + 1):
            ci = k - p + r
            if 0 <= ci < n_ctrl:
                bw = basis[r] * weights_use[ci]
                wx += bw * ctrl_pts_use[ci][0]
                wy += bw * ctrl_pts_use[ci][1]
                wsum += bw
        if abs(wsum) < 1e-15:
            return ctrl_pts_use[min(k, n_ctrl - 1)]
        return (wx / wsum, wy / wsum)

    return [_basis_point(t_min + (t_max - t_min) * (i / samples))
            for i in range(samples + 1)]


def _apply_ocs_mirror(pts: list[tuple[float, float]], ez: float) -> list[tuple[float, float]]:
    """当 DXF 实体挤出向量 `(230)` 为负（常见 `(0, 0, -1)` 镜像块）时将 OCS 点翻转到 WCS。"""
    if ez < 0.0:
        return [(-x, y) for x, y in pts]
    return pts


def _entity_to_local_strokes(ent: _DxfEntity, tolerance: float,
                             warnings: list[str], text_counter: list[int]
                             ) -> list[Stroke]:
    """把单个基础 DXF 实体转为局部坐标 `Stroke` 列表（未施加 INSERT 变换）。"""
    t = ent.etype
    if t in ("TEXT", "MTEXT"):
        text_counter[0] += 1
        return []

    if t == "LINE":
        x0 = _to_float(ent.first(10, 0.0))
        y0 = _to_float(ent.first(20, 0.0))
        x1 = _to_float(ent.first(11, 0.0))
        y1 = _to_float(ent.first(21, 0.0))
        return [Stroke([(x0, y0), (x1, y1)], False)]

    if t == "LWPOLYLINE":
        flags = _to_int(ent.first(70, 0))
        closed = bool(flags & 1)
        ez = _to_float(ent.first(230, 1.0), 1.0)
        verts: list[tuple[float, float, float]] = []
        cur_x: Optional[float] = None
        cur_y: Optional[float] = None
        cur_b = 0.0
        for code, val in ent.pairs:
            if code == 10:
                if cur_x is not None and cur_y is not None:
                    verts.append((cur_x, cur_y, cur_b))
                cur_x = _to_float(val)
                cur_y = 0.0
                cur_b = 0.0
            elif code == 20 and cur_x is not None:
                cur_y = _to_float(val)
            elif code == 42 and cur_x is not None:
                cur_b = _to_float(val)
        if cur_x is not None and cur_y is not None:
            verts.append((cur_x, cur_y, cur_b))
        pts = _expand_poly_with_bulge(verts, closed, tolerance)
        pts = _apply_ocs_mirror(pts, ez)
        return [Stroke(pts, closed)] if len(pts) >= 2 else []

    if t == "POLYLINE":
        flags = _to_int(ent.first(70, 0))
        # 跳过 3D 多面网格 / 多边形网格
        if flags & (16 | 64):
            return []
        closed = bool(flags & 1)
        ez = _to_float(ent.first(230, 1.0), 1.0)
        verts = []
        for sub in ent.sub_entities:
            vflags = _to_int(sub.first(70, 0))
            if vflags & 128:  # 网格索引顶点跳过
                continue
            vx = _to_float(sub.first(10, 0.0))
            vy = _to_float(sub.first(20, 0.0))
            vb = _to_float(sub.first(42, 0.0))
            verts.append((vx, vy, vb))
        pts = _expand_poly_with_bulge(verts, closed, tolerance)
        pts = _apply_ocs_mirror(pts, ez)
        return [Stroke(pts, closed)] if len(pts) >= 2 else []

    if t == "CIRCLE":
        cx = _to_float(ent.first(10, 0.0))
        cy = _to_float(ent.first(20, 0.0))
        r = abs(_to_float(ent.first(40, 0.0)))
        ez = _to_float(ent.first(230, 1.0), 1.0)
        if r <= 1e-9:
            return []
        steps = max(24, _arc_segments_count(r, 2.0 * math.pi, tolerance))
        pts = [
            (cx + r * math.cos(2.0 * math.pi * k / steps),
             cy + r * math.sin(2.0 * math.pi * k / steps))
            for k in range(steps)
        ]
        pts = _apply_ocs_mirror(pts, ez)
        return [Stroke(pts, True)]

    if t == "ARC":
        cx = _to_float(ent.first(10, 0.0))
        cy = _to_float(ent.first(20, 0.0))
        r = abs(_to_float(ent.first(40, 0.0)))
        a0 = _to_float(ent.first(50, 0.0))
        a1 = _to_float(ent.first(51, 360.0))
        ez = _to_float(ent.first(230, 1.0), 1.0)
        if r <= 1e-9:
            return []
        if a1 <= a0:
            a1 += 360.0
        sweep = math.radians(a1 - a0)
        start = math.radians(a0)
        steps = _arc_segments_count(r, sweep, tolerance)
        pts = [
            (cx + r * math.cos(start + sweep * k / steps),
             cy + r * math.sin(start + sweep * k / steps))
            for k in range(steps + 1)
        ]
        pts = _apply_ocs_mirror(pts, ez)
        return [Stroke(pts, False)]

    if t == "ELLIPSE":
        cx = _to_float(ent.first(10, 0.0))
        cy = _to_float(ent.first(20, 0.0))
        mx = _to_float(ent.first(11, 1.0))
        my = _to_float(ent.first(21, 0.0))
        ratio = abs(_to_float(ent.first(40, 1.0)))
        u0 = _to_float(ent.first(41, 0.0))
        u1 = _to_float(ent.first(42, 2.0 * math.pi))
        ez = _to_float(ent.first(230, 1.0), 1.0)
        major = math.hypot(mx, my)
        if major <= 1e-9:
            return []
        minor = major * ratio
        # 长轴方向为单位正交基 u=(mx, my), v=(-my*ratio, mx*ratio)
        vx, vy = -my * ratio, mx * ratio
        if u1 <= u0:
            u1 += 2.0 * math.pi
        sweep = u1 - u0
        full = abs(sweep - 2.0 * math.pi) < 1e-4
        steps = max(24 if full else 8,
                    _arc_segments_count(max(major, minor), sweep, tolerance))
        pts = []
        end_k = steps if full else steps + 1
        for k in range(end_k):
            u = u0 + sweep * (k / steps)
            cu, su = math.cos(u), math.sin(u)
            pts.append((cx + mx * cu + vx * su, cy + my * cu + vy * su))
        pts = _apply_ocs_mirror(pts, ez)
        return [Stroke(pts, full)]

    if t == "SPLINE":
        flags = _to_int(ent.first(70, 0))
        closed = bool(flags & 1)
        degree = _to_int(ent.first(71, 3), 3)
        knots = [_to_float(v) for v in ent.all(40)]
        weights = [_to_float(v, 1.0) for v in ent.all(41)]

        ctrl_pts: list[tuple[float, float]] = []
        fit_pts: list[tuple[float, float]] = []
        cx = cy = fx = fy = None
        for code, val in ent.pairs:
            if code == 10:
                if cx is not None:
                    ctrl_pts.append((cx, cy if cy is not None else 0.0))
                cx, cy = _to_float(val), 0.0
            elif code == 20 and cx is not None:
                cy = _to_float(val)
            elif code == 11:
                if fx is not None:
                    fit_pts.append((fx, fy if fy is not None else 0.0))
                fx, fy = _to_float(val), 0.0
            elif code == 21 and fx is not None:
                fy = _to_float(val)
        if cx is not None:
            ctrl_pts.append((cx, cy if cy is not None else 0.0))
        if fx is not None:
            fit_pts.append((fx, fy if fy is not None else 0.0))

        if len(ctrl_pts) >= 2:
            pts = _eval_bspline(degree, knots, ctrl_pts, weights, closed, tolerance)
            if closed and len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-6:
                pts = pts[:-1]
            return [Stroke(pts, closed)] if len(pts) >= 2 else []
        if len(fit_pts) >= 2:
            return [Stroke(fit_pts, closed)]
        return []

    if t in ("SOLID", "TRACE", "3DFACE"):
        # 读取最多 4 个顶点 (10/20, 11/21, 12/22, 13/23)
        raw_corners: list[tuple[float, float]] = []
        for idx in range(4):
            xs = ent.first(10 + idx)
            ys = ent.first(20 + idx)
            if xs is not None and ys is not None:
                raw_corners.append((_to_float(xs), _to_float(ys)))
        if len(raw_corners) < 3:
            return []
        if len(raw_corners) == 4:
            p0, p1, p2, p3 = raw_corners
            if p2 == p3:
                poly = [p0, p1, p2]
            elif t in ("SOLID", "TRACE"):
                # DXF SOLID/TRACE 为 Z 字序顶点，须重排 2,3 避免交叉领结形状
                poly = [p0, p1, p3, p2]
            else:
                poly = [p0, p1, p2, p3]
        else:
            poly = raw_corners
        return [Stroke(poly, True)]

    return []


def _transform_point(x: float, y: float, mat: tuple[float, float, float, float, float, float]
                     ) -> tuple[float, float]:
    a, b, c, d, e, f = mat
    return (a * x + c * y + e, b * x + d * y + f)


def _compose_mat(m1: tuple[float, float, float, float, float, float],
                 m2: tuple[float, float, float, float, float, float]
                 ) -> tuple[float, float, float, float, float, float]:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _insert_matrix(ent: _DxfEntity, blk: _BlockDef, col: int, row: int
                   ) -> tuple[float, float, float, float, float, float]:
    """构造单次 INSERT 实例（含行列阵列偏移与块基点减除）的仿射矩阵。"""
    ix = _to_float(ent.first(10, 0.0))
    iy = _to_float(ent.first(20, 0.0))
    sx = _to_float(ent.first(41, 1.0), 1.0)
    sy = _to_float(ent.first(42, 1.0), 1.0)
    ang = math.radians(_to_float(ent.first(50, 0.0), 0.0))
    col_spacing = _to_float(ent.first(44, 0.0), 0.0)
    row_spacing = _to_float(ent.first(45, 0.0), 0.0)
    # 阵列偏移在块坐标系内再旋转至插入方向
    ox, oy = col * col_spacing, row * row_spacing
    cos_a, sin_a = math.cos(ang), math.sin(ang)
    tx = ix + ox * cos_a - oy * sin_a
    ty = iy + ox * sin_a + oy * cos_a
    # 先平移 (-base_x, -base_y)，再缩放，再旋转，再平移到 (tx, ty)
    a = sx * cos_a
    b = sx * sin_a
    c = -sy * sin_a
    d = sy * cos_a
    e = tx - a * blk.base_x - c * blk.base_y
    f = ty - b * blk.base_x - d * blk.base_y
    return (a, b, c, d, e, f)


def _collect_entities_strokes(
    doc: _ParsedDxf,
    entities: Iterable[_DxfEntity],
    mat: tuple[float, float, float, float, float, float],
    tolerance: float,
    want_layers: Optional[set[str]],
    parent_layer: Optional[str],
    depth: int,
    out: list[Stroke],
    seen_layers: list[str],
    seen_layer_keys: set[str],
    warnings: list[str],
    text_counter: list[int],
    visiting: Optional[set[str]] = None,
) -> None:
    """递归收集实体列表里的笔画，支持图层过滤与 INSERT 块嵌套展开。"""
    if visiting is None:
        visiting = set()
    for ent in entities:
        if len(out) >= _MAX_DXF_STROKES:
            warnings.append(f"DXF 笔画总数已达安全上限 {_MAX_DXF_STROKES}，已截断")
            return
        # 块内 0 层继承父 INSERT 所在图层
        layer_name = ent.layer or "0"
        eff_layer = (parent_layer if (parent_layer and layer_name == "0")
                     else layer_name)
        eff_key = eff_layer.casefold()

        if ent.etype == "INSERT":
            if depth >= _MAX_INSERT_DEPTH:
                warnings.append("DXF 块嵌套过深，已跳过部分 INSERT 引用")
                continue
            bname = ent.first(2, "")
            if bname in visiting:
                warnings.append(f"DXF 块 '{bname}' 存在循环引用，已跳过")
                continue
            blk = doc.blocks.get(bname)
            if blk is None:
                continue
            # 若明确指定了图层筛选且块内并非 0 层混合，先不拦截，交由子实体判断
            cols = max(1, _to_int(ent.first(70, 1), 1))
            rows = max(1, _to_int(ent.first(71, 1), 1))
            # 防止恶意超大阵列卡死
            if cols * rows > 10000:
                cols, rows = 1, 1
                warnings.append(f"块 {bname} 阵列数量过大，已退化为单个实例")
            visiting.add(bname)
            try:
                for r in range(rows):
                    for c in range(cols):
                        if len(out) >= _MAX_DXF_STROKES:
                            warnings.append(f"DXF 笔画总数已达安全上限 {_MAX_DXF_STROKES}，已截断")
                            return
                        sub_mat = _compose_mat(mat, _insert_matrix(ent, blk, c, r))
                        _collect_entities_strokes(
                            doc, blk.entities, sub_mat, tolerance, want_layers,
                            eff_layer, depth + 1, out, seen_layers,
                            seen_layer_keys, warnings, text_counter,
                            visiting=visiting,
                        )
            finally:
                visiting.discard(bname)
            continue

        # 记录出现过的可绘制图层
        if ent.etype in _DRAWABLE_TYPES and eff_key not in seen_layer_keys:
            seen_layer_keys.add(eff_key)
            seen_layers.append(eff_layer)

        # 图层筛选
        if want_layers is not None:
            if eff_key not in want_layers:
                continue
        else:
            linfo = doc.layers_meta.get(eff_key)
            if linfo is not None and (linfo.frozen or linfo.off):
                continue

        local_strokes = _entity_to_local_strokes(
            ent, tolerance, warnings, text_counter
        )
        for s in local_strokes:
            pts = [_transform_point(px, py, mat) for px, py in s.points]
            if len(pts) >= 2:
                out.append(Stroke(pts, s.closed, ROLE_STRUCTURE))


def _select_active_entities(doc: _ParsedDxf, warnings: list[str]) -> list[_DxfEntity]:
    """优先导入 ModelSpace 实体；仅当模型空间全空时回退 PaperSpace。"""
    model_ents = [e for e in doc.entities if e.space != 1]
    if any(e.etype in _DRAWABLE_TYPES for e in model_ents):
        return model_ents
    paper_ents = [e for e in doc.entities if e.space == 1]
    if any(e.etype in _DRAWABLE_TYPES for e in paper_ents):
        warnings.append("ModelSpace 中无几何实体，已回退导入 PaperSpace 内容")
        return paper_ents
    return model_ents


def _import_via_ezdxf(path: Path) -> _ParsedDxf:
    """二进制 DXF 可选兜底：仅当系统恰巧装有 ezdxf 时启用。"""
    import io
    import ezdxf  # type: ignore[import-not-found]

    doc = ezdxf.readfile(str(path))
    buf = io.StringIO()
    doc.write(buf)
    pairs = _tokenize_pairs(buf.getvalue())
    return _parse_dxf_pairs(pairs)


def _read_dxf_source(path: Path) -> tuple[Optional[bytes], Optional[str], Optional[_ParsedDxf]]:
    """读取 DXF 源文件；ASCII DXF 返回 ``(utf8_bytes, decoded_text, None)``，二进制返回 ``(None, None, doc)``。"""
    if not path.exists():
        raise FileNotFoundError(f"找不到 DXF 文件：{path}")
    raw = path.read_bytes()
    if raw.startswith(b"AutoCAD Binary DXF"):
        try:
            return None, None, _import_via_ezdxf(path)
        except ImportError as exc:
            raise ValueError(
                "检测到二进制 DXF 文件，请在 CAD 软件中另存为 ASCII DXF 格式后再导入。"
            ) from exc
        except Exception as exc:
            raise ValueError(f"无法读取二进制 DXF：{exc}") from exc
    stripped = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
    try:
        stripped.decode("utf-8")
        return stripped, None, None
    except UnicodeDecodeError:
        text = _decode_dxf_bytes(raw)
        return text.encode("utf-8"), text, None


def _parse_dxf_text_to_doc(utf8_bytes: Optional[bytes], decoded_text: Optional[str]) -> _ParsedDxf:
    text = decoded_text if decoded_text is not None else (utf8_bytes.decode("utf-8") if utf8_bytes else "")
    pairs = _tokenize_pairs(text)
    if not pairs:
        raise ValueError("DXF 文件为空或格式无效")
    return _parse_dxf_pairs(pairs)


def _load_parsed_dxf(path: Path) -> _ParsedDxf:
    utf8_bytes, decoded_text, binary_doc = _read_dxf_source(path)
    if binary_doc is not None:
        return binary_doc
    return _parse_dxf_text_to_doc(utf8_bytes, decoded_text)


def inspect_dxf(path: str | Path) -> dict[str, Any]:
    """探测 DXF 的图层列表、检测单位及实体数量（供界面/工具预览筛选）。"""
    p = Path(path)
    utf8_bytes, decoded_text, binary_doc = _read_dxf_source(p)
    if binary_doc is None and utf8_bytes is not None and native_mod.is_available():
        meta = native_mod.inspect_dxf_native(utf8_bytes)
        if meta is not None:
            if "error" in meta:
                raise ValueError(str(meta["error"]))
            return {
                "layers": list(meta.get("layers") or []),
                "unit_name": str(meta.get("unit_name", "mm")),
                "unit_scale": float(meta.get("unit_scale", 1.0)),
                "entity_count": int(meta.get("entity_count", 0)),
                "warnings": list(meta.get("warnings") or []),
            }
    doc = binary_doc if binary_doc is not None else _parse_dxf_text_to_doc(utf8_bytes, decoded_text)
    warnings: list[str] = []
    active = _select_active_entities(doc, warnings)
    layers: list[str] = []
    seen: set[str] = set()
    drawable_count = 0

    def _scan_layers(ents: Iterable[_DxfEntity], parent_layer: Optional[str],
                     depth: int, visiting: set[str]) -> None:
        nonlocal drawable_count
        for ent in ents:
            if drawable_count >= _MAX_DXF_STROKES:
                return
            layer_name = ent.layer or "0"
            eff = parent_layer if (parent_layer and layer_name == "0") else layer_name
            if ent.etype == "INSERT":
                if depth < _MAX_INSERT_DEPTH:
                    bname = ent.first(2, "")
                    if bname not in visiting:
                        blk = doc.blocks.get(bname)
                        if blk is not None:
                            visiting.add(bname)
                            try:
                                _scan_layers(blk.entities, eff, depth + 1, visiting)
                            finally:
                                visiting.discard(bname)
                continue
            if ent.etype in _DRAWABLE_TYPES:
                drawable_count += 1
                k = eff.casefold()
                if k not in seen:
                    seen.add(k)
                    layers.append(eff)

    _scan_layers(active, None, 0, set())
    return {
        "layers": layers,
        "unit_name": doc.unit_name,
        "unit_scale": doc.unit_scale,
        "entity_count": drawable_count,
        "warnings": warnings,
    }


def import_dxf(
    path: str | Path,
    target_width_mm: Optional[float] = None,
    tolerance: float = 0.1,
    unit_override: Optional[str] = None,
    layers: Optional[Sequence[str]] = None,
) -> DXFImportResult:
    """导入 DXF 文件为笔画（mm，Y 向上，包围盒左下角在原点）。

    参数：
        path: DXF 文件路径。
        target_width_mm: 给定且 > 0 时按总宽等比缩放；否则按文件单位换算物理尺寸。
        tolerance: 圆弧/样条曲线离散容差（DXF 文件坐标单位，换算后近似 mm）。
        unit_override: 手工覆盖单位（``"mm"`` / ``"cm"`` / ``"m"`` / ``"in"`` /
            ``"ft"`` / ``"pt"``），传 ``None`` 或 ``"auto"`` 使用文件内声明。
        layers: 指定只导入这些图层（忽略关闭/冻结限制）；``None`` 导入所有开启图层。
    """
    p = Path(path)
    utf8_bytes, decoded_text, binary_doc = _read_dxf_source(p)
    if binary_doc is None and utf8_bytes is not None and native_mod.is_available():
        native_out = native_mod.parse_dxf_native(
            utf8_bytes,
            target_width_mm=target_width_mm,
            tolerance=tolerance,
            unit_override=unit_override,
            layers=layers,
        )
        if native_out is not None:
            strokes, meta = native_out
            if "error" in meta:
                raise ValueError(str(meta["error"]))
            return DXFImportResult(
                strokes=strokes,
                width=float(meta.get("width", 0.0)),
                height=float(meta.get("height", 0.0)),
                layers=list(meta.get("layers") or []),
                unit_name=str(meta.get("unit_name", "mm")),
                unit_scale=float(meta.get("unit_scale", 1.0)),
                warnings=list(meta.get("warnings") or []),
            )
    doc = binary_doc if binary_doc is not None else _parse_dxf_text_to_doc(utf8_bytes, decoded_text)
    result = DXFImportResult(unit_name=doc.unit_name, unit_scale=doc.unit_scale)

    # 计算单位换算系数
    scale_unit = doc.unit_scale
    if unit_override and unit_override != "auto":
        if unit_override not in DXF_UNIT_TO_MM:
            raise ValueError(f"不支持的 DXF 单位：{unit_override}")
        result.unit_name = unit_override
        scale_unit = DXF_UNIT_TO_MM[unit_override]
        result.unit_scale = scale_unit

    want_layers: Optional[set[str]] = None
    if layers is not None:
        cleaned = [str(x).strip() for x in layers if str(x).strip()]
        if cleaned:
            want_layers = {x.casefold() for x in cleaned}

    active_ents = _select_active_entities(doc, result.warnings)
    raw_strokes: list[Stroke] = []
    seen_layers: list[str] = []
    seen_layer_keys: set[str] = set()
    text_counter = [0]

    # 若指定了目标宽度，离散容差换算回原始 DXF 坐标大致尺度（至少 > 1e-4）
    tol_dxf = max(1e-4, float(tolerance) / max(1e-6, scale_unit))
    _collect_entities_strokes(
        doc,
        active_ents,
        (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
        tol_dxf,
        want_layers,
        None,
        0,
        raw_strokes,
        seen_layers,
        seen_layer_keys,
        result.warnings,
        text_counter,
    )
    result.layers = seen_layers
    if text_counter[0] > 0:
        result.warnings.append(
            f"DXF 包含 {text_counter[0]} 个文字实体，当前仅导入几何线条；"
            "如需书写请在 CAD 中将文字分解为轮廓线后导入"
        )

    if not raw_strokes:
        result.warnings.append("DXF 中未找到可绘制的几何实体")
        return result

    box = BBox.from_points(pt for s in raw_strokes for pt in s.points)
    if target_width_mm and target_width_mm > 0 and box.width > 1e-9:
        scale = float(target_width_mm) / box.width
    else:
        scale = scale_unit

    for s in raw_strokes:
        pts = [((x - box.x0) * scale, (y - box.y0) * scale) for x, y in s.points]
        result.strokes.append(Stroke(pts, s.closed, ROLE_STRUCTURE))

    nb = BBox.from_points(pt for s in result.strokes for pt in s.points)
    result.width = nb.width
    result.height = nb.height
    return result
