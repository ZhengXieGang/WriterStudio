"""TrueType/OpenType 字体解析器（fontTools + 零幻觉单线笔路懒加载）。

默认采用 **单线含笔压模式**（``mode="stroke"``）：
    * 打开/导入 TTF 时仅读取 ``cmap`` / ``hmtx`` / ``head`` / ``hhea`` / ``OS/2``
      元数据（毫秒级瞬开，绝不遍历 2 万字轮廓）；
    * 排版或预览实际查询到某个字符时，按「内存缓存 → SQLite 磁盘缓存 →
      ``ttf_stroke`` 零幻觉骨架 + 笔宽提取（失败自动降级轮廓）」懒转换。

同时保留 ``mode="outline"``（传统空心轮廓模式）供需要描边效果或缺少图像依赖
的环境使用。

坐标：Y 轴向上、基线 y=0，与项目约定一致。
"""

from __future__ import annotations

import math
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Optional

from .model import KIND_TRUETYPE, FontFamily, Glyph

try:
    from fontTools.ttLib import TTFont
    from fontTools.pens.basePen import BasePen

    _HAVE_FONTTOOLS = True
except Exception:  # pragma: no cover - fontTools 是必需依赖，正常不会走到
    _HAVE_FONTTOOLS = False


class _FlattenPen(BasePen):
    """把字形轮廓记录为一组折线（轮廓），曲线按容差离散。"""

    def __init__(self, glyphSet, tolerance: float = 0.6) -> None:
        super().__init__(glyphSet)
        self.tolerance = tolerance
        self.strokes: list[list[tuple[float, float]]] = []
        self._cur: list[tuple[float, float]] = []

    # -- 基础图元 -----------------------------------------------------------
    def _moveTo(self, pt) -> None:
        if self._cur:
            self.strokes.append(self._cur)
        self._cur = [pt]

    def _lineTo(self, pt) -> None:
        self._cur.append(pt)

    def _closePath(self) -> None:
        if self._cur:
            if self._cur[0] != self._cur[-1]:
                self._cur.append(self._cur[0])
            self.strokes.append(self._cur)
            self._cur = []

    def _endPath(self) -> None:
        if self._cur:
            self.strokes.append(self._cur)
            self._cur = []

    # -- 曲线离散 -----------------------------------------------------------
    def _curveToOne(self, p1, p2, p3) -> None:
        p0 = self._getCurrentPoint()
        self._flatten_cubic(p0, p1, p2, p3)

    def _qCurveToOne(self, p1, p2) -> None:
        p0 = self._getCurrentPoint()
        # 升阶为三次
        c1 = (p0[0] + 2.0 / 3.0 * (p1[0] - p0[0]), p0[1] + 2.0 / 3.0 * (p1[1] - p0[1]))
        c2 = (p2[0] + 2.0 / 3.0 * (p1[0] - p2[0]), p2[1] + 2.0 / 3.0 * (p1[1] - p2[1]))
        self._flatten_cubic(p0, c1, c2, p2)

    def _flatten_cubic(self, p0, p1, p2, p3, depth: int = 0) -> None:
        if depth > 16 or self._flat_enough(p0, p1, p2, p3):
            self._cur.append(p3)
            return
        # de Casteljau 二分
        p01 = _mid(p0, p1)
        p12 = _mid(p1, p2)
        p23 = _mid(p2, p3)
        p012 = _mid(p01, p12)
        p123 = _mid(p12, p23)
        p0123 = _mid(p012, p123)
        self._flatten_cubic(p0, p01, p012, p0123, depth + 1)
        self._flatten_cubic(p0123, p123, p23, p3, depth + 1)

    def _flat_enough(self, p0, p1, p2, p3) -> bool:
        d1 = _dist_to_line(p1, p0, p3)
        d2 = _dist_to_line(p2, p0, p3)
        return max(d1, d2) <= self.tolerance


def _mid(a, b):
    return ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)


def _dist_to_line(p, a, b) -> float:
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    denom = math.hypot(dx, dy)
    if denom < 1e-12:
        return math.hypot(px - ax, py - ay)
    return abs(dx * (ay - py) - (ax - px) * dy) / denom


def _glyph_outline(glyph_set, glyph_name: str, tolerance: float) -> list[list[tuple[float, float]]]:
    """提取单个字形的离散轮廓折线。"""
    pen = _FlattenPen(glyph_set, tolerance=tolerance)
    glyph_set[glyph_name].draw(pen)
    pen._endPath()
    return [[(float(x), float(y)) for x, y in s] for s in pen.strokes if len(s) >= 2]


