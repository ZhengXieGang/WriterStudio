"""WriterStudio Rust 原生渲染与几何加速绑定（纯标准库 ctypes）。"""

from __future__ import annotations

import array
import ctypes
import itertools
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

if TYPE_CHECKING:
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QImage

_EXPECTED_ABI = 4


def _platform_lib_names() -> tuple[str, ...]:
    if sys.platform == "win32":
        return ("writerstudio_native.dll",)
    if sys.platform == "darwin":
        return ("libwriterstudio_native.dylib",)
    return ("libwriterstudio_native.so",)


def _load_library():
    here = Path(__file__).resolve().parent
    for name in _platform_lib_names():
        cand = here / name
        if not cand.is_file():
            continue
        try:
            lib = ctypes.CDLL(str(cand))
            lib.ws_native_abi_version.argtypes = ()
            lib.ws_native_abi_version.restype = ctypes.c_uint32
            if int(lib.ws_native_abi_version()) != _EXPECTED_ABI:
                continue

            lib.ws_mesh_create.argtypes = (
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
            )
            lib.ws_mesh_create.restype = ctypes.c_void_p

            lib.ws_mesh_free.argtypes = (ctypes.c_void_p,)
            lib.ws_mesh_free.restype = None

            lib.ws_mesh_bbox.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
            lib.ws_mesh_bbox.restype = ctypes.c_int32

            lib.ws_mesh_stats.argtypes = (
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )
            lib.ws_mesh_stats.restype = ctypes.c_int32

            lib.ws_mesh_hit_test.argtypes = (
                ctypes.c_void_p,
                ctypes.c_float,
                ctypes.c_float,
                ctypes.c_float,
            )
            lib.ws_mesh_hit_test.restype = ctypes.c_int32

            lib.ws_canvas_create.argtypes = ()
            lib.ws_canvas_create.restype = ctypes.c_void_p

            lib.ws_canvas_free.argtypes = (ctypes.c_void_p,)
            lib.ws_canvas_free.restype = None

            lib.ws_mesh_render.argtypes = (
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_size_t,
                ctypes.c_float,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint8,
            )
            lib.ws_mesh_render.restype = ctypes.c_int32

            lib.ws_optimize_order.argtypes = (
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_uint8,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )
            lib.ws_optimize_order.restype = ctypes.c_int32

            lib.ws_bytes_free.argtypes = (ctypes.c_void_p,)
            lib.ws_bytes_free.restype = None

            lib.ws_bytes_view.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
            )
            lib.ws_bytes_view.restype = ctypes.c_int32

            lib.ws_gfont_decrypt_header.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
            lib.ws_gfont_decrypt_header.restype = ctypes.c_void_p

            lib.ws_gfont_classify_frames.argtypes = (
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
            )
            lib.ws_gfont_classify_frames.restype = ctypes.c_int32

            lib.ws_perturb_batch.argtypes = (
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
            )
            lib.ws_perturb_batch.restype = ctypes.c_void_p

            lib.ws_perturb_batch_view.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
            )
            lib.ws_perturb_batch_view.restype = ctypes.c_int32

            lib.ws_perturb_batch_free.argtypes = (ctypes.c_void_p,)
            lib.ws_perturb_batch_free.restype = None

            lib.ws_merge_touching.argtypes = (
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_double,
            )
            lib.ws_merge_touching.restype = ctypes.c_void_p

            lib.ws_merge_touching_view.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
            )
            lib.ws_merge_touching_view.restype = ctypes.c_int32

            lib.ws_merge_touching_free.argtypes = (ctypes.c_void_p,)
            lib.ws_merge_touching_free.restype = None

            lib.ws_gcode_body_generate.argtypes = (
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_uint32,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_uint32,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
            )
            lib.ws_gcode_body_generate.restype = ctypes.c_void_p

            lib.ws_gcode_body_view.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
            )
            lib.ws_gcode_body_view.restype = ctypes.c_int32

            lib.ws_gcode_body_free.argtypes = (ctypes.c_void_p,)
            lib.ws_gcode_body_free.restype = None

            lib.ws_project_split.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
            lib.ws_project_split.restype = ctypes.c_void_p

            lib.ws_project_split_view.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
            )
            lib.ws_project_split_view.restype = ctypes.c_int32

            lib.ws_project_split_free.argtypes = (ctypes.c_void_p,)
            lib.ws_project_split_free.restype = None

            lib.ws_stroke_json_parse.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
            lib.ws_stroke_json_parse.restype = ctypes.c_void_p

            lib.ws_stroke_json_view.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
            )
            lib.ws_stroke_json_view.restype = ctypes.c_int32

            lib.ws_stroke_json_free.argtypes = (ctypes.c_void_p,)
            lib.ws_stroke_json_free.restype = None

            lib.ws_vec_out_view.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_size_t),
            )
            lib.ws_vec_out_view.restype = ctypes.c_int32

            lib.ws_vec_out_free.argtypes = (ctypes.c_void_p,)
            lib.ws_vec_out_free.restype = None

            lib.ws_pdf_optimize_strokes.argtypes = (
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
            )
            lib.ws_pdf_optimize_strokes.restype = ctypes.c_void_p

            lib.ws_pdf_interpret_stream.argtypes = (
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_int32,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_uint8,
                ctypes.c_void_p,
                ctypes.c_uint8,
                ctypes.c_double,
                ctypes.c_double,
            )
            lib.ws_pdf_interpret_stream.restype = ctypes.c_void_p

            lib.ws_svg_parse.argtypes = (
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_double,
            )
            lib.ws_svg_parse.restype = ctypes.c_void_p

            lib.ws_dxf_parse.argtypes = (
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
            )
            lib.ws_dxf_parse.restype = ctypes.c_void_p

            lib.ws_dxf_inspect.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
            lib.ws_dxf_inspect.restype = ctypes.c_void_p
            return lib
        except OSError:
            continue
    return None


