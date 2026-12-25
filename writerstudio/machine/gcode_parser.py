"""G-code 文件读写、路径解析与笔控模式自动推断。

用于直接打开外部 ``.gcode`` / ``.nc`` / ``.ngc`` 文件或文本编辑后即时重绘路径：
    * 剥离 ``(...)`` 注释、``;...`` 尾注与行首 ``N<行号>``；
    * 支持 ``G20``/``G21`` 单位切换、``G90``/``G91`` 绝对/相对坐标、
      ``G0``/``G1`` 直线与 ``G2``/``G3``（``I/J`` 与 ``R``）圆弧离散；
    * 通过两遍扫描自动推断抬落笔机制（步进 Z / M7-M9 / M3-M5 / 舵机多 S 值 / 纯 2D），
      既兼容本软件弹簧回位笔架（Z抬 < Z落），也兼容传统 CNC（Z抬 > Z落）。
"""

from __future__ import annotations

import math
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from ..core.strokes import Stroke
from .config import (
    PEN_LASER,
    PEN_M3M5,
    PEN_M7M9,
    PEN_SERVO_ANGLE,
    PEN_Z,
)
from .profile import motion_time

GCODE_SUFFIXES = (".gcode", ".nc", ".ngc")

_PAREN_COMMENT_RE = re.compile(r"\([^)]*\)")
_LINE_NUM_RE = re.compile(r"^[Nn]\d+\s*")
_WORD_RE = re.compile(r"([A-Za-z])\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")


def is_gcode_path(path: str | Path) -> bool:
    """判断路径后缀是否属于支持的 G-code 文件。"""
    try:
        return Path(path).suffix.lower() in GCODE_SUFFIXES
    except Exception:
        return False


def load_gcode_file(path: str | Path) -> str:
    """读取 G-code 文件文本，兼容 UTF-8 / GB18030 / Latin-1 编码。"""
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def save_gcode_file(path: str | Path, text: str) -> None:
    """原子保存 G-code 文本到指定路径（写同目录临时文件后替换）。"""
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized and not normalized.endswith("\n"):
        normalized += "\n"
    tmp = dst.with_name(dst.name + ".part")
    try:
        tmp.write_text(normalized, encoding="utf-8")
        os.replace(tmp, dst)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


@dataclass
class ParsedGCode:
    """G-code 解析结果，供预览画布、统计面板与串口发送共用。"""

    lines: list[str]
    strokes: list[Stroke]
    travels: list[tuple[tuple[float, float], tuple[float, float]]]
    draw_length: float = 0.0
    travel_length: float = 0.0
    estimated_seconds: float = 0.0
    stroke_count: int = 0
    point_count: int = 0
    command_count: int = 0
    bounds: tuple[float, float, float, float] | None = None
    z_range: tuple[float, float] | None = None
    inferred_pen_mode: str = ""
    inferred_pen_up_z: float | None = None
    inferred_pen_down_z: float | None = None
    inferred_pen_up_s: float | None = None
    inferred_pen_down_s: float | None = None
    start_pos: tuple[float, float] | None = None
    warnings: list[str] = field(default_factory=list)


def _strip_comments_and_linenum(raw: str) -> str:
    """去除括号注释、分号尾注和行首 N 行号，返回大写空白规范化文本。"""
    s = _PAREN_COMMENT_RE.sub("", raw)
    if ";" in s:
        s = s.split(";", 1)[0]
    s = s.strip()
    if not s:
        return ""
    s = _LINE_NUM_RE.sub("", s).strip()
    return s.upper()