def _strokes_bbox_u(strokes: list[list[tuple[float, float]]]) -> Optional[tuple[float, float, float, float]]:
    xs: list[float] = []
    ys: list[float] = []
    for s in strokes:
        for x, y in s:
            xs.append(x)
            ys.append(y)
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _read_font_metrics(tt, upem: float) -> tuple[float, float, float]:
    """从 hhea / OS/2 / hmtx 表快速读取 ascent、descent 与默认字宽（避免遍历全量字形）。"""
    ascent = upem * 0.8
    descent = -upem * 0.2
    try:
        if "hhea" in tt:
            asc = float(tt["hhea"].ascent)
            desc = float(tt["hhea"].descent)
            if asc > 0:
                ascent = asc
            if desc < 0:
                descent = desc
    except Exception:
        pass
    if ascent <= 0 or descent >= 0:
        try:
            if "OS/2" in tt:
                os2 = tt["OS/2"]
                asc = float(getattr(os2, "sTypoAscender", 0) or 0)
                desc = float(getattr(os2, "sTypoDescender", 0) or 0)
                if asc > 0:
                    ascent = asc
                if desc < 0:
                    descent = desc
        except Exception:
            pass
    default_adv = upem * 0.5
    try:
        hmtx = tt["hmtx"]
        sample_advs = [float(hmtx[gn][0]) for gn in list(hmtx.metrics.keys())[:256] if hmtx[gn][0] > 0]
        if sample_advs:
            default_adv = sum(sample_advs) / len(sample_advs)
    except Exception:
        pass
    return ascent, descent, default_adv


class _LazyTruetypeGlyphs(Mapping):
    """按字符懒加载的 TTF/OTF 字形映射（支持单线笔压模式与 SQLite 持久化缓存）。"""

    CACHE_LIMIT = 2048
    is_lazy = True

    def __init__(
        self,
        path: Path,
        cmap: dict[int, str],
        upem: float,
        tolerance: float,
        mode: str = "stroke",
    ) -> None:
        self._path = Path(path)
        self._chars: dict[str, int] = {chr(cp): cp for cp in cmap if cp >= 32}
        self._cmap = cmap
        self._upem = upem
        self._tolerance = tolerance
        self._mode = mode
        self._cache: dict[str, Glyph] = {}
        self._lock = threading.RLock()
        self._tt = None
        self._glyph_set = None
        self._hmtx = None
        self._disk_cache = None
        if mode == "stroke":
            from . import ttf_stroke
            if ttf_stroke.is_available():
                self._disk_cache = ttf_stroke.TTFStrokeCache(self._path)

    def _ensure_tt(self):
        with self._lock:
            if self._tt is None:
                self._tt = TTFont(str(self._path), fontNumber=0, lazy=True)
                self._glyph_set = self._tt.getGlyphSet()
                self._hmtx = self._tt["hmtx"]
            return self._glyph_set, self._hmtx

    def __len__(self) -> int:
        return len(self._chars)

    def __iter__(self):
        return iter(self._chars)

    def __contains__(self, ch: object) -> bool:
        return ch in self._chars

    def __getitem__(self, ch: str) -> Glyph:
        with self._lock:
            g = self._cache.get(ch)
            if g is not None:
                return g
            cp = self._chars[ch]
        g = self._load_one(ch, cp)
        with self._lock:
            if len(self._cache) >= self.CACHE_LIMIT:
                self._cache.clear()
            self._cache[ch] = g
        return g

    def get(self, ch: str, default=None):
        if ch in self._chars:
            return self[ch]
        return default

    def keys(self):
        return self._chars.keys()

    def values(self):
        return [self[ch] for ch in self._chars]

    def items(self):
        return [(ch, self[ch]) for ch in self._chars]

    def _load_one(self, ch: str, cp: int) -> Glyph:
        # 1) 单线模式先查 SQLite 持久化缓存（毫秒级命中）
        if self._disk_cache is not None:
            hit = self._disk_cache.get(cp)
            if hit is not None:
                adv, strokes, widths = hit
                return Glyph(char=ch, strokes=strokes, advance=adv, stroke_widths=widths)

        gn = self._cmap.get(cp)
        if gn is None:
            return Glyph(char=ch, strokes=[], advance=self._upem * 0.5)

        # 仅在持有锁时读取非线程安全的 fontTools 表；耗时的单线转换在锁外执行
        try:
            with self._lock:
                glyph_set, hmtx = self._ensure_tt()
                advance = float(hmtx[gn][0]) if gn in hmtx.metrics else self._upem * 0.5
                outline = _glyph_outline(glyph_set, gn, self._tolerance)
        except Exception:
            return Glyph(char=ch, strokes=[], advance=self._upem * 0.5)

        if not outline:
            # 空白符等无轮廓字符：直接缓存空笔画，避免下次重复走 FreeType
            if self._disk_cache is not None:
                self._disk_cache.put(cp, advance, [], [])
            return Glyph(char=ch, strokes=[], advance=advance)

        # 2) 单线笔压转换（失败自动降级回空心轮廓，绝不崩溃）
        if self._mode == "stroke":
            from . import ttf_stroke
            if ttf_stroke.is_available():
                bbox_u = _strokes_bbox_u(outline)
                if bbox_u is not None:
                    try:
                        s_u, w_u = ttf_stroke.convert_char_to_glyph_data(ch, self._path, bbox_u)
                        if self._disk_cache is not None:
                            self._disk_cache.put(cp, advance, s_u, w_u)
                        return Glyph(char=ch, strokes=s_u, advance=advance, stroke_widths=w_u)
                    except Exception:
                        pass

        return Glyph(char=ch, strokes=outline, advance=advance)

    def close(self) -> None:
        with self._lock:
            if self._tt is not None:
                try:
                    self._tt.close()
                except Exception:
                    pass
                self._tt = None
                self._glyph_set = None
                self._hmtx = None

    def __del__(self) -> None:
        self.close()