_LIB = _load_library()
_ENABLED = _LIB is not None


def is_available() -> bool:
    """原生动态库是否已加载且处于启用状态。"""
    return _LIB is not None and _ENABLED


def set_enabled(enabled: bool) -> None:
    """开关原生加速路径（供回归测试验证降级路径）。"""
    global _ENABLED
    _ENABLED = bool(enabled) and (_LIB is not None)


def abi_version() -> int:
    if _LIB is None:
        return 0
    return int(_LIB.ws_native_abi_version())


def _pack_rgba(rgba: tuple[int, int, int, int]) -> int:
    r, g, b, a = rgba
    return ((r & 0xFF) << 24) | ((g & 0xFF) << 16) | ((b & 0xFF) << 8) | (a & 0xFF)


def _pack_rgb(rgb: tuple[int, int, int]) -> int:
    r, g, b = rgb
    return ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def _array_addr(arr) -> int:
    if len(arr) == 0:
        return 0
    buf_info = arr.buffer_info()
    return int(buf_info[0])


class NativeStrokeMesh:
    """持有 Rust 侧不可变 `StrokeMesh` 句柄的轻量封装。"""

    __slots__ = ("_ptr", "_lib", "stroke_count", "point_count", "_bbox_tuple", "__weakref__")

    def __init__(self, ptr: int, lib, stroke_count: int, point_count: int,
                 bbox_tuple: Optional[tuple[float, float, float, float]]) -> None:
        self._ptr = ptr
        self._lib = lib
        self.stroke_count = stroke_count
        self.point_count = point_count
        self._bbox_tuple = bbox_tuple

    @classmethod
    def from_strokes(cls, strokes: Sequence) -> "NativeStrokeMesh":
        lib = _LIB
        if lib is None:
            raise RuntimeError("原生动态库未加载")

        lens = array.array("I")
        closed = bytearray()
        pts_iter_list = []
        total_pts = 0

        for s in strokes:
            pts = s.points
            n = len(pts)
            if n == 0:
                continue
            lens.append(n)
            closed.append(1 if s.closed else 0)
            pts_iter_list.append(pts)
            total_pts += n

        n_strokes = len(lens)
        if n_strokes == 0 or total_pts == 0:
            ptr = lib.ws_mesh_create(0, 0, 0, 0, 0)
            if not ptr:
                raise RuntimeError("ws_mesh_create 创建空网格失败")
            return cls(ptr, lib, 0, 0, None)

        flat = array.array(
            "f", itertools.chain.from_iterable(itertools.chain.from_iterable(pts_iter_list))
        )
        closed_buf = (ctypes.c_uint8 * n_strokes).from_buffer(closed)
        ptr = lib.ws_mesh_create(
            _array_addr(flat),
            total_pts,
            _array_addr(lens),
            ctypes.addressof(closed_buf),
            n_strokes,
        )
        if not ptr:
            raise RuntimeError("ws_mesh_create 构建网格失败")

        bbox_arr = (ctypes.c_float * 4)()
        has_box = int(lib.ws_mesh_bbox(ptr, ctypes.addressof(bbox_arr)))
        if has_box == 1:
            box_tuple: Optional[tuple[float, float, float, float]] = (
                float(bbox_arr[0]),
                float(bbox_arr[1]),
                float(bbox_arr[2]),
                float(bbox_arr[3]),
            )
        else:
            box_tuple = None
        return cls(ptr, lib, n_strokes, total_pts, box_tuple)

    @property
    def is_empty(self) -> bool:
        return self.point_count == 0

    def bbox_tuple(self) -> Optional[tuple[float, float, float, float]]:
        return self._bbox_tuple

    def bbox(self) -> "QRectF":
        from PySide6.QtCore import QRectF
        if self._bbox_tuple is None:
            return QRectF()
        x0, y0, x1, y1 = self._bbox_tuple
        return QRectF(x0, y0, x1 - x0, y1 - y0)

    def hit_test(self, x: float, y: float, radius: float) -> bool:
        if not self._ptr or self.is_empty:
            return False
        return int(self._lib.ws_mesh_hit_test(self._ptr, float(x), float(y), float(radius))) == 1

    def close(self) -> None:
        ptr = getattr(self, "_ptr", 0)
        if ptr and self._lib is not None:
            self._ptr = 0
            self._lib.ws_mesh_free(ptr)

    def __del__(self) -> None:
        self.close()


