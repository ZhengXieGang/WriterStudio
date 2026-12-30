# -*- coding: utf-8 -*-
"""TTF/OTF 零幻觉单线笔路 + 逐点笔画粗细（Z 轴动态笔压）转换引擎。

核心设计：
    1. **几何真相 100% 来自目标 TTF 本身**：先用 FreeType 高清渲染单字掩码，
       再经 Guo-Hall 1px 拓扑骨架、毛刺剪枝、交叉簇合并与切线跨桥焊接、
       Taubin 无收缩平滑、法线测宽与真掩码闭环精修，绝不凭空添加多余笔画。
    2. **精确字体单位逆映射**：使用 fontTools ``_FlattenPen`` 获取字形真实
       矢量包围盒 `(gx0, gy0, gx1, gy1)`（Y 向上、基线 `y=0`），将像素坐标与
       像素笔宽等比逆映射回字体单位，确保小标点尺寸、基线位置与 `advance` 精准。
    3. **内置零外网依赖笔顺裁判**：惰性读取内置 `STRK-Kaiti.json` 作为只读裁判，
       仅用于笔画书写排序与起收笔定向（绝不改动坐标）；未命中字符自动走启发式
       「上→下、左→右」排序定向。
    4. **单字体 SQLite 持久化磁盘缓存**：按字体文件指纹缓存单字转换结果，
       开启 WAL 与线程锁，首次转换后永久毫秒级命中，不卡顿启动与排版。
"""

from __future__ import annotations

import atexit
import hashlib
import json
import math
import os
import sqlite3
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

try:
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    from scipy.ndimage import distance_transform_edt

    _HAS_DEPS = hasattr(cv2, "ximgproc") and hasattr(cv2.ximgproc, "thinning")
except Exception:  # pragma: no cover - 缺少可选图像依赖时优雅降级
    cv2 = None  # type: ignore[assignment]
    np = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    distance_transform_edt = None  # type: ignore[assignment]
    _HAS_DEPS = False


CANVAS_SIZE = 256
TARGET_MAX_DIM = 190.0
GRAY_THRESHOLD = 110
ALGO_VERSION = "v14c"

_BUILTIN_STRK_PATH = Path(__file__).resolve().parent / "builtin" / "stroke-json" / "STRK-Kaiti.json"
_STRK_LOCK = threading.Lock()
_STRK_CACHE: Optional[dict[str, list[list[tuple[float, float]]]]] = None
_CACHE_LOCK = threading.Lock()
_DB_CONNS: dict[str, sqlite3.Connection] = {}
_PIL_FONT_TLS = threading.local()
_PIL_OPEN_LOCK = threading.Lock()
_PIL_TLS_CACHE_MAX = 16


def close_all_caches() -> None:
    """关闭进程内已打开的全部 SQLite 字形缓存连接（退出清理/测试释放句柄用）。"""
    with _CACHE_LOCK:
        conns = list(_DB_CONNS.values())
        _DB_CONNS.clear()
    for conn in conns:
        try:
            conn.close()
        except Exception:
            pass


atexit.register(close_all_caches)


def is_available() -> bool:
    """检查 TTF 转单线算法所需依赖（numpy/scipy/cv2.ximgproc/PIL）是否齐备。"""
    return bool(_HAS_DEPS)


@dataclass
class _StrokeResult:
    """内部单条重构笔画（画布像素坐标，Y 向下）。"""

    points: "np.ndarray"          # (N, 2) float64
    widths: "np.ndarray"          # (N,) float64
    corners: "np.ndarray"         # (N,) bool
    in_junction: "np.ndarray" = field(default_factory=lambda: np.zeros(0, dtype=bool))
    is_junction_width: "np.ndarray" = field(default_factory=lambda: np.zeros(0, dtype=bool))


# ---------------------------------------------------------------------------
# 内置只读笔顺裁判（STRK-Kaiti.json，零外部依赖）
# ---------------------------------------------------------------------------