def parse_truetype(
    path: str | Path,
    name: str | None = None,
    tolerance: float | None = None,
    mode: str = "stroke",
) -> FontFamily:
    """解析 TTF/OTF 为懒加载的 :class:`FontFamily`。

    ``mode``：
        * ``"stroke"``（默认）：零幻觉单线笔路 + 逐点笔宽（带 SQLite 磁盘缓存）；
        * ``"outline"``：传统空心轮廓模式。
    """
    if not _HAVE_FONTTOOLS:
        raise RuntimeError("需要 fontTools 才能解析 TrueType 字体")
    path = Path(path)
    tt = TTFont(str(path), fontNumber=0, lazy=True)
    try:
        upem = float(tt["head"].unitsPerEm)
        if tolerance is None:
            tolerance = max(0.05, upem * 2e-3)
        cmap = dict(tt.getBestCmap() or {})
        valid_count = sum(1 for cp in cmap if cp >= 32)
        if valid_count == 0:
            raise ValueError(f"{path} 中未找到可用字形")
        ascent, descent, default_adv = _read_font_metrics(tt, upem)
        disp = _family_name(tt) or (name or path.stem)
    finally:
        tt.close()

    glyphs = _LazyTruetypeGlyphs(path, cmap, upem, tolerance, mode=mode)
    fam = FontFamily(
        name=name or path.stem,
        kind=KIND_TRUETYPE,
        units_per_em=upem,
        glyphs=glyphs,  # type: ignore[arg-type]
        source=str(path),
        display_name=disp,
        ascent=ascent,
        descent=descent,
        default_advance=default_adv,
    )
    return fam


def count_truetype_glyphs(path: str | Path) -> int:
    """字形数（cmap 里可用的码点数）；只读表，不解码轮廓；读不了返回 -1。

    与 :func:`parse_truetype` 的口径一致：只数码点 ≥ 32 的字符。
    """
    if not _HAVE_FONTTOOLS:
        return -1
    try:
        tt = TTFont(str(path), fontNumber=0, lazy=True)
    except Exception:
        return -1
    try:
        cmap = tt.getBestCmap() or {}
        return sum(1 for cp in cmap if cp >= 32)
    except Exception:
        return -1
    finally:
        tt.close()


def _family_name(tt) -> Optional[str]:
    try:
        for rec in tt["name"].names:
            if rec.nameID == 1:
                try:
                    return rec.toUnicode()
                except Exception:
                    continue
    except Exception:
        pass
    return None


def load_truetype_dir(directory: str | Path, tolerance: float | None = None,
                      limit: int | None = None) -> dict[str, FontFamily]:
    directory = Path(directory)
    fonts: dict[str, FontFamily] = {}
    count = 0
    for p in sorted(directory.rglob("*")):
        if p.suffix.lower() not in (".ttf", ".otf"):
            continue
        if limit is not None and count >= limit:
            break
        try:
            f = parse_truetype(p, tolerance=tolerance)
        except Exception:
            continue
        fonts[f.name] = f
        count += 1
    return fonts