class NativeRenderer:
    """复用 Rust `RenderCanvas` 与像素缓冲的单线程渲染器。"""

    __slots__ = ("_lib", "_canvas", "_buf", "_t6")

    def __init__(self) -> None:
        lib = _LIB
        if lib is None:
            raise RuntimeError("原生动态库未加载")
        ptr = lib.ws_canvas_create()
        if not ptr:
            raise RuntimeError("ws_canvas_create 创建失败")
        self._lib = lib
        self._canvas = ptr
        self._buf = bytearray()
        self._t6 = (ctypes.c_double * 6)()

    def render_to_image(
        self,
        mesh: NativeStrokeMesh,
        transform6: tuple[float, float, float, float, float, float],
        width: int,
        height: int,
        stroke_width_px: float,
        rgba: tuple[int, int, int, int],
        draw_single_points: bool = False,
    ) -> Optional["QImage"]:
        """渲染到内部复用缓冲，返回零拷贝临时 QImage（立即 `drawImage` 使用）。

        若所有笔画均在裁剪矩形外则返回 None。
        """
        if width <= 0 or height <= 0 or mesh.is_empty or not mesh._ptr:
            return None
        from PySide6.QtGui import QImage
        stride = width * 4
        need = stride * height
        if len(self._buf) < need:
            self._buf = bytearray(need)

        t6 = self._t6
        t6[0], t6[1], t6[2], t6[3], t6[4], t6[5] = transform6
        buf_view = (ctypes.c_uint8 * need).from_buffer(self._buf)
        rc = int(
            self._lib.ws_mesh_render(
                self._canvas,
                mesh._ptr,
                ctypes.addressof(t6),
                ctypes.addressof(buf_view),
                int(width),
                int(height),
                stride,
                float(stroke_width_px),
                _pack_rgba(rgba),
                1,
                0,
                1 if draw_single_points else 0,
            )
        )
        if rc <= 0:
            return None
        # 仅在 QPainter.drawImage 期间存活：避免额外整张拷贝
        return QImage(
            self._buf,
            width,
            height,
            stride,
            QImage.Format_ARGB32_Premultiplied,
        )

    def render_into_qimage(
        self,
        mesh: NativeStrokeMesh,
        qimage: "QImage",
        transform6: tuple[float, float, float, float, float, float],
        stroke_width_px: float,
        rgba: tuple[int, int, int, int],
        clear_mode: int = 1,
        bg_rgb: tuple[int, int, int] = (255, 255, 255),
        draw_single_points: bool = True,
    ) -> bool:
        """直接将渲染结果写入调用方拥有的 QImage 像素缓冲。"""
        if not mesh._ptr or qimage.isNull():
            return False
        w = qimage.width()
        h = qimage.height()
        stride = qimage.bytesPerLine()
        bits = qimage.bits()
        arr = (ctypes.c_uint8 * bits.nbytes).from_buffer(bits)
        t6 = self._t6
        t6[0], t6[1], t6[2], t6[3], t6[4], t6[5] = transform6
        rc = int(
            self._lib.ws_mesh_render(
                self._canvas,
                mesh._ptr,
                ctypes.addressof(t6),
                ctypes.addressof(arr),
                int(w),
                int(h),
                int(stride),
                float(stroke_width_px),
                _pack_rgba(rgba),
                int(clear_mode),
                _pack_rgb(bg_rgb),
                1 if draw_single_points else 0,
            )
        )
        return rc > 0

    def close(self) -> None:
        ptr = getattr(self, "_canvas", 0)
        if ptr and self._lib is not None:
            self._canvas = 0
            self._lib.ws_canvas_free(ptr)

    def __del__(self) -> None:
        self.close()


_GUI_RENDERER: Optional[NativeRenderer] = None


def get_gui_renderer() -> NativeRenderer:
    """返回供 GUI 主线程复用的全局渲染器单例。"""
    global _GUI_RENDERER
    if _GUI_RENDERER is None:
        _GUI_RENDERER = NativeRenderer()
    return _GUI_RENDERER


def optimize_order_native(
    strokes: Sequence,
    start: tuple[float, float],
    allow_reverse: bool,
) -> Optional[list[tuple[int, bool]]]:
    """调用 Rust 网格加速贪心最近邻笔序规划；返回 `(原下标, 是否反向)` 列表。"""
    if not is_available():
        return None
    n = len(strokes)
    if n == 0:
        return []
    starts = array.array("d")
    ends = array.array("d")
    for s in strokes:
        sx, sy = s.points[0]
        ex, ey = s.points[-1]
        starts.append(float(sx))
        starts.append(float(sy))
        ends.append(float(ex))
        ends.append(float(ey))

    out_idx = array.array("I", [0]) * n
    out_rev = bytearray(n)
    rev_buf = (ctypes.c_uint8 * n).from_buffer(out_rev)
    rc = int(
        _LIB.ws_optimize_order(
            _array_addr(starts),
            _array_addr(ends),
            n,
            float(start[0]),
            float(start[1]),
            1 if allow_reverse else 0,
            _array_addr(out_idx),
            ctypes.addressof(rev_buf),
        )
    )
    if rc != 0:
        return None
    return [(int(out_idx[i]), bool(out_rev[i])) for i in range(n)]