def _arc_points(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    cw: bool,
    i_off: Optional[float],
    j_off: Optional[float],
    radius: Optional[float],
) -> list[tuple[float, float]]:
    """将 G2/G3 圆弧离散为折线端点列表（不含起点，包含终点）。"""
    sx, sy = start
    ex, ey = end
    cx = cy = 0.0
    r = 0.0

    if i_off is not None or j_off is not None:
        cx = sx + (i_off or 0.0)
        cy = sy + (j_off or 0.0)
        r = math.hypot(sx - cx, sy - cy)
    elif radius is not None and abs(radius) > 1e-9:
        dx = ex - sx
        dy = ey - sy
        chord = math.hypot(dx, dy)
        if chord <= 1e-9:
            return [(ex, ey)]
        r_abs = abs(radius)
        if chord > 2.0 * r_abs + 1e-6:
            # 弦长略超 2R 时按半弦收敛，防止开方负数
            r_abs = chord * 0.5
        h = math.sqrt(max(0.0, r_abs * r_abs - (chord * 0.5) ** 2))
        mx = (sx + ex) * 0.5
        my = (sy + ey) * 0.5
        nx = -dy / chord
        ny = dx / chord
        # R > 0 取劣弧（<=180°），R < 0 取优弧（>180°）
        # 顺时针（G2）劣弧圆心在向量右侧，逆时针（G3）劣弧在左侧
        sign = -1.0 if cw else 1.0
        if radius < 0.0:
            sign = -sign
        cx = mx + sign * h * nx
        cy = my + sign * h * ny
        r = r_abs
    else:
        return [(ex, ey)]

    if r <= 1e-9:
        return [(ex, ey)]

    a0 = math.atan2(sy - cy, sx - cx)
    a1 = math.atan2(ey - cy, ex - cx)
    is_full_circle = math.hypot(ex - sx, ey - sy) <= 1e-6 and (
        i_off is not None or j_off is not None
    )
    if cw:
        delta = a0 - a1
        if is_full_circle:
            delta = 2.0 * math.pi
        else:
            while delta <= 1e-9:
                delta += 2.0 * math.pi
        step_dir = -1.0
    else:
        delta = a1 - a0
        if is_full_circle:
            delta = 2.0 * math.pi
        else:
            while delta <= 1e-9:
                delta += 2.0 * math.pi
        step_dir = 1.0

    arc_len = r * delta
    max_angle = math.radians(10.0)
    steps_by_len = int(math.ceil(arc_len / 0.5)) if arc_len > 0 else 1
    steps_by_ang = int(math.ceil(delta / max_angle))
    steps = max(2, min(2048, max(steps_by_len, steps_by_ang)))

    pts: list[tuple[float, float]] = []
    for k in range(1, steps):
        ang = a0 + step_dir * delta * (k / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append((ex, ey))
    return pts


def _round_key(val: float) -> float:
    return round(val, 3)


def parse_gcode(
    source: str | Sequence[str],
    *,
    accel_xy: float = 0.0,
    default_draw_feed: float = 4400.0,
    default_travel_feed: float = 9000.0,
) -> ParsedGCode:
    """解析 G-code 文本或行序列为可绘制路径与统计信息。"""
    if isinstance(source, str):
        raw_lines = source.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    else:
        raw_lines = [str(ln).rstrip("\r\n") for ln in source]

    cleaned_lines: list[str] = []
    tokens_per_line: list[list[tuple[str, float]]] = []
    for raw in raw_lines:
        clean = _strip_comments_and_linenum(raw)
        if not clean:
            continue
        if clean.startswith("$"):
            # 系统/控制指令（如 $H / $X）保留到待发送行列表，但不参与几何坐标追踪
            cleaned_lines.append(clean)
            continue
        words = [(ch, float(val)) for ch, val in _WORD_RE.findall(clean)]
        if not words:
            continue
        cleaned_lines.append(clean)
        tokens_per_line.append(words)

    if not tokens_per_line:
        return ParsedGCode(
            lines=cleaned_lines,
            strokes=[],
            travels=[],
            command_count=len(cleaned_lines),
        )

    # ---- 第一遍扫描：收集 Z/S/M 信号，推断笔控模式与抬笔阈值 ----
    z_values: set[float] = set()
    z_only_targets: list[float] = []
    g0_xy_z: list[float] = []
    g0_xy_s: list[float] = []
    g1_xy_s: list[float] = []
    s_values: set[float] = set()
    has_m5 = False
    has_coolant = False

    unit_scale = 1.0
    abs_mode = True
    motion = "G0"
    x = 0.0
    y = 0.0
    z: Optional[float] = None
    spindle_on = False
    spindle_s: Optional[float] = None

    for words in tokens_per_line:
        line_motion: Optional[str] = None
        new_x = x
        new_y = y
        new_z = z
        has_x = False
        has_y = False
        has_z = False
        for ch, val in words:
            if ch == "G":
                code = round(val)
                if abs(val - code) < 1e-6:
                    if code == 20:
                        unit_scale = 25.4
                    elif code == 21:
                        unit_scale = 1.0
                    elif code == 90:
                        abs_mode = True
                    elif code == 91:
                        abs_mode = False
                    elif code in (0, 1, 2, 3):
                        line_motion = f"G{code}"
                        motion = line_motion
            elif ch == "M":
                code = round(val)
                if abs(val - code) < 1e-6:
                    if code in (3, 4):
                        spindle_on = True
                    elif code == 5:
                        spindle_on = False
                        has_m5 = True
                    elif code in (7, 8, 9):
                        has_coolant = True
            elif ch == "X":
                new_x = val * unit_scale if abs_mode else new_x + val * unit_scale
                has_x = True
            elif ch == "Y":
                new_y = val * unit_scale if abs_mode else new_y + val * unit_scale
                has_y = True
            elif ch == "Z":
                new_z = val * unit_scale if abs_mode else (new_z or 0.0) + val * unit_scale
                has_z = True
                z_values.add(_round_key(new_z))
            elif ch == "S":
                spindle_s = val
                s_values.add(_round_key(val))

        eff_motion = line_motion or motion
        has_xy = has_x or has_y
        if has_z and not has_xy and new_z is not None:
            z_only_targets.append(_round_key(new_z))
        if has_xy:
            if eff_motion == "G0":
                if new_z is not None:
                    g0_xy_z.append(_round_key(new_z))
                if spindle_s is not None:
                    g0_xy_s.append(_round_key(spindle_s))
            elif eff_motion in ("G1", "G2", "G3"):
                if spindle_on and spindle_s is not None:
                    g1_xy_s.append(_round_key(spindle_s))
        x, y, z = new_x, new_y, new_z

    # 判定笔控策略
    distinct_z = sorted(z_values)
    inferred_mode = ""
    up_z: Optional[float] = None
    down_z: Optional[float] = None
    up_s: Optional[float] = None
    down_s: Optional[float] = None

    if len(distinct_z) >= 2 and (distinct_z[-1] - distinct_z[0]) > 1e-3:
        inferred_mode = PEN_Z
        if g0_xy_z:
            up_z = Counter(g0_xy_z).most_common(1)[0][0]
        elif z_only_targets:
            up_z = z_only_targets[0]
        else:
            up_z = distinct_z[0]
        # 取最远离抬笔 Z 的值作为落笔目标 Z（同时兼容 Z抬 < Z落 与 Z抬 > Z落）
        down_z = max(distinct_z, key=lambda zv: abs(zv - up_z))
    elif has_coolant:
        inferred_mode = PEN_M7M9
    elif has_m5:
        inferred_mode = PEN_M3M5
    elif len(s_values) >= 2 and (max(s_values) - min(s_values)) > 1e-3:
        inferred_mode = PEN_SERVO_ANGLE
        if g0_xy_s:
            up_s = Counter(g0_xy_s).most_common(1)[0][0]
        elif g1_xy_s:
            up_s = next((sv for sv in sorted(s_values) if sv != g1_xy_s[0]), None)
        else:
            up_s = min(s_values)
        if up_s is not None:
            down_s = max(s_values, key=lambda sv: abs(sv - up_s))
    elif spindle_on and s_values:
        inferred_mode = PEN_LASER

    # ---- 第二遍扫描：生成笔画、空程、包围盒与耗时 ----
    unit_scale = 1.0
    abs_mode = True
    motion = "G0"
    x = 0.0
    y = 0.0
    z = None
    feed: Optional[float] = None
    spindle_on = False
    spindle_s = None
    coolant_on = False

    strokes: list[Stroke] = []
    travels: list[tuple[tuple[float, float], tuple[float, float]]] = []
    cur_stroke: list[tuple[float, float]] = []

    draw_len = 0.0
    travel_len = 0.0
    est_seconds = 0.0
    point_count = 0
    min_x = max_x = min_y = max_y = None
    min_z = max_z = None
    warnings: list[str] = []

    def _expand_xy(px: float, py: float) -> None:
        nonlocal min_x, max_x, min_y, max_y
        if min_x is None:
            min_x = max_x = px
            min_y = max_y = py
        else:
            if px < min_x:
                min_x = px
            elif px > max_x:
                max_x = px
            if py < min_y:
                min_y = py
            elif py > max_y:
                max_y = py

    def _expand_z(pz: float) -> None:
        nonlocal min_z, max_z
        if min_z is None:
            min_z = max_z = pz
        else:
            if pz < min_z:
                min_z = pz
            elif pz > max_z:
                max_z = pz

    def _flush_stroke() -> None:
        nonlocal cur_stroke
        if len(cur_stroke) >= 2:
            strokes.append(Stroke(list(cur_stroke)))
        cur_stroke = []

    def _is_drawing(eff_motion: str, cur_z: Optional[float]) -> bool:
        if eff_motion == "G0":
            return False
        if inferred_mode == PEN_Z:
            return cur_z is not None and up_z is not None and abs(cur_z - up_z) > 1e-3
        if inferred_mode == PEN_M7M9:
            return coolant_on
        if inferred_mode == PEN_M3M5:
            return spindle_on and (spindle_s is None or spindle_s > 1e-6)
        if inferred_mode == PEN_SERVO_ANGLE:
            return (
                spindle_on
                and spindle_s is not None
                and up_s is not None
                and abs(spindle_s - up_s) > 1e-3
            )
        return eff_motion in ("G1", "G2", "G3")

    for words in tokens_per_line:
        line_motion = None
        new_x = x
        new_y = y
        new_z = z
        has_x = False
        has_y = False
        has_z = False
        i_off: Optional[float] = None
        j_off: Optional[float] = None
        r_val: Optional[float] = None
        dwell_p: Optional[float] = None
        has_g4 = False

        for ch, val in words:
            if ch == "G":
                code = round(val)
                if abs(val - code) < 1e-6:
                    if code == 20:
                        unit_scale = 25.4
                    elif code == 21:
                        unit_scale = 1.0
                    elif code == 90:
                        abs_mode = True
                    elif code == 91:
                        abs_mode = False
                    elif code in (0, 1, 2, 3):
                        line_motion = f"G{code}"
                        motion = line_motion
                    elif code == 4:
                        has_g4 = True
            elif ch == "M":
                code = round(val)
                if abs(val - code) < 1e-6:
                    if code in (3, 4):
                        spindle_on = True
                    elif code == 5:
                        spindle_on = False
                    elif code in (7, 8):
                        coolant_on = True
                    elif code == 9:
                        coolant_on = False
            elif ch == "X":
                new_x = val * unit_scale if abs_mode else new_x + val * unit_scale
                has_x = True
            elif ch == "Y":
                new_y = val * unit_scale if abs_mode else new_y + val * unit_scale
                has_y = True
            elif ch == "Z":
                new_z = val * unit_scale if abs_mode else (new_z or 0.0) + val * unit_scale
                has_z = True
                _expand_z(new_z)
            elif ch == "F":
                feed = max(0.0, val * unit_scale)
            elif ch == "S":
                spindle_s = val
            elif ch == "I":
                i_off = val * unit_scale
            elif ch == "J":
                j_off = val * unit_scale
            elif ch == "R":
                r_val = val * unit_scale
            elif ch == "P":
                dwell_p = val

        if has_g4 and dwell_p is not None and dwell_p > 0:
            est_seconds += dwell_p

        eff_motion = line_motion or motion
        has_xy = has_x or has_y

        # 纯 Z 移动时间累加，并按 Z 是否回到抬笔位及时切分笔画
        if has_z and not has_xy and z is not None and new_z is not None:
            dz = abs(new_z - z)
            if dz > 1e-9:
                zf = feed if (feed and feed > 0) else 12000.0
                est_seconds += dz / (zf / 60.0)
            if inferred_mode == PEN_Z and up_z is not None and abs(new_z - up_z) <= 1e-3:
                _flush_stroke()

        if has_xy:
            if eff_motion in ("G2", "G3") and (
                i_off is not None or j_off is not None or r_val is not None
            ):
                seg_targets = _arc_points(
                    (x, y),
                    (new_x, new_y),
                    cw=(eff_motion == "G2"),
                    i_off=i_off,
                    j_off=j_off,
                    radius=r_val,
                )
            else:
                seg_targets = [(new_x, new_y)]

            drawing = _is_drawing(eff_motion, new_z)
            if drawing:
                if not cur_stroke:
                    cur_stroke = [(x, y)]
                    _expand_xy(x, y)
                elif math.hypot(cur_stroke[-1][0] - x, cur_stroke[-1][1] - y) > 1e-6:
                    # 上一段与当前起笔不在同一点时补空程并另起一笔
                    _flush_stroke()
                    cur_stroke = [(x, y)]
                    _expand_xy(x, y)

                seg_len_total = 0.0
                prev_pt = (x, y)
                for pt in seg_targets:
                    seg_d = math.hypot(pt[0] - prev_pt[0], pt[1] - prev_pt[1])
                    if seg_d > 1e-9:
                        seg_len_total += seg_d
                        cur_stroke.append(pt)
                        _expand_xy(pt[0], pt[1])
                        point_count += 1
                    prev_pt = pt
                draw_len += seg_len_total
                use_feed = feed if (feed and feed > 0) else default_draw_feed
                est_seconds += motion_time(seg_len_total, use_feed, accel_xy)
            else:
                _flush_stroke()
                seg_d = math.hypot(new_x - x, new_y - y)
                if seg_d > 1e-9:
                    travels.append(((x, y), (new_x, new_y)))
                    travel_len += seg_d
                    _expand_xy(x, y)
                    _expand_xy(new_x, new_y)
                    tf = default_travel_feed
                    if eff_motion != "G0" and feed and feed > 0:
                        tf = feed
                    est_seconds += motion_time(seg_d, tf, accel_xy)

        x, y, z = new_x, new_y, new_z

    _flush_stroke()

    bounds = (
        (min_x, max_x, min_y, max_y)
        if min_x is not None and max_x is not None and min_y is not None and max_y is not None
        else None
    )
    z_range = (
        (min_z, max_z)
        if min_z is not None and max_z is not None
        else None
    )
    start_pos: tuple[float, float] | None = None
    if travels:
        start_pos = travels[0][0]
    elif strokes and strokes[0].points:
        start_pos = strokes[0].points[0]

    return ParsedGCode(
        lines=cleaned_lines,
        strokes=strokes,
        travels=travels,
        draw_length=draw_len,
        travel_length=travel_len,
        estimated_seconds=est_seconds,
        stroke_count=len(strokes),
        point_count=point_count,
        command_count=len(cleaned_lines),
        bounds=bounds,
        z_range=z_range,
        inferred_pen_mode=inferred_mode,
        inferred_pen_up_z=up_z,
        inferred_pen_down_z=down_z,
        inferred_pen_up_s=up_s,
        inferred_pen_down_s=down_s,
        start_pos=start_pos,
        warnings=warnings,
    )