def _load_builtin_stroke_order() -> dict[str, list[list[tuple[float, float]]]]:
    """惰性加载内置单线楷书字库作为只读笔顺裁判（失败返回空字典）。"""
    global _STRK_CACHE
    if _STRK_CACHE is not None:
        return _STRK_CACHE
    with _STRK_LOCK:
        if _STRK_CACHE is not None:
            return _STRK_CACHE
        table: dict[str, list[list[tuple[float, float]]]] = {}
        try:
            if _BUILTIN_STRK_PATH.exists():
                raw = json.loads(_BUILTIN_STRK_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for key, strokes in raw.items():
                        ch = None
                        if isinstance(key, str):
                            if key.upper().startswith("U+"):
                                try:
                                    ch = chr(int(key[2:], 16))
                                except (ValueError, OverflowError):
                                    ch = None
                            elif len(key) == 1:
                                ch = key
                        if ch and isinstance(strokes, list):
                            parsed = []
                            for st in strokes:
                                if isinstance(st, list) and len(st) >= 2:
                                    parsed.append([(float(p[0]), float(p[1])) for p in st])
                            if parsed:
                                table[ch] = parsed
        except Exception:
            table = {}
        _STRK_CACHE = table
        return table


# ---------------------------------------------------------------------------
# 跨平台 SQLite 磁盘缓存
# ---------------------------------------------------------------------------

def _default_cache_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "WriterStudio" / "ttf_strokes"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "WriterStudio" / "ttf_strokes"
    xdg = os.environ.get("XDG_CACHE_HOME")
    base_dir = Path(xdg) if xdg else (Path.home() / ".cache")
    return base_dir / "WriterStudio" / "ttf_strokes"


def font_cache_key(font_path: str | Path) -> str:
    """根据字体文件大小与前 64KB + 尾 64KB 内容生成稳定指纹（避免哈希 30MB 大文件耗时）。"""
    p = Path(font_path)
    h = hashlib.sha256()
    try:
        st = p.stat()
        h.update(f"{st.st_size}:{int(st.st_mtime)}:".encode("utf-8"))
        with open(p, "rb") as f:
            h.update(f.read(65536))
            if st.st_size > 131072:
                f.seek(st.st_size - 65536)
                h.update(f.read(65536))
    except OSError:
        h.update(str(p).encode("utf-8"))
    return f"{h.hexdigest()[:12]}_{ALGO_VERSION}"


class TTFStrokeCache:
    """单字体 SQLite 持久化单线字形缓存（线程安全，WAL 模式）。"""

    def __init__(self, font_path: str | Path, cache_dir: Optional[Path] = None) -> None:
        self.key = font_cache_key(font_path)
        self.dir = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
        self.db_path = self.dir / f"{self.key}.sqlite"

    def _conn(self) -> Optional[sqlite3.Connection]:
        db_s = str(self.db_path)
        with _CACHE_LOCK:
            conn = _DB_CONNS.get(db_s)
            if conn is not None:
                return conn
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(db_s, check_same_thread=False, timeout=5.0)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS glyphs ("
                    "  cp INTEGER PRIMARY KEY,"
                    "  advance REAL NOT NULL,"
                    "  strokes_json TEXT NOT NULL,"
                    "  widths_json TEXT NOT NULL"
                    ")"
                )
                conn.commit()
                _DB_CONNS[db_s] = conn
                return conn
            except Exception:
                return None

    def get(self, cp: int) -> Optional[tuple[float, list[list[tuple[float, float]]], list[list[float]]]]:
        conn = self._conn()
        if conn is None:
            return None
        try:
            with _CACHE_LOCK:
                row = conn.execute(
                    "SELECT advance, strokes_json, widths_json FROM glyphs WHERE cp = ?",
                    (int(cp),),
                ).fetchone()
            if row is None:
                return None
            adv = float(row[0])
            raw_s = json.loads(row[1])
            raw_w = json.loads(row[2])
            strokes = [[(float(p[0]), float(p[1])) for p in s] for s in raw_s]
            widths = [[float(w) for w in ws] for ws in raw_w]
            return adv, strokes, widths
        except Exception:
            return None

    def put(
        self,
        cp: int,
        advance: float,
        strokes: list[list[tuple[float, float]]],
        widths: list[list[float]],
    ) -> None:
        conn = self._conn()
        if conn is None:
            return
        try:
            s_json = json.dumps(
                [[[round(x, 2), round(y, 2)] for x, y in s] for s in strokes],
                separators=(",", ":"),
            )
            w_json = json.dumps(
                [[round(w, 2) for w in ws] for ws in widths],
                separators=(",", ":"),
            )
            with _CACHE_LOCK:
                conn.execute(
                    "INSERT OR REPLACE INTO glyphs (cp, advance, strokes_json, widths_json) "
                    "VALUES (?, ?, ?, ?)",
                    (int(cp), float(advance), s_json, w_json),
                )
                conn.commit()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 图像渲染与快速采样
# ---------------------------------------------------------------------------

def _load_pil_font(font_path: str, px_size: int):
    """按线程独立缓存 FreeType 字体句柄，避免跨线程共享非线程安全的 FT_Face。"""
    cache: Optional[OrderedDict] = getattr(_PIL_FONT_TLS, "fonts", None)
    if cache is None:
        cache = OrderedDict()
        _PIL_FONT_TLS.fonts = cache
    key = (str(font_path), int(px_size))
    font = cache.get(key)
    if font is not None:
        cache.move_to_end(key)
        return font
    with _PIL_OPEN_LOCK:
        font = ImageFont.truetype(key[0], key[1])
    cache[key] = font
    while len(cache) > _PIL_TLS_CACHE_MAX:
        cache.popitem(last=False)
    return font


def _render_ttf_glyph(
    char: str,
    font_path: str | Path,
    size: int = CANVAS_SIZE,
    max_dim: float = TARGET_MAX_DIM,
) -> tuple["np.ndarray", "np.ndarray", tuple[int, int, int, int]]:
    """高清渲染单字并居中到画布，返回 (二值掩码, 灰度图, 像素包围盒)。"""
    hi_size = size * 2
    font = _load_pil_font(str(font_path), int(hi_size * 0.72))
    tmp = Image.new("L", (hi_size * 2, hi_size * 2), 0)
    draw = ImageDraw.Draw(tmp)
    draw.text((hi_size // 2, hi_size // 2), char, fill=255, font=font)
    arr = np.array(tmp)
    ys, xs = np.nonzero(arr > 20)
    if len(xs) == 0:
        return (
            np.zeros((size, size), dtype=bool),
            np.zeros((size, size), dtype=np.uint8),
            (0, 0, 0, 0),
        )
    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    crop = arr[y0 : y1 + 1, x0 : x1 + 1]
    cw, ch = crop.shape[1], crop.shape[0]
    scale = max_dim / max(cw, ch)
    nw = max(1, int(round(cw * scale)))
    nh = max(1, int(round(ch * scale)))
    resized = Image.fromarray(crop).resize((nw, nh), Image.Resampling.LANCZOS)
    canvas = Image.new("L", (size, size), 0)
    px = (size - nw) // 2
    py = (size - nh) // 2
    canvas.paste(resized, (px, py))
    gray = np.array(canvas, dtype=np.uint8)
    mask = gray >= GRAY_THRESHOLD
    return mask, gray, (px, py, px + nw, py + nh)


def _sample_scalar(field_arr, x: float, y: float) -> float:
    """极速标量双线性插值。"""
    h, w = field_arr.shape
    if x < 0.0:
        x = 0.0
    elif x > w - 1.001:
        x = w - 1.001
    if y < 0.0:
        y = 0.0
    elif y > h - 1.001:
        y = h - 1.001
    x0 = int(x)
    y0 = int(y)
    fx = x - x0
    fy = y - y0
    v00 = float(field_arr[y0, x0])
    v01 = float(field_arr[y0, x0 + 1])
    v10 = float(field_arr[y0 + 1, x0])
    v11 = float(field_arr[y0 + 1, x0 + 1])
    top = v00 + (v01 - v00) * fx
    bot = v10 + (v11 - v10) * fx
    return top + (bot - top) * fy


def _sample_field(field_arr, pts):
    """纯 NumPy 批量双线性插值。"""
    if len(pts) == 1:
        return np.array([_sample_scalar(field_arr, float(pts[0, 0]), float(pts[0, 1]))], dtype=np.float64)
    h, w = field_arr.shape
    xs = np.clip(pts[:, 0], 0.0, w - 1.001)
    ys = np.clip(pts[:, 1], 0.0, h - 1.001)
    x0 = xs.astype(np.intp)
    y0 = ys.astype(np.intp)
    fx = xs - x0
    fy = ys - y0
    v00 = field_arr[y0, x0]
    v01 = field_arr[y0, x0 + 1]
    v10 = field_arr[y0 + 1, x0]
    v11 = field_arr[y0 + 1, x0 + 1]
    top = v00 + (v01 - v00) * fx
    bot = v10 + (v11 - v10) * fx
    return top + (bot - top) * fy


# ---------------------------------------------------------------------------
# 拓扑骨架图构建、毛刺剪枝、交叉簇合并与切线焊接
# ---------------------------------------------------------------------------

def _build_skeleton_graph(skel):
    """将 8 连通 Guo-Hall 骨架转为无向图，消除直角相邻造成的虚假对角边。"""
    ys, xs = np.nonzero(skel)
    nodes = set(zip(xs.tolist(), ys.tolist()))
    adj: dict[tuple[int, int], set[tuple[int, int]]] = {p: set() for p in nodes}
    ortho = ((1, 0), (-1, 0), (0, 1), (0, -1))
    diag = ((1, 1), (1, -1), (-1, 1), (-1, -1))
    for x, y in nodes:
        for dx, dy in ortho:
            q = (x + dx, y + dy)
            if q in nodes:
                adj[(x, y)].add(q)
                adj[q].add((x, y))
    for x, y in nodes:
        for dx, dy in diag:
            q = (x + dx, y + dy)
            if q not in nodes:
                continue
            if (x + dx, y) in nodes or (x, y + dy) in nodes:
                continue
            adj[(x, y)].add(q)
            adj[q].add((x, y))
    return adj


def _edge_key(a: tuple[int, int], b: tuple[int, int]):
    return (a, b) if a < b else (b, a)


def _polyline_length_tuples(pts: Sequence[tuple[int, int]]) -> float:
    total = 0.0
    for i in range(len(pts) - 1):
        total += math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
    return total


def _extract_branches(adj) -> list[list[tuple[int, int]]]:
    """将无向图中的所有度=2 连续链合并为拓扑分支（保留闭合孤立环）。"""
    visited = set()
    branches: list[list[tuple[int, int]]] = []
    special = [p for p, nbs in adj.items() if len(nbs) != 2]
    for s in special:
        for nb in sorted(adj[s]):
            ek = _edge_key(s, nb)
            if ek in visited:
                continue
            visited.add(ek)
            path = [s, nb]
            prev, cur = s, nb
            while len(adj[cur]) == 2:
                nxts = [q for q in adj[cur] if q != prev]
                if not nxts:
                    break
                nxt = nxts[0]
                ek2 = _edge_key(cur, nxt)
                if ek2 in visited:
                    break
                visited.add(ek2)
                path.append(nxt)
                prev, cur = cur, nxt
            branches.append(path)
    for s in sorted(adj.keys()):
        for nb in sorted(adj[s]):
            ek = _edge_key(s, nb)
            if ek in visited:
                continue
            visited.add(ek)
            path = [s, nb]
            prev, cur = s, nb
            while len(adj[cur]) == 2:
                nxts = [q for q in adj[cur] if q != prev]
                if not nxts:
                    break
                nxt = nxts[0]
                ek2 = _edge_key(cur, nxt)
                if ek2 in visited:
                    break
                visited.add(ek2)
                path.append(nxt)
                prev, cur = cur, nxt
            branches.append(path)
    for s, nbs in adj.items():
        if len(nbs) == 0:
            branches.append([s])
    return branches


def _remove_node(adj, p: tuple[int, int]) -> None:
    if p not in adj:
        return
    for nb in list(adj[p]):
        adj[nb].discard(p)
    del adj[p]


def _prune_spurs_and_tiny_loops(adj, r_in, mask):
    """覆盖感知毛刺剪枝 + 伪小环剪除（保护真短出头与厚实圆肚）。"""
    for _ in range(8):
        changed = False
        for br in _extract_branches(adj):
            if len(br) < 3 or br[0] != br[-1]:
                continue
            peri = _polyline_length_tuples(br)
            if peri < 12.0:
                xs = [p[0] for p in br]
                ys = [p[1] for p in br]
                sub_m = mask[min(ys) : max(ys) + 1, min(xs) : max(xs) + 1]
                has_hole = bool(np.any(~sub_m)) and (peri >= 7.0)
                if not has_hole:
                    best_i = 0
                    best_r = 1e9
                    for i in range(len(br) - 1):
                        u, v = br[i], br[i + 1]
                        rv = float(r_in[u[1], u[0]]) + float(r_in[v[1], v[0]])
                        if rv < best_r:
                            best_r = rv
                            best_i = i
                    u, v = br[best_i], br[best_i + 1]
                    adj[u].discard(v)
                    adj[v].discard(u)
                    changed = True
                    break
        if not changed:
            break

    for _ in range(12):
        branches = _extract_branches(adj)
        to_prune: list[list[tuple[int, int]]] = []
        for br in branches:
            if len(br) < 2 or br[0] == br[-1]:
                continue
            d0 = len(adj.get(br[0], ()))
            d1 = len(adj.get(br[-1], ()))
            if d0 == 1 and d1 >= 3:
                end_p, junc_p = br[0], br[-1]
                interior = br[:-1]
                from_junc = br[::-1]
            elif d1 == 1 and d0 >= 3:
                end_p, junc_p = br[-1], br[0]
                interior = br[1:]
                from_junc = br
            else:
                continue

            length = _polyline_length_tuples(br)
            r_j = max(float(r_in[junc_p[1], junc_p[0]]), 1.5)
            r_e = float(r_in[end_p[1], end_p[0]])
            euclid = math.hypot(end_p[0] - junc_p[0], end_p[1] - junc_p[1])

            if length > 1.75 * r_j + 2.0 and euclid > 1.35 * r_j + 2.0:
                continue
            # 实心粗圆肚/逗号尾不可当毛刺剪掉
            if r_e >= 10.0 and length >= 0.75 * r_j:
                continue

            protrusion = euclid + r_e - r_j
            if length <= 1.35 * r_j or euclid <= 1.20 * r_j + 1.5:
                if protrusion >= 1.8 and len(adj[junc_p]) == 3:
                    other_nbs = [nb for nb in adj[junc_p] if nb != from_junc[1]]
                    if len(other_nbs) == 2:
                        vb = np.array([end_p[0] - junc_p[0], end_p[1] - junc_p[1]], dtype=np.float64)
                        vb_n = float(np.linalg.norm(vb))
                        v1 = np.array([other_nbs[0][0] - junc_p[0], other_nbs[0][1] - junc_p[1]], dtype=np.float64)
                        v2 = np.array([other_nbs[1][0] - junc_p[0], other_nbs[1][1] - junc_p[1]], dtype=np.float64)
                        v1_n, v2_n = float(np.linalg.norm(v1)), float(np.linalg.norm(v2))
                        if vb_n > 1e-4 and v1_n > 1e-4 and v2_n > 1e-4:
                            vb /= vb_n
                            v1 /= v1_n
                            v2 /= v2_n
                            if min(float(np.dot(vb, v1)), float(np.dot(vb, v2))) < -0.68:
                                continue
                to_prune.append(interior)

        if not to_prune:
            break
        for interior in to_prune:
            for p in interior:
                _remove_node(adj, p)

    branches_after = _extract_branches(adj)
    has_substantial = any(len(b) >= 3 for b in branches_after)
    for br in branches_after:
        if len(br) == 1:
            p = br[0]
            if has_substantial and float(r_in[p[1], p[0]]) < 2.2:
                _remove_node(adj, p)
        elif len(br) == 2 and len(adj.get(br[0], ())) == 1 and len(adj.get(br[1], ())) == 1:
            if has_substantial and _polyline_length_tuples(br) < 2.0 and float(r_in[br[0][1], br[0][0]]) < 2.2:
                _remove_node(adj, br[0])
                _remove_node(adj, br[1])

    for p in list(adj.keys()):
        adj[p].discard(p)
    return adj


class _UnionFind:
    def __init__(self, items):
        self.parent = {x: x for x in items}

    def find(self, x):
        p = self.parent[x]
        while p != self.parent[p]:
            self.parent[p] = self.parent[self.parent[p]]
            p = self.parent[p]
        return p

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _branch_width_est(pts, r_in) -> float:
    if len(pts) == 0:
        return 6.0
    mid = pts[1:-1] if len(pts) >= 5 else pts
    rs = _sample_field(r_in, mid)
    return float(max(2.0 * np.median(rs), 2.0))


def _fit_stub_tangent_to_cluster(pts):
    n = len(pts)
    if n < 2:
        return pts[-1].copy(), np.array([1.0, 0.0], dtype=np.float64)
    acc = 0.0
    start_idx = max(0, n - 2)
    for i in range(n - 2, -1, -1):
        acc += float(np.linalg.norm(pts[i + 1] - pts[i]))
        start_idx = i
        if acc >= 14.0:
            break
    sub = pts[start_idx:]
    if len(sub) >= 3:
        mean_p = sub.mean(axis=0)
        centered = sub - mean_p
        _, eigvecs = np.linalg.eigh(centered.T @ centered)
        v = eigvecs[:, 1]
        if np.dot(v, sub[-1] - sub[0]) < 0:
            v = -v
        norm = float(np.linalg.norm(v))
        d_vec = v / norm if norm > 1e-6 else np.array([1.0, 0.0])
    else:
        v = pts[-1] - pts[0]
        norm = float(np.linalg.norm(v))
        d_vec = v / norm if norm > 1e-6 else np.array([1.0, 0.0])
    return pts[-1].copy(), d_vec


def _trim_branch_end(pts, trim_len: float):
    if len(pts) <= 2 or trim_len <= 0.1:
        return pts.copy()
    acc = 0.0
    cut = len(pts) - 1
    for i in range(len(pts) - 1, 0, -1):
        d = float(np.linalg.norm(pts[i] - pts[i - 1]))
        if acc + d >= trim_len:
            rem = trim_len - acc
            if d > 1e-6 and i >= 1:
                t = rem / d
                new_end = pts[i] + (pts[i - 1] - pts[i]) * t
                res = np.vstack([pts[:i], new_end[None, :]])
                if len(res) >= 2:
                    return res
            cut = i
            break
        acc += d
        cut = i - 1
    cut = max(1, cut)
    return pts[: cut + 1].copy()


def _cubic_hermite(p0, d0, p1, d1_into_bridge, step: float = 2.8):
    chord = float(np.linalg.norm(p1 - p0))
    if chord < 1e-4:
        return np.vstack([p0, p1])
    handle = chord * 0.45
    t0 = d0 * handle
    t1 = (-d1_into_bridge) * handle
    n_seg = max(2, int(math.ceil(chord / step)))
    out = []
    for i in range(n_seg + 1):
        s = i / n_seg
        s2 = s * s
        s3 = s2 * s
        q = (
            (2 * s3 - 3 * s2 + 1) * p0
            + (s3 - 2 * s2 + s) * t0
            + (-2 * s3 + 3 * s2) * p1
            + (s3 - s2) * t1
        )
        out.append(q)
    return np.array(out, dtype=np.float64)


def _cluster_and_weld_strokes(adj, r_in, mask):
    """合并交叉簇（多重边保护 + 严格短桥阈值）并焊接共线支路。"""
    branches = _extract_branches(adj)
    if not branches:
        return []
    junction_nodes = {p for p, nbs in adj.items() if len(nbs) >= 3}
    uf = _UnionFind(junction_nodes)

    pair_counts: dict[tuple[tuple[int, int], tuple[int, int]], int] = {}
    for br in branches:
        if len(br) < 2:
            continue
        u, v = br[0], br[-1]
        if u in junction_nodes and v in junction_nodes and u != v:
            pk = (u, v) if u < v else (v, u)
            pair_counts[pk] = pair_counts.get(pk, 0) + 1

    internal_bridge_idx: set[int] = set()
    for bi, br in enumerate(branches):
        if len(br) < 2:
            continue
        u, v = br[0], br[-1]
        if u in junction_nodes and v in junction_nodes and u != v:
            pk = (u, v) if u < v else (v, u)
            if pair_counts.get(pk, 0) >= 2:
                continue
            length = _polyline_length_tuples(br)
            r_u = max(float(r_in[u[1], u[0]]), 1.5)
            r_v = max(float(r_in[v[1], v[0]]), 1.5)
            r_max = max(r_u, r_v)
            if length <= min(1.55 * r_max + 1.5, 9.5) and length <= r_u + r_v + 2.0:
                uf.union(u, v)
                internal_bridge_idx.add(bi)

    clusters: dict[tuple[int, int], dict] = {}
    for jn in junction_nodes:
        rt = uf.find(jn)
        clusters.setdefault(rt, {"nodes": [], "bridges": []})["nodes"].append(jn)
    for bi in internal_bridge_idx:
        rt = uf.find(branches[bi][0])
        clusters[rt]["bridges"].extend(branches[bi])
    for cdata in clusters.values():
        all_c_pts = list(set(cdata["nodes"] + cdata["bridges"]))
        arr = np.array(all_c_pts, dtype=np.float64)
        cdata["center"] = arr.mean(axis=0)
        cdata["radius"] = float(max(max(r_in[p[1], p[0]] for p in cdata["nodes"]), 2.0))

    ext_branches = []
    ext_ends = []
    ext_closed = []
    for bi, br in enumerate(branches):
        if bi in internal_bridge_idx or len(br) < 2:
            continue
        arr = np.array(br, dtype=np.float64)
        u, v = br[0], br[-1]
        is_closed = (u == v) and (u not in junction_nodes)
        c0 = uf.find(u) if u in junction_nodes else None
        c1 = uf.find(v) if v in junction_nodes else None
        ext_branches.append(arr)
        ext_ends.append((c0, c1))
        ext_closed.append(is_closed)
    if not ext_branches:
        return []

    trimmed_branches = [b.copy() for b in ext_branches]
    cluster_stubs: dict[tuple[int, int], list[dict]] = {rt: [] for rt in clusters}
    for ei, (c0, c1) in enumerate(ext_ends):
        pts = trimmed_branches[ei]
        total_len = float(np.sum(np.linalg.norm(np.diff(pts, axis=0), axis=1)))
        if total_len < 1e-4:
            continue
        max_frac = 0.28 if (c0 is not None and c1 is not None) else 0.38
        if c0 is not None:
            t_len = min(0.75 * clusters[c0]["radius"], total_len * max_frac)
            trimmed_branches[ei] = _trim_branch_end(trimmed_branches[ei][::-1], t_len)[::-1]
        if c1 is not None:
            t_len = min(0.75 * clusters[c1]["radius"], total_len * max_frac)
            trimmed_branches[ei] = _trim_branch_end(trimmed_branches[ei], t_len)

    for ei, (c0, c1) in enumerate(ext_ends):
        pts = trimmed_branches[ei]
        w_est = _branch_width_est(pts, r_in)
        if c0 is not None:
            p_end, d_to_c = _fit_stub_tangent_to_cluster(pts[::-1])
            cluster_stubs[c0].append({"key": (ei, 0), "pos": p_end, "dir": d_to_c, "width": w_est})
        if c1 is not None:
            p_end, d_to_c = _fit_stub_tangent_to_cluster(pts)
            cluster_stubs[c1].append({"key": (ei, 1), "pos": p_end, "dir": d_to_c, "width": w_est})

    pairings = {}
    t_join_stubs = set()
    t_join_ext = {}
    mask_f = mask.astype(np.float64)

    for rt, stubs in cluster_stubs.items():
        if not stubs:
            continue
        r_c = clusters[rt]["radius"]
        center = clusters[rt]["center"]
        m = len(stubs)
        candidates = []
        for i in range(m):
            for j in range(i + 1, m):
                sa, sb = stubs[i], stubs[j]
                if sa["key"][0] == sb["key"][0]:
                    continue
                cos_val = float(np.clip(np.dot(sa["dir"], -sb["dir"]), -1.0, 1.0))
                angle_deg = math.degrees(math.acos(cos_val))
                if angle_deg > 52.0:
                    continue
                avg_dir = sa["dir"] - sb["dir"]
                an = float(np.linalg.norm(avg_dir))
                if an < 1e-6:
                    continue
                avg_dir /= an
                n_perp = np.array([-avg_dir[1], avg_dir[0]])
                vec_ab = sb["pos"] - sa["pos"]
                if float(np.dot(vec_ab, avg_dir)) < -2.0:
                    continue
                d_perp = abs(float(np.dot(vec_ab, n_perp)))
                perp_cap = max(1.18 * r_c, 5.5)
                if d_perp > perp_cap:
                    continue
                w_diff = abs(sa["width"] - sb["width"]) / max(sa["width"], sb["width"], 1.0)
                cost = (angle_deg / 40.0) * 1.4 + (d_perp / perp_cap) * 1.1 + w_diff * 0.45
                candidates.append((cost, i, j))
        candidates.sort(key=lambda x: x[0])
        matched = set()
        for _, i, j in candidates:
            if i in matched or j in matched:
                continue
            sa, sb = stubs[i], stubs[j]
            bridge = _cubic_hermite(sa["pos"], sa["dir"], sb["pos"], sb["dir"], step=2.8)
            if np.any(_sample_field(mask_f, bridge) < 0.4):
                continue
            matched.add(i)
            matched.add(j)
            pairings[sa["key"]] = (sb["key"], bridge)
            pairings[sb["key"]] = (sa["key"], bridge[::-1])

        anchor_pts = [center]
        for i in matched:
            sa = stubs[i]
            if sa["key"] in pairings:
                anchor_pts.extend(pairings[sa["key"]][1])
        anchor_arr = np.array(anchor_pts, dtype=np.float64)
        for i in range(m):
            if i in matched:
                continue
            sa = stubs[i]
            dists = np.linalg.norm(anchor_arr - sa["pos"], axis=1)
            best_target = center
            best_score = 1e9
            for k in range(len(anchor_arr)):
                q = anchor_arr[k]
                v = q - sa["pos"]
                dist = float(dists[k])
                if dist > max(2.0 * r_c + 2.0, 9.0):
                    continue
                proj = float(np.dot(v, sa["dir"]))
                if proj < -0.5:
                    continue
                perp = float(np.linalg.norm(v - sa["dir"] * proj))
                sc = perp * 2.0 + abs(dist - r_c * 0.8) * 0.35
                if sc < best_score:
                    best_score = sc
                    best_target = q
            ext_seg = _cubic_hermite(sa["pos"], sa["dir"], best_target, -sa["dir"], step=2.8)
            if np.any(_sample_field(mask_f, ext_seg) < 0.4):
                ext_seg = np.vstack([sa["pos"], center])
            t_join_stubs.add(sa["key"])
            t_join_ext[sa["key"]] = ext_seg

    used_ext = set()
    assembled = []

    def build_chain(start_ei: int, start_side: int):
        chain_pts = []
        chain_junc = []
        cur_ei = start_ei
        enter_side = start_side
        t0_flag = (start_ei, start_side) in t_join_stubs
        t1_flag = False
        if t0_flag and (start_ei, start_side) in t_join_ext:
            seg = t_join_ext[(start_ei, start_side)][::-1]
            for q in seg[:-1]:
                chain_pts.append(q)
                chain_junc.append(True)
        while True:
            used_ext.add(cur_ei)
            pts = trimmed_branches[cur_ei] if enter_side == 0 else trimmed_branches[cur_ei][::-1]
            for q in pts:
                chain_pts.append(q)
                chain_junc.append(False)
            exit_side = 1 - enter_side
            exit_key = (cur_ei, exit_side)
            if exit_key in pairings:
                partner_key, bridge = pairings[exit_key]
                p_ei, p_side = partner_key
                if p_ei in used_ext:
                    break
                for q in bridge[1:-1]:
                    chain_pts.append(q)
                    chain_junc.append(True)
                cur_ei = p_ei
                enter_side = p_side
            else:
                if exit_key in t_join_stubs and exit_key in t_join_ext:
                    t1_flag = True
                    for q in t_join_ext[exit_key][1:]:
                        chain_pts.append(q)
                        chain_junc.append(True)
                break
        return np.array(chain_pts, dtype=np.float64), np.array(chain_junc, dtype=bool), (t0_flag, t1_flag)

    for ei in range(len(ext_branches)):
        if ei in used_ext or ext_closed[ei]:
            continue
        if (ei, 0) not in pairings:
            assembled.append(build_chain(ei, 0))
        elif (ei, 1) not in pairings:
            assembled.append(build_chain(ei, 1))
    for ei in range(len(ext_branches)):
        if ei in used_ext:
            continue
        if ext_closed[ei]:
            pts = trimmed_branches[ei]
            assembled.append((pts, np.zeros(len(pts), dtype=bool), (False, False)))
            used_ext.add(ei)
        else:
            assembled.append(build_chain(ei, 0))
    return assembled


# ---------------------------------------------------------------------------
# 平滑、防越界、测宽、顿笔重塑与真掩码闭环精修
# ---------------------------------------------------------------------------

def _polyline_tangents(pts):
    n = len(pts)
    if n == 0:
        return np.zeros((0, 2), dtype=np.float64)
    if n == 1:
        return np.array([[1.0, 0.0]], dtype=np.float64)
    t = np.zeros_like(pts, dtype=np.float64)
    t[0] = pts[1] - pts[0]
    t[-1] = pts[-1] - pts[-2]
    if n > 2:
        t[1:-1] = pts[2:] - pts[:-2]
    norms = np.linalg.norm(t, axis=1, keepdims=True)
    return t / np.where(norms < 1e-8, 1.0, norms)


def _pick_sharpest(pts, cum, group: list[int], win: float) -> int:
    best_i = group[0]
    best_c = 2.0
    for i in group:
        si = cum[i]
        i0 = int(np.searchsorted(cum, max(0.0, si - win)))
        i1 = int(np.searchsorted(cum, min(cum[-1], si + win)))
        v1 = pts[i] - pts[i0]
        v2 = pts[i1] - pts[i]
        n1, n2 = float(np.linalg.norm(v1)), float(np.linalg.norm(v2))
        if n1 < 1e-6 or n2 < 1e-6:
            continue
        c = float(np.dot(v1, v2) / (n1 * n2))
        if c < best_c:
            best_c = c
            best_i = i
    return best_i


def _detect_corners(pts, angle_deg: float = 32.0):
    n = len(pts)
    corners = np.zeros(n, dtype=bool)
    if n < 4:
        return corners
    cos_thr = math.cos(math.radians(angle_deg))
    cum = np.concatenate([[0.0], np.cumsum(np.linalg.norm(np.diff(pts, axis=0), axis=1))])
    win = 5.0
    for i in range(1, n - 1):
        si = cum[i]
        i0 = int(np.searchsorted(cum, max(0.0, si - win)))
        i1 = int(np.searchsorted(cum, min(cum[-1], si + win)))
        if i0 == i or i1 == i:
            continue
        v1 = pts[i] - pts[i0]
        v2 = pts[i1] - pts[i]
        n1, n2 = float(np.linalg.norm(v1)), float(np.linalg.norm(v2))
        if n1 < 2.2 or n2 < 2.2:
            continue
        if float(np.clip(np.dot(v1, v2) / (n1 * n2), -1.0, 1.0)) < cos_thr:
            corners[i] = True
    if np.any(corners):
        idxs = np.nonzero(corners)[0]
        kept = np.zeros(n, dtype=bool)
        group = [int(idxs[0])]
        for idx in idxs[1:]:
            if cum[idx] - cum[group[-1]] <= 8.0:
                group.append(int(idx))
            else:
                kept[_pick_sharpest(pts, cum, group, win)] = True
                group = [int(idx)]
        kept[_pick_sharpest(pts, cum, group, win)] = True
        corners = kept
    return corners


def _resample_with_flags(pts, in_junc, step: float = 3.0):
    if len(pts) < 2:
        return pts.copy(), in_junc.copy(), np.zeros(len(pts), dtype=bool)
    keep_p = [pts[0]]
    keep_j = [bool(in_junc[0])]
    for i in range(1, len(pts)):
        if float(np.linalg.norm(pts[i] - keep_p[-1])) > 1e-3:
            keep_p.append(pts[i])
            keep_j.append(bool(in_junc[i]))
    pts = np.array(keep_p, dtype=np.float64)
    in_junc = np.array(keep_j, dtype=bool)
    if len(pts) < 2:
        return pts, in_junc, np.zeros(len(pts), dtype=bool)
    corners_raw = _detect_corners(pts, angle_deg=32.0) & (~in_junc)
    splits = sorted({0, *np.nonzero(corners_raw)[0].tolist(), len(pts) - 1})
    out_p, out_j, out_c = [], [], []
    for si in range(len(splits) - 1):
        a, b = splits[si], splits[si + 1]
        sub = pts[a : b + 1]
        sub_j = in_junc[a : b + 1].astype(np.float64)
        lens = np.linalg.norm(np.diff(sub, axis=0), axis=1)
        cum = np.concatenate([[0.0], np.cumsum(lens)])
        tot = float(cum[-1])
        n_seg = max(1, int(round(tot / step)))
        s_grid = np.linspace(0.0, tot, n_seg + 1)
        seg_pts = np.column_stack([np.interp(s_grid, cum, sub[:, 0]), np.interp(s_grid, cum, sub[:, 1])])
        js = np.interp(s_grid, cum, sub_j) > 0.35
        if si == 0:
            out_p.extend(seg_pts)
            out_j.extend(js.tolist())
            out_c.extend([False] * len(seg_pts))
        else:
            out_c[-1] = True
            out_p.extend(seg_pts[1:])
            out_j.extend(js[1:].tolist())
            out_c.extend([False] * (len(seg_pts) - 1))
    return np.array(out_p, dtype=np.float64), np.array(out_j, dtype=bool), np.array(out_c, dtype=bool)


def _smooth_preserve_corners(pts, corners, iters: int = 3):
    n = len(pts)
    if n < 3:
        return pts.copy()
    cur = pts.copy()
    is_closed = float(np.linalg.norm(cur[0] - cur[-1])) < 1.5 and n >= 5
    step_gain = np.ones(n, dtype=np.float64)
    for i in range(n):
        if corners[i]:
            step_gain[i] = 0.0
            if i > 0:
                step_gain[i - 1] = min(step_gain[i - 1], 0.45)
            if i + 1 < n:
                step_gain[i + 1] = min(step_gain[i + 1], 0.45)
    for _ in range(iters):
        for w_step in (0.33, -0.34):
            nxt = cur.copy()
            for i in range(1, n - 1):
                g = step_gain[i]
                if g == 0.0:
                    continue
                nxt[i] = cur[i] + (w_step * g) * (0.5 * (cur[i - 1] + cur[i + 1]) - cur[i])
            if is_closed and step_gain[0] > 0.0:
                nxt[0] = cur[0] + (w_step * step_gain[0]) * (0.5 * (cur[-2] + cur[1]) - cur[0])
                nxt[-1] = nxt[0]
            cur = nxt
    return cur


def _pull_inside_mask(pts, mask, r_in, nearest_idx=None):
    out = pts.copy()
    h, w = mask.shape
    mask_f = mask.astype(np.float64)
    iy_ix = nearest_idx
    for i in range(len(out)):
        px = float(out[i, 0])
        py = float(out[i, 1])
        x = max(0, min(w - 1, int(round(px))))
        y = max(0, min(h - 1, int(round(py))))
        if not mask[y, x] or _sample_scalar(mask_f, px, py) < 0.5:
            if iy_ix is None:
                _, iy_ix = distance_transform_edt(~mask, return_indices=True)
            iy, ix = iy_ix
            out[i, 0] = float(ix[y, x])
            out[i, 1] = float(iy[y, x])
    return out


def _ray_to_edge(gray_f, origin, direction, max_dist: float = 20.0, step: float = 0.35, thr: float = GRAY_THRESHOLD) -> float:
    h, w = gray_f.shape
    ox, oy = float(origin[0]), float(origin[1])
    dx, dy = float(direction[0]), float(direction[1])
    prev_val = _sample_scalar(gray_f, ox, oy)
    if prev_val < thr:
        return 0.0
    d = step
    w_lim, h_lim = w - 1.0, h - 1.0
    while d <= max_dist:
        qx, qy = ox + dx * d, oy + dy * d
        if qx < 0.0 or qx >= w_lim or qy < 0.0 or qy >= h_lim:
            return d - step
        val = _sample_scalar(gray_f, qx, qy)
        if val < thr:
            t = (prev_val - thr) / max(prev_val - val, 1e-6)
            return (d - step) + t * step
        prev_val = val
        d += step
    return max_dist


def _ray_dist_to_outside(mask_f, origin, direction, max_d: float = 14.0, step: float = 0.25) -> float:
    ox, oy = float(origin[0]), float(origin[1])
    dx, dy = float(direction[0]), float(direction[1])
    v0 = _sample_scalar(mask_f, ox, oy)
    if v0 < 0.5:
        return 0.0
    d = step
    while d <= max_d:
        v = _sample_scalar(mask_f, ox + dx * d, oy + dy * d)
        if v < 0.5:
            t = (v0 - 0.5) / max(v0 - v, 1e-6)
            return (d - step) + t * step
        v0 = v
        d += step
    return max_d


def _segment_all_in_mask(p0, p1, mask) -> bool:
    h, w = mask.shape
    dist = float(np.linalg.norm(p1 - p0))
    steps = max(2, int(math.ceil(dist / 1.0)))
    for k in range(steps + 1):
        t = k / steps
        x = max(0, min(w - 1, int(round(p0[0] + (p1[0] - p0[0]) * t))))
        y = max(0, min(h - 1, int(round(p0[1] + (p1[1] - p0[1]) * t))))
        if not mask[y, x]:
            return False
    return True


def _extend_free_endpoints(pts, widths, in_junc, corners, gray, t_flags, max_w_cap: float, ray_max: float):
    n = len(pts)
    if n < 2 or (float(np.linalg.norm(pts[0] - pts[-1])) < 1.5 and n >= 5):
        return pts.copy(), widths.copy(), in_junc.copy(), corners.copy()
    gray_f = gray.astype(np.float64)
    p_list, w_list, j_list, c_list = list(pts), list(widths), list(in_junc), list(corners)
    for is_front, is_t in ((True, t_flags[0]), (False, t_flags[1])):
        if is_t or len(p_list) < 2:
            continue
        p = p_list[0] if is_front else p_list[-1]
        in_idx = min(2, len(p_list) - 1) if is_front else max(0, len(p_list) - 3)
        v = p - p_list[in_idx]
        vl = float(np.linalg.norm(v))
        if vl < 1e-5:
            continue
        t_out = v / vl
        n_perp = np.array([-t_out[1], t_out[0]])
        w_end = float(w_list[0] if is_front else w_list[-1])
        r_cap = 0.50 * w_end
        d_edge = _ray_to_edge(gray_f, p, t_out, max_dist=ray_max, step=0.3)
        if d_edge <= 0.05:
            new_p = p - t_out * (r_cap + 0.1)
            if is_front:
                p_list[0] = new_p
            else:
                p_list[-1] = new_p
        elif d_edge < r_cap - 0.15:
            new_p = p + t_out * (d_edge - r_cap)
            if is_front:
                p_list[0] = new_p
            else:
                p_list[-1] = new_p
        elif d_edge > r_cap + 0.45:
            body_w = float(np.median(w_list))
            extra_pts, extra_ws = [], []
            cur_p = p
            remain = min(d_edge, max(14.0, ray_max * 0.7))
            traveled = 0.0
            while traveled + 1.8 < remain:
                nxt_p = cur_p + t_out * 2.0
                if _sample_scalar(gray_f, float(nxt_p[0]), float(nxt_p[1])) < GRAY_THRESHOLD:
                    break
                dl = _ray_to_edge(gray_f, nxt_p, n_perp, max_dist=ray_max, step=0.3)
                dr = _ray_to_edge(gray_f, nxt_p, -n_perp, max_dist=ray_max, step=0.3)
                wq = dl + dr
                if wq > max(body_w * 1.45, w_end * 1.6):
                    break
                d_rem = _ray_to_edge(gray_f, nxt_p, t_out, max_dist=ray_max, step=0.3)
                wq_clamped = float(np.clip(wq * 0.96, 1.2, min(max(body_w * 1.25, 2.0), max_w_cap)))
                if d_rem <= 0.50 * wq_clamped + 0.4:
                    extra_pts.append(nxt_p + t_out * (d_rem - 0.50 * wq_clamped))
                    extra_ws.append(wq_clamped)
                    break
                extra_pts.append(nxt_p)
                extra_ws.append(wq_clamped)
                cur_p = nxt_p
                traveled += 2.0
            if not extra_pts:
                new_p = p + t_out * min(d_edge - r_cap, max(6.0, r_cap * 0.8))
                if is_front:
                    p_list[0] = new_p
                else:
                    p_list[-1] = new_p
            elif is_front:
                p_list = list(reversed(extra_pts)) + p_list
                w_list = list(reversed(extra_ws)) + w_list
                j_list = [False] * len(extra_pts) + j_list
                c_list = [False] * len(extra_pts) + c_list
            else:
                p_list = p_list + extra_pts
                w_list = w_list + extra_ws
                j_list = j_list + [False] * len(extra_pts)
                c_list = c_list + [False] * len(extra_pts)
    return (
        np.array(p_list, dtype=np.float64),
        np.array(w_list, dtype=np.float64),
        np.array(j_list, dtype=bool),
        np.array(c_list, dtype=bool),
    )


def _measure_widths_clean(pts, in_junc, gray, r_in, mask, nearest_idx=None, max_w_cap: float = 24.0, ray_max: float = 20.0):
    n = len(pts)
    if n == 0:
        return pts, np.zeros(0), np.zeros(0, dtype=bool)
    gray_f = gray.astype(np.float64)
    tans = _polyline_tangents(pts)
    normals = np.column_stack([-tans[:, 1], tans[:, 0]])
    d_left = np.zeros(n, dtype=np.float64)
    d_right = np.zeros(n, dtype=np.float64)
    raw_w = np.zeros(n, dtype=np.float64)
    edt_w = 2.0 * _sample_field(r_in, pts)
    for i in range(n):
        dl = _ray_to_edge(gray_f, pts[i], normals[i], max_dist=ray_max, step=0.35)
        dr = _ray_to_edge(gray_f, pts[i], -normals[i], max_dist=ray_max, step=0.35)
        d_left[i], d_right[i], raw_w[i] = dl, dr, dl + dr
    near_topo = in_junc.copy()
    if n >= 2:
        near_topo[:-1] |= in_junc[1:]
        near_topo[1:] |= in_junc[:-1]
    non_j = (~near_topo) & (raw_w >= 1.2) & (raw_w <= max_w_cap)
    med_w = max(float(np.median(raw_w[non_j])) if np.any(non_j) else float(np.median(np.clip(edt_w, 2.0, max_w_cap))), 2.0)
    is_junc_w = near_topo.copy()
    for i in range(n):
        if near_topo[i]:
            if raw_w[i] > med_w * 1.48 or max(d_left[i], d_right[i]) > med_w * 0.92:
                is_junc_w[i] = True
        else:
            side_cap = max(2.1 * float(edt_w[i]) * 0.5, med_w * 1.45)
            if raw_w[i] > min(2.3 * med_w, max_w_cap) or max(d_left[i], d_right[i]) > side_cap:
                is_junc_w[i] = True
    if n >= 2:
        if not near_topo[0] and raw_w[0] < med_w * 1.45:
            is_junc_w[0] = False
        if not near_topo[-1] and raw_w[-1] < med_w * 1.45:
            is_junc_w[-1] = False
    out_pts = pts.copy()
    if n >= 3:
        shifts = np.zeros((n, 2), dtype=np.float64)
        for i in range(1, n - 1):
            if not is_junc_w[i]:
                shifts[i] = normals[i] * (0.60 * float(np.clip(0.5 * (d_left[i] - d_right[i]), -1.8, 1.8)))
        sm_shifts = shifts.copy()
        for i in range(1, n - 1):
            sm_shifts[i] = 0.25 * shifts[i - 1] + 0.50 * shifts[i] + 0.25 * shifts[i + 1]
        out_pts[1:-1] = pts[1:-1] + sm_shifts[1:-1]
        out_pts = _pull_inside_mask(out_pts, mask, r_in, nearest_idx=nearest_idx)
    widths = raw_w.copy()
    bad = is_junc_w | (widths < 0.8) | (widths > min(med_w * 2.3, max_w_cap))
    good_idx = np.nonzero(~bad)[0]
    if len(good_idx) >= 2:
        widths[bad] = np.interp(np.nonzero(bad)[0], good_idx, widths[good_idx])
    elif len(good_idx) == 1:
        widths[bad] = widths[good_idx[0]]
    else:
        widths = np.clip(edt_w, 1.4, med_w * 1.25)
    widths *= 0.97
    if n >= 3:
        sm = widths.copy()
        for i in range(1, n - 1):
            sm[i] = 0.20 * widths[i - 1] + 0.60 * widths[i] + 0.20 * widths[i + 1]
        widths = sm
        if 0.8 <= raw_w[0] < widths[1] * 0.88:
            widths[0] = min(widths[0], raw_w[0] * 0.97)
        if 0.8 <= raw_w[-1] < widths[-2] * 0.88:
            widths[-1] = min(widths[-1], raw_w[-1] * 0.97)
    return out_pts, np.clip(widths, 1.2, min(max(med_w * 2.25, 2.5), max_w_cap)), is_junc_w


def _render_variable_width_mask(strokes: Sequence[_StrokeResult], size: int = CANVAS_SIZE):
    img = np.zeros((size, size), dtype=np.uint8)
    for st in strokes:
        pts, ws = st.points, st.widths
        n = len(pts)
        if n == 0:
            continue
        if n == 1:
            cv2.circle(img, (int(round(pts[0, 0])), int(round(pts[0, 1]))), max(1, int(round(ws[0] * 0.5))), 255, -1)
            continue
        for i in range(n - 1):
            p0, p1 = pts[i], pts[i + 1]
            w0, w1 = float(ws[i]), float(ws[i + 1])
            dx, dy = float(p1[0] - p0[0]), float(p1[1] - p0[1])
            seg_l = math.hypot(dx, dy)
            steps = max(1, int(math.ceil(seg_l / max(0.75, 0.22 * min(w0, w1)))))
            inv_s = 1.0 / steps
            x0_4, y0_4 = float(p0[0]) * 4.0, float(p0[1]) * 4.0
            dx_4, dy_4 = dx * 4.0 * inv_s, dy * 4.0 * inv_s
            r0_4, dr_4 = w0 * 2.0, (w1 - w0) * 2.0 * inv_s
            for k in range(steps + 1):
                cv2.circle(img, (int(round(x0_4 + dx_4 * k)), int(round(y0_4 + dy_4 * k))), max(1, int(round(r0_4 + dr_4 * k))), 255, -1, shift=2)
    return img > 127


def _reshape_corner_duns(strokes: list[_StrokeResult], mask, r_in) -> list[_StrokeResult]:
    h, w = mask.shape
    out: list[_StrokeResult] = []
    for st in strokes:
        pts, ws = st.points.copy(), st.widths.copy()
        corners, in_junc, is_jw = st.corners.copy(), st.in_junction.copy(), st.is_junction_width.copy()
        n = len(pts)
        if n < 3:
            out.append(_StrokeResult(pts, ws, corners, in_junc, is_jw))
            continue
        for i in range(1, n - 1):
            if in_junc[i]:
                continue
            p_prev, p_cur, p_next = pts[i - 1], pts[i], pts[i + 1]
            v1, v2 = p_cur - p_prev, p_next - p_cur
            n1, n2 = float(np.linalg.norm(v1)), float(np.linalg.norm(v2))
            if n1 < 1.5 or n2 < 1.5:
                continue
            if not corners[i] and float(np.clip(np.dot(v1, v2) / (n1 * n2), -1.0, 1.0)) > 0.90:
                continue
            out_vec = p_cur - 0.5 * (p_prev + p_next)
            on = float(np.linalg.norm(out_vec))
            if on < 1e-4:
                continue
            out_dir = out_vec / on
            r_cur = _sample_scalar(r_in, float(p_cur[0]), float(p_cur[1]))
            r_search = min(max(r_cur * 1.35, 5.5), 9.5)
            cx0, cy0 = int(round(p_cur[0])), int(round(p_cur[1]))
            rad_i = int(math.ceil(r_search))
            best_q, best_r, best_score = None, r_cur, r_cur
            for dy in range(-rad_i, rad_i + 1):
                yy = cy0 + dy
                if yy < 0 or yy >= h:
                    continue
                for dx in range(-rad_i, rad_i + 1):
                    xx = cx0 + dx
                    if xx < 0 or xx >= w or not mask[yy, xx]:
                        continue
                    dist = math.hypot(xx - p_cur[0], yy - p_cur[1])
                    if dist > r_search or dist < 0.5:
                        continue
                    if (xx - p_cur[0]) * out_dir[0] + (yy - p_cur[1]) * out_dir[1] < -0.5:
                        continue
                    rv = float(r_in[yy, xx])
                    if rv <= r_cur + 0.30:
                        continue
                    score = rv - 0.14 * dist
                    if score > best_score:
                        q_cand = np.array([float(xx), float(yy)], dtype=np.float64)
                        u1, u2 = q_cand - p_prev, p_next - q_cand
                        un1, un2 = float(np.linalg.norm(u1)), float(np.linalg.norm(u2))
                        if un1 < 1.2 or un2 < 1.2 or float(np.dot(u1, u2) / (un1 * un2)) < -0.55:
                            continue
                        if _segment_all_in_mask(p_prev, q_cand, mask) and _segment_all_in_mask(q_cand, p_next, mask):
                            best_score, best_r, best_q = score, rv, q_cand
            if best_q is not None and best_r > r_cur + 0.35:
                pts[i] = best_q
                ws[i] = max(float(ws[i]), 2.0 * best_r * 0.96)
                is_jw[i] = False
                corners[i] = True
                for nb_idx, anchor_idx in ((i - 1, i - 2), (i + 1, i + 2)):
                    if 0 < nb_idx < n - 1 and not corners[nb_idx] and not in_junc[nb_idx] and 0 <= anchor_idx < n:
                        cand_nb = 0.72 * pts[nb_idx] + 0.28 * 0.5 * (pts[i] + pts[anchor_idx])
                        if _segment_all_in_mask(pts[anchor_idx], cand_nb, mask) and _segment_all_in_mask(cand_nb, pts[i], mask):
                            pts[nb_idx] = cand_nb
        out.append(_StrokeResult(pts, ws, corners, in_junc, is_jw))
    return out


def _push_corners_to_deep_miss(strokes: list[_StrokeResult], mask, r_in, max_ops: int = 8) -> list[_StrokeResult]:
    rec = _render_variable_width_mask(strokes)
    miss = mask & (~rec)
    d_to_rec = distance_transform_edt(~rec)
    deep_miss = (miss & (d_to_rec >= 1.8)).astype(np.uint8)
    n_lbl, labels, stats, _ = cv2.connectedComponentsWithStats(deep_miss, connectivity=8)
    if n_lbl <= 1:
        return strokes
    out = [
        _StrokeResult(s.points.copy(), s.widths.copy(), s.corners.copy(), s.in_junction.copy(), s.is_junction_width.copy())
        for s in strokes
    ]
    used_pts = set()
    order = sorted(range(1, n_lbl), key=lambda k: int(stats[k, cv2.CC_STAT_AREA]), reverse=True)
    ops = 0
    for lbl in order:
        if ops >= max_ops:
            break
        area = int(stats[lbl, cv2.CC_STAT_AREA])
        if area < 6:
            continue
        ys, xs = np.nonzero(labels == lbl)
        dists_local = d_to_rec[ys, xs]
        k_max = int(np.argmax(dists_local))
        if float(dists_local[k_max]) < 2.0:
            continue
        t_pt = np.array([float(xs[k_max]), float(ys[k_max])], dtype=np.float64)
        best_si, best_pi, best_d = -1, -1, 1e9
        for si, st in enumerate(out):
            for i in range(len(st.points)):
                if st.in_junction[i]:
                    continue
                d = float(np.linalg.norm(t_pt - st.points[i]))
                if d < best_d:
                    best_d, best_si, best_pi = d, si, i
        if best_si >= 0 and best_d <= 9.5 and (best_si, best_pi) not in used_pts:
            st = out[best_si]
            p_cur = st.points[best_pi]
            best_q, best_cover = None, -1e9
            for frac in (0.25, 0.40, 0.55, 0.70, 0.85, 1.0):
                q_c = p_cur + (t_pt - p_cur) * frac
                xi = max(0, min(mask.shape[1] - 1, int(round(q_c[0]))))
                yi = max(0, min(mask.shape[0] - 1, int(round(q_c[1]))))
                if not mask[yi, xi]:
                    continue
                rv = float(r_in[yi, xi])
                if rv < 0.8:
                    continue
                ok = True
                if best_pi > 0:
                    ok &= _segment_all_in_mask(st.points[best_pi - 1], q_c, mask)
                if best_pi < len(st.points) - 1:
                    ok &= _segment_all_in_mask(q_c, st.points[best_pi + 1], mask)
                if not ok:
                    continue
                if 0 < best_pi < len(st.points) - 1:
                    u1, u2 = q_c - st.points[best_pi - 1], st.points[best_pi + 1] - q_c
                    un1, un2 = float(np.linalg.norm(u1)), float(np.linalg.norm(u2))
                    if un1 > 1.0 and un2 > 1.0 and float(np.dot(u1, u2) / (un1 * un2)) < -0.70:
                        continue
                cov = rv - float(np.linalg.norm(t_pt - q_c)) * 0.55
                if cov > best_cover:
                    best_cover, best_q = cov, (q_c, rv)
            if best_q is not None:
                q_new, rv_new = best_q
                st.points[best_pi] = q_new
                st.widths[best_pi] = min(max(float(st.widths[best_pi]), 2.0 * rv_new * 0.96), max(24.0, float(r_in.max()) * 2.4 + 2.0))
                st.is_junction_width[best_pi] = False
                used_pts.add((best_si, best_pi))
                ops += 1
                continue
        if area >= 22 and best_d > 7.5:
            ys_b, xs_b = np.nonzero(labels == lbl)
            if len(xs_b) >= 4:
                p_all = np.column_stack([xs_b, ys_b]).astype(np.float64)
                mean_p = p_all.mean(axis=0)
                _, evecs = np.linalg.eigh((p_all - mean_p).T @ (p_all - mean_p))
                axis = evecs[:, 1]
                projs = (p_all - mean_p) @ axis
                p0, p1 = mean_p + axis * float(projs.min()), mean_p + axis * float(projs.max())
                if _segment_all_in_mask(p0, p1, mask):
                    w0 = max(2.0 * _sample_scalar(r_in, float(p0[0]), float(p0[1])), 1.8)
                    w1 = max(2.0 * _sample_scalar(r_in, float(p1[0]), float(p1[1])), 1.8)
                    out.append(_StrokeResult(
                        np.vstack([p0, 0.5 * (p0 + p1), p1]),
                        np.array([w0, 0.5 * (w0 + w1), w1], dtype=np.float64),
                        np.zeros(3, dtype=bool),
                        np.zeros(3, dtype=bool),
                        np.zeros(3, dtype=bool),
                    ))
                    ops += 1
    return out


def _cleanup_sharp_kinks(strokes: list[_StrokeResult], mask) -> list[_StrokeResult]:
    cos_min = math.cos(math.radians(155.0))
    out: list[_StrokeResult] = []
    for st in strokes:
        pts, ws, cs, ij, jw = st.points, st.widths, st.corners, st.in_junction, st.is_junction_width
        if len(pts) < 4:
            out.append(st)
            continue
        keep = [True] * len(pts)
        for i in range(1, len(pts) - 1):
            if ij[i]:
                continue
            v1, v2 = pts[i] - pts[i - 1], pts[i + 1] - pts[i]
            n1, n2 = float(np.linalg.norm(v1)), float(np.linalg.norm(v2))
            if n1 < 1e-4 or n2 < 1e-4:
                keep[i] = False
                continue
            if n1 < 4.5 and n2 < 4.5 and float(np.dot(v1, v2) / (n1 * n2)) < cos_min:
                if _segment_all_in_mask(pts[i - 1], pts[i + 1], mask):
                    keep[i] = False
        km = np.array(keep, dtype=bool)
        out.append(_StrokeResult(pts[km], ws[km], cs[km], ij[km], jw[km]) if int(km.sum()) >= 2 else st)
    return out


def _fix_thick_stroke_caps(strokes: list[_StrokeResult], mask, r_in) -> list[_StrokeResult]:
    h, w = mask.shape
    out: list[_StrokeResult] = []
    for st in strokes:
        pts, ws = st.points.copy(), st.widths.copy()
        n = len(pts)
        if n == 0:
            out.append(st)
            continue
        is_closed = n >= 5 and float(np.linalg.norm(pts[0] - pts[-1])) < 1.5
        changed = False
        if n >= 2:
            st_len = float(np.sum(np.linalg.norm(np.diff(pts, axis=0), axis=1)))
            for i in range(n):
                if st.in_junction[i]:
                    continue
                r_loc = _sample_scalar(r_in, float(pts[i, 0]), float(pts[i, 1]))
                if r_loc >= 5.0 and ws[i] < 2.0 * r_loc * 0.90:
                    ws[i] = max(float(ws[i]), 2.0 * r_loc * 0.95)
                    changed = True
                elif st_len <= 22.0 and r_loc >= 3.5 and ws[i] < 2.0 * r_loc * 0.92:
                    ws[i] = max(float(ws[i]), 2.0 * r_loc * 0.95)
                    changed = True
        if not is_closed and n >= 2:
            seg_len = float(np.sum(np.linalg.norm(np.diff(pts, axis=0), axis=1)))
            for end_i, nb_i in ((0, 1), (n - 1, n - 2)):
                if st.in_junction[end_i]:
                    continue
                p = pts[end_i]
                r_cur = _sample_scalar(r_in, float(p[0]), float(p[1]))
                if (r_cur < 6.0 and seg_len > 40.0) or r_cur < 3.0:
                    continue
                rad = min(int(math.ceil(r_cur * 0.9)), 12)
                cx0, cy0 = int(round(float(p[0]))), int(round(float(p[1])))
                best_r, best_q = r_cur, None
                for dy in range(-rad, rad + 1):
                    yy = cy0 + dy
                    if yy < 0 or yy >= h:
                        continue
                    for dx in range(-rad, rad + 1):
                        xx = cx0 + dx
                        if xx < 0 or xx >= w or not mask[yy, xx]:
                            continue
                        rv = float(r_in[yy, xx])
                        if rv > best_r + 1.2:
                            q_c = np.array([float(xx), float(yy)], dtype=np.float64)
                            if _segment_all_in_mask(pts[nb_i], q_c, mask):
                                best_r, best_q = rv, q_c
                if best_q is not None and best_r >= r_cur * 1.18 and best_r >= 8.0:
                    cand = 0.35 * p + 0.65 * best_q
                    r_cand = _sample_scalar(r_in, float(cand[0]), float(cand[1]))
                    if r_cand > r_cur * 1.10:
                        pts[end_i] = cand
                        ws[end_i] = max(float(ws[end_i]), 2.0 * r_cand * 0.94)
                        changed = True
        out.append(_StrokeResult(pts, ws, st.corners, st.in_junction, st.is_junction_width) if changed else st)
    return out


def _recover_missing_components(strokes: list[_StrokeResult], mask, r_in, min_area: int = 6) -> list[_StrokeResult]:
    rec = _render_variable_width_mask(strokes) if strokes else np.zeros_like(mask)
    n_lbl, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    if n_lbl <= 1:
        return strokes
    out = list(strokes)
    max_w_cap = max(24.0, float(r_in.max()) * 2.4 + 2.0)
    for lbl in range(1, n_lbl):
        if int(stats[lbl, cv2.CC_STAT_AREA]) < min_area:
            continue
        comp = labels == lbl
        if np.any(rec & comp):
            continue
        ys, xs = np.nonzero(comp)
        pts_all = np.column_stack([xs, ys]).astype(np.float64)
        mean_p = pts_all.mean(axis=0)
        if len(pts_all) >= 4:
            centered = pts_all - mean_p
            _, evecs = np.linalg.eigh(centered.T @ centered)
            axis = evecs[:, 1]
            projs = centered @ axis
            if float(projs.max() - projs.min()) >= 2.0:
                p0 = mean_p + axis * (float(projs.min()) * 0.65)
                p1 = mean_p + axis * (float(projs.max()) * 0.65)
            else:
                p0, p1 = mean_p - np.array([0.2, 0.0]), mean_p + np.array([0.2, 0.0])
        else:
            p0, p1 = mean_p - np.array([0.2, 0.0]), mean_p + np.array([0.2, 0.0])
        if _segment_all_in_mask(p0, p1, mask):
            r0 = max(_sample_scalar(r_in, float(p0[0]), float(p0[1])), 0.7)
            r1 = max(_sample_scalar(r_in, float(p1[0]), float(p1[1])), 0.7)
            rm = max(_sample_scalar(r_in, float(mean_p[0]), float(mean_p[1])), 0.7)
            pts = np.vstack([p0, mean_p, p1])
            ws = np.array([2.0 * r0 * 0.96, 2.0 * rm * 0.96, 2.0 * r1 * 0.96], dtype=np.float64)
        else:
            k_best = int(np.argmax(r_in[ys, xs]))
            c_pt = np.array([float(xs[k_best]), float(ys[k_best])], dtype=np.float64)
            rc = max(float(r_in[ys[k_best], xs[k_best]]), 0.7)
            pts = np.vstack([c_pt - np.array([0.15, 0.0]), c_pt + np.array([0.15, 0.0])])
            ws = np.array([2.0 * rc * 0.96, 2.0 * rc * 0.96], dtype=np.float64)
        out.append(_StrokeResult(pts, np.clip(ws, 1.2, max_w_cap), np.zeros(len(pts), dtype=bool), np.zeros(len(pts), dtype=bool), np.zeros(len(pts), dtype=bool)))
    return out


def _ensure_solid_dots_in_mask(strokes: list[_StrokeResult], r_in) -> list[_StrokeResult]:
    out = list(strokes)
    for si, st in enumerate(out):
        if len(st.points) < 2:
            continue
        if float(np.sum(np.linalg.norm(np.diff(st.points, axis=0), axis=1))) > 36.0:
            continue
        ws = st.widths.copy()
        changed = False
        for i in range(len(st.points)):
            r_loc = _sample_scalar(r_in, float(st.points[i, 0]), float(st.points[i, 1]))
            if r_loc >= 4.0 and ws[i] < 2.0 * r_loc * 0.94:
                ws[i] = 2.0 * r_loc * 0.97
                changed = True
        if changed:
            out[si] = _StrokeResult(st.points, ws, st.corners, st.in_junction, st.is_junction_width)
    return out


def _refine_against_target_pixels(strokes: list[_StrokeResult], mask, r_in, iters: int = 3, nearest_idx=None, max_w_cap: float = 24.0, ray_max: float = 16.0):
    if not strokes:
        return strokes
    mask_f = mask.astype(np.float64)
    cur = _reshape_corner_duns(strokes, mask, r_in)
    for it in range(iters):
        rec_f = _render_variable_width_mask(cur).astype(np.float64)
        for si, st in enumerate(cur):
            pts, ws = st.points.copy(), st.widths.copy()
            n = len(pts)
            if n < 2:
                continue
            tans = _polyline_tangents(pts)
            nrs = np.column_stack([-tans[:, 1], tans[:, 0]])
            is_closed = float(np.linalg.norm(pts[0] - pts[-1])) < 1.5 and n >= 5
            shifts = np.zeros((n, 2), dtype=np.float64)
            dw_arr = np.zeros(n, dtype=np.float64)
            for i in range(n):
                if st.in_junction[i]:
                    continue
                gl = _ray_dist_to_outside(mask_f, pts[i], nrs[i], max_d=ray_max, step=0.25)
                gr = _ray_dist_to_outside(mask_f, pts[i], -nrs[i], max_d=ray_max, step=0.25)
                rl = _ray_dist_to_outside(rec_f, pts[i], nrs[i], max_d=ray_max, step=0.25)
                rr = _ray_dist_to_outside(rec_f, pts[i], -nrs[i], max_d=ray_max, step=0.25)
                r_nom = 0.5 * float(ws[i])
                if gl > r_nom + 3.8 or gr > r_nom + 3.8 or rl > r_nom + 3.8 or rr > r_nom + 3.8:
                    continue
                dl, dr = gl - rl, gr - rr
                if 0 < i < n - 1:
                    gain = 0.22 if st.corners[i] else 0.34
                    shifts[i] = nrs[i] * float(np.clip(gain * (dl - dr), -0.8, 0.8))
                dw_arr[i] = float(np.clip(0.70 * (dl + dr), -1.6, 1.6))
            if n >= 3:
                sm_s = shifts.copy()
                for i in range(1, n - 1):
                    if not st.corners[i] and not st.in_junction[i]:
                        sm_s[i] = 0.20 * shifts[i - 1] + 0.60 * shifts[i] + 0.20 * shifts[i + 1]
                pts = _pull_inside_mask(pts + sm_s, mask, r_in, nearest_idx=nearest_idx)
            ws += dw_arr
            bad = st.in_junction
            good_idx = np.nonzero(~bad)[0]
            if len(good_idx) >= 2 and np.any(bad):
                ws[bad] = np.interp(np.nonzero(bad)[0], good_idx, ws[good_idx])
            if n >= 3:
                sm_w = ws.copy()
                for i in range(1, n - 1):
                    if not st.corners[i]:
                        sm_w[i] = 0.14 * ws[i - 1] + 0.72 * ws[i] + 0.14 * ws[i + 1]
                ws = sm_w
            ws = np.clip(ws, 1.2, max_w_cap)
            if not is_closed:
                for end_i, in_i in ((0, min(2, n - 1)), (n - 1, max(0, n - 3))):
                    if st.in_junction[end_i]:
                        continue
                    v = pts[end_i] - pts[in_i]
                    vl = float(np.linalg.norm(v))
                    if vl < 1e-5:
                        continue
                    t_out = v / vl
                    ge = _ray_dist_to_outside(mask_f, pts[end_i], t_out, max_d=max(12.0, ray_max * 0.8), step=0.25)
                    re = _ray_dist_to_outside(rec_f, pts[end_i], t_out, max_d=max(12.0, ray_max * 0.8), step=0.25)
                    cand = pts[end_i] + t_out * float(np.clip(0.72 * (ge - re), -1.0, 1.0))
                    xi = max(0, min(mask.shape[1] - 1, int(round(cand[0]))))
                    yi = max(0, min(mask.shape[0] - 1, int(round(cand[1]))))
                    if mask[yi, xi]:
                        pts[end_i] = cand
            cur[si] = _StrokeResult(pts, ws, st.corners, st.in_junction, st.is_junction_width)
        if it == iters - 1:
            for si, st in enumerate(cur):
                ws_cap = st.widths.copy()
                for i in range(len(ws_cap)):
                    r_loc = _sample_scalar(r_in, float(st.points[i, 0]), float(st.points[i, 1]))
                    if r_loc > 0.5:
                        ws_cap[i] = min(float(ws_cap[i]), max(2.0 * r_loc + (1.25 if st.corners[i] else 0.45), 1.2))
                cur[si] = _StrokeResult(st.points, ws_cap, st.corners, st.in_junction, st.is_junction_width)
        if it == 1:
            cur = _push_corners_to_deep_miss(cur, mask, r_in, max_ops=8)
    return _cleanup_sharp_kinks(cur, mask)


def _order_and_orient_strokes(
    strokes: list[_StrokeResult],
    ref_strokes_01: Optional[list[list[tuple[float, float]]]],
    bbox: tuple[int, int, int, int],
) -> list[_StrokeResult]:
    """只读笔顺裁判：仅排序与起收笔定向，绝不改动任何几何坐标。"""
    if not strokes:
        return strokes
    if not ref_strokes_01:
        ordered = []
        for st in strokes:
            pts = st.points
            if len(pts) >= 2:
                vec = pts[-1] - pts[0]
                flip = (vec[0] < 0) if abs(vec[0]) > abs(vec[1]) * 1.2 else (vec[1] < 0)
                if flip:
                    st = _StrokeResult(
                        st.points[::-1].copy(),
                        st.widths[::-1].copy(),
                        st.corners[::-1].copy(),
                        st.in_junction[::-1].copy(),
                        st.is_junction_width[::-1].copy(),
                    )
            ordered.append(st)
        ordered.sort(key=lambda s: (float(s.points[0, 1]) + 0.45 * float(s.points[0, 0])))
        return ordered

    tpl_raw, all_t = [], []
    for s in ref_strokes_01:
        arr = np.asarray(s, dtype=np.float64)
        if len(arr) < 2:
            continue
        tpl_raw.append(arr)
        all_t.append(arr)
    if not all_t:
        return _order_and_orient_strokes(strokes, None, bbox)
    cat = np.vstack(all_t)
    tx0, ty0 = cat.min(axis=0)
    tx1, ty1 = cat.max(axis=0)
    bx0, by0, bx1, by1 = bbox
    sx = max(bx1 - bx0, 1.0) / max(tx1 - tx0, 1.0)
    sy = max(by1 - by0, 1.0) / max(ty1 - ty0, 1.0)
    tpl_list = [np.column_stack([bx0 + (a[:, 0] - tx0) * sx, by0 + (a[:, 1] - ty0) * sy]) for a in tpl_raw]

    scored = []
    for st in strokes:
        pts = st.points
        if len(pts) < 2:
            scored.append(((999.0, float(pts[0, 1])), st))
            continue
        p_sub = pts[np.linspace(0, len(pts) - 1, min(6, len(pts)), dtype=int)]
        p_dir = pts[-1] - pts[0]
        pn = float(np.linalg.norm(p_dir))
        p_dir_u = p_dir / pn if pn > 1e-6 else np.array([1.0, 0.0])
        best_m, best_cost, best_flip = 0, 1e9, False
        for m, t_arr in enumerate(tpl_list):
            t_dir = t_arr[-1] - t_arr[0]
            tn = float(np.linalg.norm(t_dir))
            t_dir_u = t_dir / tn if tn > 1e-6 else np.array([1.0, 0.0])
            diff = p_sub[:, None, :] - t_arr[None, :, :]
            dist_mean = float(np.mean(np.min(np.linalg.norm(diff, axis=2), axis=1)))
            dot_v = float(np.dot(p_dir_u, t_dir_u))
            cost = dist_mean + (1.0 - abs(dot_v)) * 22.0
            if cost < best_cost:
                best_cost, best_m, best_flip = cost, m, (dot_v < 0)
        if best_flip:
            st = _StrokeResult(
                st.points[::-1].copy(),
                st.widths[::-1].copy(),
                st.corners[::-1].copy(),
                st.in_junction[::-1].copy(),
                st.is_junction_width[::-1].copy(),
            )
        scored.append(((float(best_m), float(st.points[0, 1]) + 0.45 * float(st.points[0, 0])), st))
    scored.sort(key=lambda x: x[0])
    return [s for _, s in scored]


# ---------------------------------------------------------------------------
# 对外入口：像素单线提取 + 精确字体单位逆映射
# ---------------------------------------------------------------------------

def convert_char_to_glyph_data(
    char: str,
    font_path: str | Path,
    glyph_bbox_u: tuple[float, float, float, float],
    use_stroke_order: bool = True,
) -> tuple[list[list[tuple[float, float]]], list[list[float]]]:
    """将单个 TTF 字符转换为真实字体单位下的单线笔画与逐点笔宽。

    参数:
        char: 目标字符
        font_path: TTF/OTF 字体文件路径
        glyph_bbox_u: 由 fontTools 提供的真实矢量包围盒 `(gx0, gy0, gx1, gy1)`（Y 向上、基线 y=0）
        use_stroke_order: 是否启用内置 `STRK-Kaiti.json` 只读笔顺裁判

    返回:
        `(strokes_u, widths_u)`：每条笔画的坐标与逐点笔宽均为字体单位。
    """
    if not is_available():
        raise RuntimeError("TTF 单线转换需要 numpy / scipy / opencv-contrib / Pillow")

    mask, gray, bbox = _render_ttf_glyph(char, font_path)
    if not np.any(mask):
        return [], []

    r_in = distance_transform_edt(mask)
    r_max = float(r_in.max())
    max_w_cap = max(24.0, r_max * 2.4 + 2.0)
    ray_max = max(20.0, r_max * 1.8 + 4.0)
    _, nearest_idx = distance_transform_edt(~mask, return_indices=True)

    skel = cv2.ximgproc.thinning((mask.astype(np.uint8)) * 255, thinningType=cv2.ximgproc.THINNING_GUOHALL) > 0
    pruned_adj = _prune_spurs_and_tiny_loops(_build_skeleton_graph(skel), r_in, mask)
    assembled = _cluster_and_weld_strokes(pruned_adj, r_in, mask)

    final_strokes: list[_StrokeResult] = []
    for raw_pts, raw_junc, t_flags in assembled:
        if len(raw_pts) < 2:
            if len(raw_pts) == 1:
                p0 = raw_pts[0]
                rc = max(_sample_scalar(r_in, float(p0[0]), float(p0[1])), 0.7)
                final_strokes.append(_StrokeResult(
                    np.vstack([p0 - np.array([0.15, 0.0]), p0 + np.array([0.15, 0.0])]),
                    np.array([min(2.0 * rc * 0.96, max_w_cap)] * 2, dtype=np.float64),
                    np.zeros(2, dtype=bool),
                    np.zeros(2, dtype=bool),
                    np.zeros(2, dtype=bool),
                ))
            continue
        rp, rj, rc = _resample_with_flags(raw_pts, raw_junc, step=3.0)
        sp = _smooth_preserve_corners(rp, rc, iters=3)
        sp = _pull_inside_mask(sp, mask, r_in, nearest_idx=nearest_idx)
        wp0, widths0, _ = _measure_widths_clean(sp, rj, gray, r_in, mask, nearest_idx=nearest_idx, max_w_cap=max_w_cap, ray_max=ray_max)
        ep, ew, ej, ec = _extend_free_endpoints(wp0, widths0, rj, rc, gray, t_flags, max_w_cap=max_w_cap, ray_max=ray_max)
        ep = _pull_inside_mask(ep, mask, r_in, nearest_idx=nearest_idx)
        wp, widths, is_jw = _measure_widths_clean(ep, ej, gray, r_in, mask, nearest_idx=nearest_idx, max_w_cap=max_w_cap, ray_max=ray_max)
        final_strokes.append(_StrokeResult(wp, widths, ec, ej, is_jw))

    final_strokes = _fix_thick_stroke_caps(final_strokes, mask, r_in)
    final_strokes = _refine_against_target_pixels(
        final_strokes, mask, r_in, iters=3, nearest_idx=nearest_idx, max_w_cap=max_w_cap, ray_max=max(16.0, ray_max * 0.8),
    )
    final_strokes = _recover_missing_components(final_strokes, mask, r_in, min_area=6)
    final_strokes = _ensure_solid_dots_in_mask(final_strokes, r_in)

    # 保证所有笔画至少 2 个顶点
    norm_strokes: list[_StrokeResult] = []
    for st in final_strokes:
        if len(st.points) == 0:
            continue
        if len(st.points) == 1:
            p0 = st.points[0]
            w0 = float(st.widths[0]) if len(st.widths) else 2.0
            norm_strokes.append(_StrokeResult(
                np.vstack([p0 - np.array([0.15, 0.0]), p0 + np.array([0.15, 0.0])]),
                np.array([w0, w0], dtype=np.float64),
                np.zeros(2, dtype=bool),
                np.zeros(2, dtype=bool),
                np.zeros(2, dtype=bool),
            ))
        else:
            norm_strokes.append(st)

    ref_tpl = _load_builtin_stroke_order().get(char) if use_stroke_order else None
    norm_strokes = _order_and_orient_strokes(norm_strokes, ref_tpl, bbox)

    # 精确字体单位逆映射（严禁撑大小标点，纯横/竖线防除零）
    px0, py0, px1, py1 = bbox
    pw = max(float(px1 - px0), 1.0)
    ph = max(float(py1 - py0), 1.0)
    gx0, gy0, gx1, gy1 = glyph_bbox_u
    gw = float(gx1 - gx0)
    gh = float(gy1 - gy0)
    if gw <= 1e-6 and gh <= 1e-6:
        return [], []
    sx_u = gw / pw if gw > 1e-6 else (gh / ph)
    sy_u = gh / ph if gh > 1e-6 else (gw / pw)
    avg_scale = 0.5 * (sx_u + sy_u)

    strokes_u: list[list[tuple[float, float]]] = []
    widths_u: list[list[float]] = []
    for st in norm_strokes:
        s_pts = [
            (
                gx0 + (float(p[0]) - px0) * sx_u,
                gy1 - (float(p[1]) - py0) * sy_u,
            )
            for p in st.points
        ]
        s_ws = [max(0.0, float(w) * avg_scale) for w in st.widths]
        strokes_u.append(s_pts)
        widths_u.append(s_ws)
    return strokes_u, widths_u