def decrypt_gfont_header(enc: bytes) -> Optional[bytes]:
    """使用 Rust XTEA+CBC 解密 `.gfont` 头部元数据块。"""
    if not is_available():
        return None
    n = len(enc)
    if n == 0:
        return b""
    buf = ctypes.create_string_buffer(enc, n)
    handle = _LIB.ws_gfont_decrypt_header(ctypes.addressof(buf), n)
    if not handle:
        return None
    try:
        ptr = ctypes.c_void_p()
        length = ctypes.c_size_t()
        if int(_LIB.ws_bytes_view(handle, ctypes.byref(ptr), ctypes.byref(length))) != 0:
            return None
        ln = int(length.value)
        if ln == 0 or not ptr.value:
            return b""
        return ctypes.string_at(ptr.value, ln)
    finally:
        _LIB.ws_bytes_free(handle)


def classify_gfont_frames(
    pts: array.array,
    stroke_start: array.array,
    glyph_start: array.array,
    cand_glyphs: array.array,
) -> Optional[bytes]:
    """批量判定候选 `.gfont` 汉字的盒形类别（0=非框, 1=空框, 2=带内容框）。"""
    if not is_available():
        return None
    n_cand = len(cand_glyphs)
    if n_cand == 0:
        return b""
    n_pts = len(pts) // 2
    out = bytearray(n_cand)
    out_buf = (ctypes.c_uint8 * n_cand).from_buffer(out)
    rc = int(
        _LIB.ws_gfont_classify_frames(
            _array_addr(pts),
            n_pts,
            _array_addr(stroke_start),
            len(stroke_start),
            _array_addr(glyph_start),
            len(glyph_start),
            _array_addr(cand_glyphs),
            n_cand,
            ctypes.addressof(out_buf),
        )
    )
    if rc != 0:
        return None
    return bytes(out)


def perturb_batch_native(
    in_pts: array.array,
    in_lens: array.array,
    in_flags: bytearray,
    stroke_char_idx: array.array,
    char_params: array.array,
    stroke_params: array.array,
    smoothing: float,
    flare_mm: float,
    simplify_mm: float,
) -> Optional[list[list[tuple[float, float]]]]:
    """调用 Rust 批量执行手写几何扰动，返回每条笔画的新点列表。"""
    if not is_available():
        return None
    n_strokes = len(in_lens)
    if n_strokes == 0:
        return []
    n_pts = len(in_pts) // 2
    n_chars = len(char_params) // 7
    flags_buf = (ctypes.c_uint8 * n_strokes).from_buffer(in_flags)
    handle = _LIB.ws_perturb_batch(
        _array_addr(in_pts),
        n_pts,
        _array_addr(in_lens),
        ctypes.addressof(flags_buf),
        _array_addr(stroke_char_idx),
        n_strokes,
        _array_addr(char_params),
        n_chars,
        _array_addr(stroke_params),
        float(smoothing),
        float(flare_mm),
        float(simplify_mm),
    )
    if not handle:
        return None
    try:
        pts_ptr = ctypes.c_void_p()
        out_n_pts = ctypes.c_size_t()
        lens_ptr = ctypes.c_void_p()
        out_n_strokes = ctypes.c_size_t()
        rc = int(
            _LIB.ws_perturb_batch_view(
                handle,
                ctypes.byref(pts_ptr),
                ctypes.byref(out_n_pts),
                ctypes.byref(lens_ptr),
                ctypes.byref(out_n_strokes),
            )
        )
        if rc != 0:
            return None
        total_out_pts = int(out_n_pts.value)
        total_out_strokes = int(out_n_strokes.value)
        if total_out_strokes == 0:
            return []
        pts_arr = array.array("d")
        pts_arr.frombytes(ctypes.string_at(pts_ptr.value, total_out_pts * 2 * 8))
        lens_arr = array.array("I")
        lens_arr.frombytes(ctypes.string_at(lens_ptr.value, total_out_strokes * 4))

        # 使用 flat 坐标切片成 tuple(float, float) 列表
        coords = list(zip(pts_arr[0::2], pts_arr[1::2]))
        out: list[list[tuple[float, float]]] = []
        pos = 0
        for ln in lens_arr:
            end = pos + ln
            out.append(coords[pos:end])
            pos = end
        return out
    finally:
        _LIB.ws_perturb_batch_free(handle)


def merge_touching_native(
    open_strokes: Sequence,
    tolerance: float,
) -> Optional[list[list[tuple[int, bool]]]]:
    """调用 Rust 网格合并首尾相接的开放笔画，返回合并链 `[(下标, 是否反向)]`。"""
    if not is_available():
        return None
    n = len(open_strokes)
    if n == 0:
        return []
    starts = array.array("d")
    ends = array.array("d")
    for s in open_strokes:
        sx, sy = s.points[0]
        ex, ey = s.points[-1]
        starts.append(float(sx))
        starts.append(float(sy))
        ends.append(float(ex))
        ends.append(float(ey))
    handle = _LIB.ws_merge_touching(
        _array_addr(starts),
        _array_addr(ends),
        n,
        float(tolerance),
    )
    if not handle:
        return None
    try:
        off_ptr = ctypes.c_void_p()
        n_off = ctypes.c_size_t()
        idx_ptr = ctypes.c_void_p()
        rev_ptr = ctypes.c_void_p()
        n_mem = ctypes.c_size_t()
        rc = int(
            _LIB.ws_merge_touching_view(
                handle,
                ctypes.byref(off_ptr),
                ctypes.byref(n_off),
                ctypes.byref(idx_ptr),
                ctypes.byref(rev_ptr),
                ctypes.byref(n_mem),
            )
        )
        if rc != 0:
            return None
        offsets = array.array("I")
        offsets.frombytes(ctypes.string_at(off_ptr.value, int(n_off.value) * 4))
        total_m = int(n_mem.value)
        if total_m == 0:
            return []
        indices = array.array("I")
        indices.frombytes(ctypes.string_at(idx_ptr.value, total_m * 4))
        revs = ctypes.string_at(rev_ptr.value, total_m)
        chains: list[list[tuple[int, bool]]] = []
        for k in range(len(offsets) - 1):
            a = offsets[k]
            b = offsets[k + 1]
            chains.append([(int(indices[m]), revs[m] != 0) for m in range(a, b)])
        return chains
    finally:
        _LIB.ws_merge_touching_free(handle)


def generate_gcode_body_native(
    strokes: Sequence,
    page_h: float,
    swap_xy: bool,
    invert_x: bool,
    invert_y: bool,
    offset_x: float,
    offset_y: float,
    start_point: Optional[tuple[float, float]],
    decimals: int,
    do_taper: bool,
    entry_taper_mm: float,
    stroke_taper_mm: float,
    pen_down_z: float,
    pen_up_z: float,
    slope_cap: float,
    pen_up_block: str,
    pen_down_block: str,
    pen_z_feed_str: str,
    draw_feed_str: str,
    pen_on_delay_line: str,
) -> Optional[dict]:
    """调用 Rust 生成 G-code 主体文本与统计量。"""
    if not is_available() or not strokes:
        return None
    lens = array.array("I")
    pts_iter = []
    total_pts = 0
    for s in strokes:
        pts = s.points
        n = len(pts)
        lens.append(n)
        pts_iter.append(pts)
        total_pts += n
    if total_pts == 0:
        return None

    flat = array.array(
        "d", itertools.chain.from_iterable(itertools.chain.from_iterable(pts_iter))
    )
    flags = (
        (1 if swap_xy else 0)
        | (2 if invert_x else 0)
        | (4 if invert_y else 0)
        | (8 if start_point is not None else 0)
        | (16 if do_taper else 0)
    )
    sx = float(start_point[0]) if start_point is not None else 0.0
    sy = float(start_point[1]) if start_point is not None else 0.0

    b_up = pen_up_block.encode("utf-8")
    b_down = pen_down_block.encode("utf-8")
    b_zf = pen_z_feed_str.encode("utf-8")
    b_df = draw_feed_str.encode("utf-8")
    b_delay = pen_on_delay_line.encode("utf-8")

    def _sarg(b: bytes):
        if not b:
            return 0, 0
        cb = ctypes.create_string_buffer(b, len(b))
        return cb, len(b)

    c_up, l_up = _sarg(b_up)
    c_dn, l_dn = _sarg(b_down)
    c_zf, l_zf = _sarg(b_zf)
    c_df, l_df = _sarg(b_df)
    c_dl, l_dl = _sarg(b_delay)

    handle = _LIB.ws_gcode_body_generate(
        _array_addr(flat),
        total_pts,
        _array_addr(lens),
        len(lens),
        float(page_h),
        flags,
        float(offset_x),
        float(offset_y),
        sx,
        sy,
        int(decimals),
        float(entry_taper_mm),
        float(stroke_taper_mm),
        float(pen_down_z),
        float(pen_up_z),
        float(slope_cap),
        ctypes.addressof(c_up) if l_up else 0,
        l_up,
        ctypes.addressof(c_dn) if l_dn else 0,
        l_dn,
        ctypes.addressof(c_zf) if l_zf else 0,
        l_zf,
        ctypes.addressof(c_df) if l_df else 0,
        l_df,
        ctypes.addressof(c_dl) if l_dl else 0,
        l_dl,
    )
    if not handle:
        return None
    try:
        t_ptr = ctypes.c_void_p()
        t_len = ctypes.c_size_t()
        d_len = ctypes.c_double()
        tr_len = ctypes.c_double()
        rsx = ctypes.c_double()
        rsy = ctypes.c_double()
        p_cnt = ctypes.c_size_t()
        sl_ptr = ctypes.c_void_p()
        n_sl = ctypes.c_size_t()
        tl_ptr = ctypes.c_void_p()
        n_tl = ctypes.c_size_t()
        rc = int(
            _LIB.ws_gcode_body_view(
                handle,
                ctypes.byref(t_ptr),
                ctypes.byref(t_len),
                ctypes.byref(d_len),
                ctypes.byref(tr_len),
                ctypes.byref(rsx),
                ctypes.byref(rsy),
                ctypes.byref(p_cnt),
                ctypes.byref(sl_ptr),
                ctypes.byref(n_sl),
                ctypes.byref(tl_ptr),
                ctypes.byref(n_tl),
            )
        )
        if rc != 0:
            return None
        text_bytes = ctypes.string_at(t_ptr.value, int(t_len.value)) if t_len.value else b""
        s_lens = array.array("d")
        if n_sl.value:
            s_lens.frombytes(ctypes.string_at(sl_ptr.value, int(n_sl.value) * 8))
        t_lens = array.array("d")
        if n_tl.value:
            t_lens.frombytes(ctypes.string_at(tl_ptr.value, int(n_tl.value) * 8))
        return {
            "lines": text_bytes.decode("utf-8").splitlines(),
            "draw_len": float(d_len.value),
            "travel_len": float(tr_len.value),
            "start_xy": (float(rsx.value), float(rsy.value)),
            "point_count": int(p_cnt.value),
            "stroke_lens": list(s_lens),
            "travel_lens": list(t_lens),
        }
    finally:
        _LIB.ws_gcode_body_free(handle)


def split_project_json(raw_bytes: bytes) -> Optional[tuple[bytes, list[str]]]:
    """切分 `.wsproj` JSON 字节流：返回 ``(剔除 history_pool 的 JSON 字节, 紧凑池字符串列表)``。"""
    if not is_available() or not raw_bytes:
        return None
    cb = ctypes.create_string_buffer(raw_bytes, len(raw_bytes))
    handle = _LIB.ws_project_split(ctypes.addressof(cb), len(raw_bytes))
    if not handle:
        return None
    try:
        tr_ptr = ctypes.c_void_p()
        tr_len = ctypes.c_size_t()
        bl_ptr = ctypes.c_void_p()
        bl_len = ctypes.c_size_t()
        off_ptr = ctypes.c_void_p()
        n_off = ctypes.c_size_t()
        flg_ptr = ctypes.c_void_p()
        n_flg = ctypes.c_size_t()
        rc = int(
            _LIB.ws_project_split_view(
                handle,
                ctypes.byref(tr_ptr),
                ctypes.byref(tr_len),
                ctypes.byref(bl_ptr),
                ctypes.byref(bl_len),
                ctypes.byref(off_ptr),
                ctypes.byref(n_off),
                ctypes.byref(flg_ptr),
                ctypes.byref(n_flg),
            )
        )
        if rc != 0:
            return None
        trimmed = ctypes.string_at(tr_ptr.value, int(tr_len.value)) if tr_len.value else b""
        n_items = int(n_flg.value)
        if n_items == 0:
            return trimmed, []
        if int(n_off.value) != n_items + 1:
            return None

        blob = ctypes.string_at(bl_ptr.value, int(bl_len.value)) if bl_len.value else b""
        offs = (ctypes.c_size_t * (n_items + 1)).from_address(off_ptr.value)
        flgs = (ctypes.c_uint8 * n_items).from_address(flg_ptr.value)
        try:
            pool = [blob[offs[k]:offs[k + 1]].decode("utf-8") for k in range(n_items)]
            # 对含 `\uXXXX` 或 `\/` 转义的池项做一次标准 compact 归一化，保证与 json.dumps(..., ensure_ascii=False) 一致
            for k in range(n_items):
                if flgs[k] & 1:
                    pool[k] = json.dumps(
                        json.loads(pool[k]), ensure_ascii=False, separators=(",", ":")
                    )
        except (UnicodeDecodeError, ValueError):
            return None
        return trimmed, pool
    finally:
        _LIB.ws_project_split_free(handle)


def parse_stroke_json_native(
    raw_bytes: bytes,
) -> Optional[tuple[dict[str, int], array.array, array.array, array.array, float, float]]:
    """使用 Rust 原生解析单线笔画字库 JSON 字节流。"""
    if not is_available() or not raw_bytes:
        return None
    cb = ctypes.create_string_buffer(raw_bytes, len(raw_bytes))
    handle = _LIB.ws_stroke_json_parse(ctypes.addressof(cb), len(raw_bytes))
    if not handle:
        return None
    try:
        cp_ptr = ctypes.c_void_p()
        n_glyphs = ctypes.c_size_t()
        gs_ptr = ctypes.c_void_p()
        n_gs = ctypes.c_size_t()
        ss_ptr = ctypes.c_void_p()
        n_ss = ctypes.c_size_t()
        pts_ptr = ctypes.c_void_p()
        n_pts = ctypes.c_size_t()
        asc = ctypes.c_double()
        desc = ctypes.c_double()
        rc = int(
            _LIB.ws_stroke_json_view(
                handle,
                ctypes.byref(cp_ptr),
                ctypes.byref(n_glyphs),
                ctypes.byref(gs_ptr),
                ctypes.byref(n_gs),
                ctypes.byref(ss_ptr),
                ctypes.byref(n_ss),
                ctypes.byref(pts_ptr),
                ctypes.byref(n_pts),
                ctypes.byref(asc),
                ctypes.byref(desc),
            )
        )
        if rc != 0 or not n_glyphs.value:
            return None

        ng = int(n_glyphs.value)
        cps = array.array("I")
        cps.frombytes(ctypes.string_at(cp_ptr.value, ng * 4))

        glyph_start = array.array("i")
        if n_gs.value:
            glyph_start.frombytes(ctypes.string_at(gs_ptr.value, int(n_gs.value) * 4))

        stroke_start = array.array("i")
        if n_ss.value:
            stroke_start.frombytes(ctypes.string_at(ss_ptr.value, int(n_ss.value) * 4))

        pts = array.array("d")
        if n_pts.value:
            pts.frombytes(ctypes.string_at(pts_ptr.value, int(n_pts.value) * 8))

        chars = {chr(cp): i for i, cp in enumerate(cps)}
        return chars, glyph_start, stroke_start, pts, float(asc.value), float(desc.value)
    finally:
        _LIB.ws_stroke_json_free(handle)


def _unpack_vec_out(handle: int) -> Optional[tuple[list, dict]]:
    """将 Rust `VecStrokeOut` 句柄解包为 `(Stroke 列表, 元信息字典)` 并自动释放句柄。"""
    from ..core.strokes import ROLE_GLYPH, ROLE_STRUCTURE, Stroke

    try:
        pts_ptr = ctypes.c_void_p()
        n_pts_len = ctypes.c_size_t()
        lens_ptr = ctypes.c_void_p()
        n_strokes = ctypes.c_size_t()
        closed_ptr = ctypes.c_void_p()
        roles_ptr = ctypes.c_void_p()
        meta_ptr = ctypes.c_void_p()
        meta_len = ctypes.c_size_t()
        rc = int(
            _LIB.ws_vec_out_view(
                handle,
                ctypes.byref(pts_ptr),
                ctypes.byref(n_pts_len),
                ctypes.byref(lens_ptr),
                ctypes.byref(n_strokes),
                ctypes.byref(closed_ptr),
                ctypes.byref(roles_ptr),
                ctypes.byref(meta_ptr),
                ctypes.byref(meta_len),
            )
        )
        if rc != 0:
            return None

        meta_bytes = (
            ctypes.string_at(meta_ptr.value, int(meta_len.value))
            if meta_len.value
            else b"{}"
        )
        meta = json.loads(meta_bytes.decode("utf-8"))

        ns = int(n_strokes.value)
        npts = int(n_pts_len.value)
        if ns == 0 or npts == 0:
            return [], meta

        pts_arr = array.array("d")
        pts_arr.frombytes(ctypes.string_at(pts_ptr.value, npts * 8))
        pairs = list(zip(pts_arr[0::2], pts_arr[1::2]))

        lens_arr = array.array("I")
        lens_arr.frombytes(ctypes.string_at(lens_ptr.value, ns * 4))
        closed_raw = ctypes.string_at(closed_ptr.value, ns)
        roles_raw = ctypes.string_at(roles_ptr.value, ns)

        strokes: list[Stroke] = []
        append = strokes.append
        cursor = 0
        for i in range(ns):
            ln = lens_arr[i]
            end = cursor + ln
            role = ROLE_GLYPH if roles_raw[i] == 1 else ROLE_STRUCTURE
            append(Stroke(pairs[cursor:end], bool(closed_raw[i]), role))
            cursor = end
        return strokes, meta
    finally:
        _LIB.ws_vec_out_free(handle)


def optimize_pdf_strokes_native(
    strokes: Sequence,
    tol_mm: float = 0.02,
    simplify_eps_mm: float = 0.03,
) -> Optional[list]:
    """使用 Rust 原生执行 PDF 矢量合理化（三角网格消边、共线去重与端点拼接）。"""
    if not is_available():
        return None
    from ..core.strokes import ROLE_GLYPH

    if not strokes:
        return []

    lens = array.array("I")
    closed = bytearray()
    roles = bytearray()
    pts_iter = []
    total_pts = 0
    for s in strokes:
        pts = s.points
        n = len(pts)
        if n == 0:
            continue
        lens.append(n)
        closed.append(1 if s.closed else 0)
        roles.append(1 if s.role == ROLE_GLYPH else 0)
        pts_iter.append(pts)
        total_pts += n

    ns = len(lens)
    if ns == 0 or total_pts == 0:
        return []

    flat = array.array(
        "d", itertools.chain.from_iterable(itertools.chain.from_iterable(pts_iter))
    )
    closed_buf = (ctypes.c_uint8 * ns).from_buffer(closed)
    roles_buf = (ctypes.c_uint8 * ns).from_buffer(roles)
    handle = _LIB.ws_pdf_optimize_strokes(
        _array_addr(flat),
        total_pts,
        _array_addr(lens),
        ctypes.addressof(closed_buf),
        ctypes.addressof(roles_buf),
        ns,
        float(tol_mm),
        float(simplify_eps_mm),
    )
    if not handle:
        return None
    res = _unpack_vec_out(handle)
    return res[0] if res is not None else None


def interpret_pdf_stream_native(
    stream: bytes,
    xobj_blob: bytes = b"",
    *,
    rotate_deg: int = 0,
    tolerance_pt: float = 0.3,
    target_width_mm: Optional[float] = None,
    extra_bbox: Optional[tuple[float, float, float, float]] = None,
    optimize: bool = True,
    opt_tol_mm: float = 0.02,
    opt_simplify_eps_mm: float = 0.03,
) -> Optional[tuple[list, dict]]:
    """使用 Rust 原生解释 PDF 内容流并同步完成缩放与矢量优化。"""
    if not is_available():
        return None
    s_buf = ctypes.create_string_buffer(stream, len(stream)) if stream else None
    x_buf = ctypes.create_string_buffer(xobj_blob, len(xobj_blob)) if xobj_blob else None
    has_eb = 1 if extra_bbox is not None else 0
    eb_arr = (ctypes.c_double * 4)(*(extra_bbox if extra_bbox is not None else (0.0, 0.0, 0.0, 0.0)))
    handle = _LIB.ws_pdf_interpret_stream(
        ctypes.addressof(s_buf) if s_buf is not None else 0,
        len(stream),
        ctypes.addressof(x_buf) if x_buf is not None else 0,
        len(xobj_blob),
        int(rotate_deg),
        float(tolerance_pt),
        float(target_width_mm or 0.0),
        has_eb,
        ctypes.addressof(eb_arr),
        1 if optimize else 0,
        float(opt_tol_mm),
        float(opt_simplify_eps_mm),
    )
    if not handle:
        return None
    return _unpack_vec_out(handle)


def parse_svg_native(raw_bytes: bytes, tolerance: float = 0.1) -> Optional[tuple[list, list[str]]]:
    """使用 Rust 原生解析 SVG 字节流，返回 `(原始笔画, warnings)`；不支持复杂 CSS 时返回 None。"""
    if not is_available() or not raw_bytes:
        return None
    buf = ctypes.create_string_buffer(raw_bytes, len(raw_bytes))
    handle = _LIB.ws_svg_parse(ctypes.addressof(buf), len(raw_bytes), float(tolerance))
    if not handle:
        return None
    res = _unpack_vec_out(handle)
    if res is None:
        return None
    strokes, meta = res
    return strokes, list(meta.get("warnings") or [])


def inspect_dxf_native(utf8_bytes: bytes) -> Optional[dict]:
    """使用 Rust 原生探测 ASCII DXF 图层与单位信息。"""
    if not is_available() or not utf8_bytes:
        return None
    buf = ctypes.create_string_buffer(utf8_bytes, len(utf8_bytes))
    handle = _LIB.ws_dxf_inspect(ctypes.addressof(buf), len(utf8_bytes))
    if not handle:
        return None
    res = _unpack_vec_out(handle)
    if res is None:
        return None
    return res[1]


def parse_dxf_native(
    utf8_bytes: bytes,
    target_width_mm: Optional[float] = None,
    tolerance: float = 0.1,
    unit_override: Optional[str] = None,
    layers: Optional[Sequence[str]] = None,
) -> Optional[tuple[list, dict]]:
    """使用 Rust 原生解析 ASCII DXF 并归一化到 mm。"""
    if not is_available() or not utf8_bytes:
        return None
    buf = ctypes.create_string_buffer(utf8_bytes, len(utf8_bytes))
    u_bytes = (unit_override or "").encode("utf-8")
    u_buf = ctypes.create_string_buffer(u_bytes, len(u_bytes)) if u_bytes else None
    l_str = "\n".join(str(x).strip() for x in (layers or ()) if str(x).strip())
    l_bytes = l_str.encode("utf-8")
    l_buf = ctypes.create_string_buffer(l_bytes, len(l_bytes)) if l_bytes else None
    handle = _LIB.ws_dxf_parse(
        ctypes.addressof(buf),
        len(utf8_bytes),
        float(target_width_mm or 0.0),
        float(tolerance),
        ctypes.addressof(u_buf) if u_buf is not None else 0,
        len(u_bytes),
        ctypes.addressof(l_buf) if l_buf is not None else 0,
        len(l_bytes),
    )
    if not handle:
        return None
    return _unpack_vec_out(handle)
