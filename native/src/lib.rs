//! WriterStudio 原生加速库 C-ABI 导出与单元测试。

pub mod dxf_parser;
pub mod gcode;
pub mod gfont;
pub mod mesh;
pub mod optimizer;
pub mod pdf_stream;
pub mod perturb;
pub mod project_json;
pub mod raster;
pub mod stroke_json;
pub mod svg_parser;
pub mod vec_common;

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;

use dxf_parser::{inspect_dxf_utf8, parse_dxf_utf8};
use gcode::{generate_gcode_body, GCodeBodyOut, GCodeParams};
use gfont::{classify_frames, decrypt_header};
use mesh::StrokeMesh;
use optimizer::{merge_touching_grid, optimize_order_grid, MergeTouchingOut};
use pdf_stream::interpret_pdf_stream_native;
use perturb::{perturb_batch, PerturbBatchOut};
use project_json::{split_project_json, ProjectSplitOut};
use raster::{render_mesh, RenderCanvas};
use stroke_json::{parse_stroke_json_bytes, StrokeJsonOut};
use svg_parser::parse_svg_bytes;
use vec_common::{optimize_pdf_strokes_native, NativeStroke, VecStrokeOut};

const ABI_VERSION: u32 = 4;

#[no_mangle]
pub extern "C" fn ws_native_abi_version() -> u32 {
    ABI_VERSION
}

/// 从平铺顶点数组构建 `StrokeMesh` 句柄；失败返回空指针。
///
/// # Safety
/// 调用方必须保证 `points_xy`（至少 `n_points * 2`）、`stroke_lens`（至少 `n_strokes`）、
/// `stroke_closed`（至少 `n_strokes`）在非零长度时指向有效可读内存。
#[no_mangle]
pub unsafe extern "C" fn ws_mesh_create(
    points_xy: *const f32,
    n_points: usize,
    stroke_lens: *const u32,
    stroke_closed: *const u8,
    n_strokes: usize,
) -> *mut StrokeMesh {
    let res = catch_unwind(|| {
        let pts = if n_points == 0 {
            &[]
        } else {
            if points_xy.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(points_xy, n_points.saturating_mul(2))
        };
        let (lens, closed) = if n_strokes == 0 {
            (&[][..], &[][..])
        } else {
            if stroke_lens.is_null() || stroke_closed.is_null() {
                return std::ptr::null_mut();
            }
            (
                slice::from_raw_parts(stroke_lens, n_strokes),
                slice::from_raw_parts(stroke_closed, n_strokes),
            )
        };
        match StrokeMesh::from_raw(pts, lens, closed) {
            Ok(mesh) => Box::into_raw(Box::new(mesh)),
            Err(_) => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 释放 `StrokeMesh` 句柄。
///
/// # Safety
/// `mesh` 必须由 `ws_mesh_create` 返回且未被释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_mesh_free(mesh: *mut StrokeMesh) {
    if !mesh.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(mesh));
        }));
    }
}

/// 读取 `StrokeMesh` 本地包围盒 `[min_x, min_y, max_x, max_y]`。
/// 返回 `1` 表示有效包围盒，`0` 表示为空，`-1` 表示参数非法。
///
/// # Safety
/// `mesh` 必须有效，`out_bbox4` 至少可写 4 个 `f32`。
#[no_mangle]
pub unsafe extern "C" fn ws_mesh_bbox(mesh: *const StrokeMesh, out_bbox4: *mut f32) -> i32 {
    let res = catch_unwind(|| {
        if mesh.is_null() || out_bbox4.is_null() {
            return -1;
        }
        let m = &*mesh;
        match m.bbox {
            Some(b) => {
                let out = slice::from_raw_parts_mut(out_bbox4, 4);
                out.copy_from_slice(&b);
                1
            }
            None => 0,
        }
    });
    res.unwrap_or(-1)
}

/// 读取统计信息 `(n_strokes, n_points)`。
///
/// # Safety
/// `mesh` 必须有效，`out_strokes` / `out_points` 可选非空。
#[no_mangle]
pub unsafe extern "C" fn ws_mesh_stats(
    mesh: *const StrokeMesh,
    out_strokes: *mut usize,
    out_points: *mut usize,
) -> i32 {
    let res = catch_unwind(|| {
        if mesh.is_null() {
            return -1;
        }
        let m = &*mesh;
        if !out_strokes.is_null() {
            *out_strokes = m.strokes.len();
        }
        if !out_points.is_null() {
            *out_points = m.total_points;
        }
        0
    });
    res.unwrap_or(-1)
}

/// 本地坐标点命中测试：返回 `1` 命中、`0` 未命中、`-1` 错误。
///
/// # Safety
/// `mesh` 必须有效。
#[no_mangle]
pub unsafe extern "C" fn ws_mesh_hit_test(
    mesh: *const StrokeMesh,
    x: f32,
    y: f32,
    radius: f32,
) -> i32 {
    let res = catch_unwind(|| {
        if mesh.is_null() {
            return -1;
        }
        if (&*mesh).hit_test(x, y, radius) {
            1
        } else {
            0
        }
    });
    res.unwrap_or(-1)
}

/// 创建可复用光栅化上下文 `RenderCanvas`。
#[no_mangle]
pub extern "C" fn ws_canvas_create() -> *mut RenderCanvas {
    catch_unwind(|| Box::into_raw(Box::new(RenderCanvas::new()))).unwrap_or(std::ptr::null_mut())
}

/// 释放 `RenderCanvas`。
///
/// # Safety
/// `canvas` 必须由 `ws_canvas_create` 返回且未释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_canvas_free(canvas: *mut RenderCanvas) {
    if !canvas.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(canvas));
        }));
    }
}

/// 将 `mesh` 光栅化到 `out_bgra`。
/// 返回 `1` 表示有内容/已绘制，`0` 表示全部被裁剪为空，`-1` 表示参数或内部错误。
///
/// # Safety
/// `canvas` 与 `mesh` 必须有效，`transform6` 指向 6 个 `f64`，`out_bgra` 至少可写
/// `(height - 1) * stride_bytes + width * 4` 字节（`width > 0 && height > 0` 时）。
#[no_mangle]
pub unsafe extern "C" fn ws_mesh_render(
    canvas: *mut RenderCanvas,
    mesh: *const StrokeMesh,
    transform6: *const f64,
    out_bgra: *mut u8,
    width: u32,
    height: u32,
    stride_bytes: usize,
    stroke_width_px: f32,
    rgba: u32,
    clear_mode: u32,
    bg_rgb: u32,
    draw_single_points: u8,
) -> i32 {
    let res = catch_unwind(AssertUnwindSafe(|| {
        if canvas.is_null() || mesh.is_null() || transform6.is_null() {
            return -1;
        }
        let w = width as usize;
        let h = height as usize;
        if w == 0 || h == 0 {
            return 0;
        }
        if out_bgra.is_null() {
            return -1;
        }
        let min_stride = match w.checked_mul(4) {
            Some(v) => v,
            None => return -1,
        };
        if stride_bytes < min_stride {
            return -1;
        }
        let req_len = match (h - 1).checked_mul(stride_bytes).and_then(|v| v.checked_add(min_stride)) {
            Some(v) => v,
            None => return -1,
        };
        let t_slice = slice::from_raw_parts(transform6, 6);
        let t_arr: [f64; 6] = [
            t_slice[0], t_slice[1], t_slice[2], t_slice[3], t_slice[4], t_slice[5],
        ];
        let out_slice = slice::from_raw_parts_mut(out_bgra, req_len);
        let rgba_arr = [
            ((rgba >> 24) & 0xFF) as u8,
            ((rgba >> 16) & 0xFF) as u8,
            ((rgba >> 8) & 0xFF) as u8,
            (rgba & 0xFF) as u8,
        ];
        let bg_arr = [
            ((bg_rgb >> 16) & 0xFF) as u8,
            ((bg_rgb >> 8) & 0xFF) as u8,
            (bg_rgb & 0xFF) as u8,
        ];

        match render_mesh(
            &mut *canvas,
            &*mesh,
            &t_arr,
            out_slice,
            w,
            h,
            stride_bytes,
            stroke_width_px,
            rgba_arr,
            clear_mode,
            bg_arr,
            draw_single_points != 0,
        ) {
            Ok(true) => 1,
            Ok(false) => 0,
            Err(_) => -1,
        }
    }));
    res.unwrap_or(-1)
}

/// 笔序贪心最近邻优化：返回 `0` 成功，`-1` 失败。
///
/// # Safety
/// `starts` 与 `ends` 长度为 `2 * n`；`out_indices` 与 `out_reversed` 长度为 `n`。
#[no_mangle]
pub unsafe extern "C" fn ws_optimize_order(
    starts: *const f64,
    ends: *const f64,
    n: usize,
    start_x: f64,
    start_y: f64,
    allow_reverse: u8,
    out_indices: *mut u32,
    out_reversed: *mut u8,
) -> i32 {
    let res = catch_unwind(AssertUnwindSafe(|| {
        if n == 0 {
            return 0;
        }
        if starts.is_null() || ends.is_null() || out_indices.is_null() || out_reversed.is_null() {
            return -1;
        }
        let s_slice = slice::from_raw_parts(starts, n * 2);
        let e_slice = slice::from_raw_parts(ends, n * 2);
        let idx_slice = slice::from_raw_parts_mut(out_indices, n);
        let rev_slice = slice::from_raw_parts_mut(out_reversed, n);
        match optimize_order_grid(
            s_slice,
            e_slice,
            [start_x, start_y],
            allow_reverse != 0,
            idx_slice,
            rev_slice,
        ) {
            Ok(()) => 0,
            Err(_) => -1,
        }
    }));
    res.unwrap_or(-1)
}

// ===========================================================================
// ABI v2: .gfont 解密与盒形字检测 / 批量手写扰动 / 相接合并 / G-code 主体生成
// ===========================================================================

/// 通用字节缓冲句柄（供变长输出返回给 Python）。
pub struct ByteBufOut {
    pub data: Vec<u8>,
}

/// 释放 `ByteBufOut`。
///
/// # Safety
/// `buf` 必须由本库返回且未释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_bytes_free(buf: *mut ByteBufOut) {
    if !buf.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(buf));
        }));
    }
}

/// 读取 `ByteBufOut` 指针与长度。
///
/// # Safety
/// `buf` 必须有效。
#[no_mangle]
pub unsafe extern "C" fn ws_bytes_view(
    buf: *const ByteBufOut,
    out_ptr: *mut *const u8,
    out_len: *mut usize,
) -> i32 {
    let res = catch_unwind(|| {
        if buf.is_null() {
            return -1;
        }
        let b = &*buf;
        if !out_ptr.is_null() {
            *out_ptr = b.data.as_ptr();
        }
        if !out_len.is_null() {
            *out_len = b.data.len();
        }
        0
    });
    res.unwrap_or(-1)
}

/// `.gfont` 头部 XTEA+CBC 解密。
///
/// # Safety
/// `enc_ptr` 在 `enc_len > 0` 时必须有效。
#[no_mangle]
pub unsafe extern "C" fn ws_gfont_decrypt_header(
    enc_ptr: *const u8,
    enc_len: usize,
) -> *mut ByteBufOut {
    let res = catch_unwind(|| {
        let enc = if enc_len == 0 {
            &[][..]
        } else {
            if enc_ptr.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(enc_ptr, enc_len)
        };
        Box::into_raw(Box::new(ByteBufOut {
            data: decrypt_header(enc),
        }))
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 批量 `.gfont` 盒形字几何检测：返回 `0` 成功，`-1` 失败。
///
/// # Safety
/// 各指针在对应长度非零时必须有效。
#[no_mangle]
pub unsafe extern "C" fn ws_gfont_classify_frames(
    pts_xy: *const f32,
    n_pts: usize,
    stroke_start: *const i32,
    n_stroke_start: usize,
    glyph_start: *const i32,
    n_glyph_start: usize,
    cand_glyphs: *const i32,
    n_cand: usize,
    out_flags: *mut u8,
) -> i32 {
    let res = catch_unwind(AssertUnwindSafe(|| {
        if n_cand == 0 {
            return 0;
        }
        if pts_xy.is_null()
            || stroke_start.is_null()
            || glyph_start.is_null()
            || cand_glyphs.is_null()
            || out_flags.is_null()
        {
            return -1;
        }
        let pts = slice::from_raw_parts(pts_xy, n_pts.saturating_mul(2));
        let ss = slice::from_raw_parts(stroke_start, n_stroke_start);
        let gs = slice::from_raw_parts(glyph_start, n_glyph_start);
        let cands = slice::from_raw_parts(cand_glyphs, n_cand);
        let out = slice::from_raw_parts_mut(out_flags, n_cand);
        classify_frames(pts, ss, gs, cands, out);
        0
    }));
    res.unwrap_or(-1)
}

/// 批量手写几何扰动。
///
/// # Safety
/// 输入指针在对应长度非零时必须指向有效可读内存。
#[no_mangle]
pub unsafe extern "C" fn ws_perturb_batch(
    in_pts: *const f64,
    n_pts: usize,
    in_lens: *const u32,
    in_flags: *const u8,
    stroke_char_idx: *const i32,
    n_strokes: usize,
    char_params: *const f64,
    n_chars: usize,
    stroke_params: *const f64,
    smoothing: f64,
    flare_mm: f64,
    simplify_mm: f64,
) -> *mut PerturbBatchOut {
    let res = catch_unwind(|| {
        let pts = if n_pts == 0 {
            &[][..]
        } else {
            if in_pts.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(in_pts, n_pts * 2)
        };
        let (lens, flags, cidx, sp) = if n_strokes == 0 {
            (&[][..], &[][..], &[][..], &[][..])
        } else {
            if in_lens.is_null()
                || in_flags.is_null()
                || stroke_char_idx.is_null()
                || stroke_params.is_null()
            {
                return std::ptr::null_mut();
            }
            (
                slice::from_raw_parts(in_lens, n_strokes),
                slice::from_raw_parts(in_flags, n_strokes),
                slice::from_raw_parts(stroke_char_idx, n_strokes),
                slice::from_raw_parts(stroke_params, n_strokes * 6),
            )
        };
        let cp = if n_chars == 0 {
            &[][..]
        } else {
            if char_params.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(char_params, n_chars * 7)
        };
        match perturb_batch(
            pts,
            lens,
            flags,
            cidx,
            cp,
            sp,
            smoothing,
            flare_mm,
            simplify_mm,
        ) {
            Ok(out) => Box::into_raw(Box::new(out)),
            Err(_) => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 读取 `PerturbBatchOut` 数据视图。
///
/// # Safety
/// `out` 必须有效。
#[no_mangle]
pub unsafe extern "C" fn ws_perturb_batch_view(
    out: *const PerturbBatchOut,
    pts_ptr: *mut *const f64,
    n_pts: *mut usize,
    lens_ptr: *mut *const u32,
    n_strokes: *mut usize,
) -> i32 {
    let res = catch_unwind(|| {
        if out.is_null() {
            return -1;
        }
        let o = &*out;
        if !pts_ptr.is_null() {
            *pts_ptr = o.pts.as_ptr();
        }
        if !n_pts.is_null() {
            *n_pts = o.pts.len() / 2;
        }
        if !lens_ptr.is_null() {
            *lens_ptr = o.lens.as_ptr();
        }
        if !n_strokes.is_null() {
            *n_strokes = o.lens.len();
        }
        0
    });
    res.unwrap_or(-1)
}

/// 释放 `PerturbBatchOut`。
///
/// # Safety
/// `out` 必须由 `ws_perturb_batch` 返回且未释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_perturb_batch_free(out: *mut PerturbBatchOut) {
    if !out.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(out));
        }));
    }
}

/// 开放笔画相接合并（网格加速）。
///
/// # Safety
/// `starts` 与 `ends` 长度为 `2 * n`。
#[no_mangle]
pub unsafe extern "C" fn ws_merge_touching(
    starts: *const f64,
    ends: *const f64,
    n: usize,
    tolerance: f64,
) -> *mut MergeTouchingOut {
    let res = catch_unwind(|| {
        let (s_slice, e_slice) = if n == 0 {
            (&[][..], &[][..])
        } else {
            if starts.is_null() || ends.is_null() {
                return std::ptr::null_mut();
            }
            (
                slice::from_raw_parts(starts, n * 2),
                slice::from_raw_parts(ends, n * 2),
            )
        };
        match merge_touching_grid(s_slice, e_slice, tolerance) {
            Ok(out) => Box::into_raw(Box::new(out)),
            Err(_) => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 读取 `MergeTouchingOut` 视图。
///
/// # Safety
/// `out` 必须有效。
#[no_mangle]
pub unsafe extern "C" fn ws_merge_touching_view(
    out: *const MergeTouchingOut,
    offsets_ptr: *mut *const u32,
    n_offsets: *mut usize,
    indices_ptr: *mut *const u32,
    rev_ptr: *mut *const u8,
    n_members: *mut usize,
) -> i32 {
    let res = catch_unwind(|| {
        if out.is_null() {
            return -1;
        }
        let o = &*out;
        if !offsets_ptr.is_null() {
            *offsets_ptr = o.chain_offsets.as_ptr();
        }
        if !n_offsets.is_null() {
            *n_offsets = o.chain_offsets.len();
        }
        if !indices_ptr.is_null() {
            *indices_ptr = o.member_indices.as_ptr();
        }
        if !rev_ptr.is_null() {
            *rev_ptr = o.member_reversed.as_ptr();
        }
        if !n_members.is_null() {
            *n_members = o.member_indices.len();
        }
        0
    });
    res.unwrap_or(-1)
}

/// 释放 `MergeTouchingOut`。
///
/// # Safety
/// `out` 必须由 `ws_merge_touching` 返回且未释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_merge_touching_free(out: *mut MergeTouchingOut) {
    if !out.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(out));
        }));
    }
}

/// 生成 G-code 主体指令与统计量。
///
/// # Safety
/// 各指针参数必须合法且指向有效 UTF-8 字符串 / 数值数组。
#[no_mangle]
pub unsafe extern "C" fn ws_gcode_body_generate(
    pts_xy: *const f64,
    n_pts: usize,
    stroke_lens: *const u32,
    n_strokes: usize,
    page_h: f64,
    flags: u32,
    offset_x: f64,
    offset_y: f64,
    start_pt_x: f64,
    start_pt_y: f64,
    decimals: u32,
    entry_taper_mm: f64,
    stroke_taper_mm: f64,
    pen_down_z: f64,
    pen_up_z: f64,
    slope_cap: f64,
    pen_up_ptr: *const u8,
    pen_up_len: usize,
    pen_down_ptr: *const u8,
    pen_down_len: usize,
    pen_z_feed_ptr: *const u8,
    pen_z_feed_len: usize,
    draw_feed_ptr: *const u8,
    draw_feed_len: usize,
    pen_on_delay_ptr: *const u8,
    pen_on_delay_len: usize,
) -> *mut GCodeBodyOut {
    let res = catch_unwind(|| {
        if n_pts == 0 || n_strokes == 0 || pts_xy.is_null() || stroke_lens.is_null() {
            return std::ptr::null_mut();
        }
        let read_str = |ptr: *const u8, len: usize| -> Result<&str, ()> {
            if len == 0 {
                return Ok("");
            }
            if ptr.is_null() {
                return Err(());
            }
            std::str::from_utf8(slice::from_raw_parts(ptr, len)).map_err(|_| ())
        };
        let Ok(pen_up) = read_str(pen_up_ptr, pen_up_len) else {
            return std::ptr::null_mut();
        };
        let Ok(pen_down) = read_str(pen_down_ptr, pen_down_len) else {
            return std::ptr::null_mut();
        };
        let Ok(pen_z_feed) = read_str(pen_z_feed_ptr, pen_z_feed_len) else {
            return std::ptr::null_mut();
        };
        let Ok(draw_feed) = read_str(draw_feed_ptr, draw_feed_len) else {
            return std::ptr::null_mut();
        };
        let Ok(pen_on_delay) = read_str(pen_on_delay_ptr, pen_on_delay_len) else {
            return std::ptr::null_mut();
        };

        let pts = slice::from_raw_parts(pts_xy, n_pts * 2);
        let slens = slice::from_raw_parts(stroke_lens, n_strokes);
        let params = GCodeParams {
            page_h,
            swap_xy: (flags & 1) != 0,
            invert_x: (flags & 2) != 0,
            invert_y: (flags & 4) != 0,
            has_start_pt: (flags & 8) != 0,
            do_taper: (flags & 16) != 0,
            offset_x,
            offset_y,
            start_pt_x,
            start_pt_y,
            decimals,
            entry_taper_mm,
            stroke_taper_mm,
            pen_down_z,
            pen_up_z,
            slope_cap,
        };
        match generate_gcode_body(
            pts,
            slens,
            &params,
            pen_up,
            pen_down,
            pen_z_feed,
            draw_feed,
            pen_on_delay,
        ) {
            Ok(out) => Box::into_raw(Box::new(out)),
            Err(_) => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 读取 `GCodeBodyOut` 视图与统计字段。
///
/// # Safety
/// `out` 必须有效。
#[no_mangle]
pub unsafe extern "C" fn ws_gcode_body_view(
    out: *const GCodeBodyOut,
    text_ptr: *mut *const u8,
    text_len: *mut usize,
    draw_len: *mut f64,
    travel_len: *mut f64,
    start_x: *mut f64,
    start_y: *mut f64,
    point_count: *mut usize,
    stroke_lens_ptr: *mut *const f64,
    n_stroke_lens: *mut usize,
    travel_lens_ptr: *mut *const f64,
    n_travel_lens: *mut usize,
) -> i32 {
    let res = catch_unwind(|| {
        if out.is_null() {
            return -1;
        }
        let o = &*out;
        if !text_ptr.is_null() {
            *text_ptr = o.text.as_ptr();
        }
        if !text_len.is_null() {
            *text_len = o.text.len();
        }
        if !draw_len.is_null() {
            *draw_len = o.draw_len;
        }
        if !travel_len.is_null() {
            *travel_len = o.travel_len;
        }
        if !start_x.is_null() {
            *start_x = o.start_x;
        }
        if !start_y.is_null() {
            *start_y = o.start_y;
        }
        if !point_count.is_null() {
            *point_count = o.point_count;
        }
        if !stroke_lens_ptr.is_null() {
            *stroke_lens_ptr = o.stroke_lens.as_ptr();
        }
        if !n_stroke_lens.is_null() {
            *n_stroke_lens = o.stroke_lens.len();
        }
        if !travel_lens_ptr.is_null() {
            *travel_lens_ptr = o.travel_lens.as_ptr();
        }
        if !n_travel_lens.is_null() {
            *n_travel_lens = o.travel_lens.len();
        }
        0
    });
    res.unwrap_or(-1)
}

/// 释放 `GCodeBodyOut`。
///
/// # Safety
/// `out` 必须由 `ws_gcode_body_generate` 返回且未释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_gcode_body_free(out: *mut GCodeBodyOut) {
    if !out.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(out));
        }));
    }
}

/// 切分 `.wsproj` JSON：剥离顶层 `history_pool` 并生成紧凑池切片；失败返回空指针。
///
/// # Safety
/// `data` 在 `len > 0` 时必须指向至少 `len` 字节有效可读内存。
#[no_mangle]
pub unsafe extern "C" fn ws_project_split(data: *const u8, len: usize) -> *mut ProjectSplitOut {
    let res = catch_unwind(|| {
        let buf = if len == 0 {
            &[]
        } else {
            if data.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(data, len)
        };
        match split_project_json(buf) {
            Some(out) => Box::into_raw(Box::new(out)),
            None => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 读取 `ProjectSplitOut` 各内部缓冲区只读视图。
///
/// # Safety
/// `out` 必须由 `ws_project_split` 返回且尚未释放，各非空输出指针有效可写。
#[no_mangle]
pub unsafe extern "C" fn ws_project_split_view(
    out: *const ProjectSplitOut,
    trimmed_ptr: *mut *const u8,
    trimmed_len: *mut usize,
    blob_ptr: *mut *const u8,
    blob_len: *mut usize,
    offsets_ptr: *mut *const usize,
    n_offsets: *mut usize,
    flags_ptr: *mut *const u8,
    n_flags: *mut usize,
) -> i32 {
    let res = catch_unwind(|| {
        if out.is_null() {
            return -1;
        }
        let o = &*out;
        if !trimmed_ptr.is_null() {
            *trimmed_ptr = o.trimmed_json.as_ptr();
        }
        if !trimmed_len.is_null() {
            *trimmed_len = o.trimmed_json.len();
        }
        if !blob_ptr.is_null() {
            *blob_ptr = o.pool_blob.as_ptr();
        }
        if !blob_len.is_null() {
            *blob_len = o.pool_blob.len();
        }
        if !offsets_ptr.is_null() {
            *offsets_ptr = o.pool_offsets.as_ptr();
        }
        if !n_offsets.is_null() {
            *n_offsets = o.pool_offsets.len();
        }
        if !flags_ptr.is_null() {
            *flags_ptr = o.pool_flags.as_ptr();
        }
        if !n_flags.is_null() {
            *n_flags = o.pool_flags.len();
        }
        0
    });
    res.unwrap_or(-1)
}

/// 释放 `ProjectSplitOut`。
///
/// # Safety
/// `out` 必须由 `ws_project_split` 返回且未释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_project_split_free(out: *mut ProjectSplitOut) {
    if !out.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(out));
        }));
    }
}

/// 解析单线笔画 JSON 字库（`STRK-*.json`），失败返回空指针。
///
/// # Safety
/// `data` 在 `len > 0` 时必须指向至少 `len` 字节有效可读内存。
#[no_mangle]
pub unsafe extern "C" fn ws_stroke_json_parse(data: *const u8, len: usize) -> *mut StrokeJsonOut {
    let res = catch_unwind(|| {
        let buf = if len == 0 {
            &[]
        } else {
            if data.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(data, len)
        };
        match parse_stroke_json_bytes(buf) {
            Some(out) => Box::into_raw(Box::new(out)),
            None => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 读取 `StrokeJsonOut` 各内部缓冲区与字体度量。
///
/// # Safety
/// `out` 必须由 `ws_stroke_json_parse` 返回且尚未释放，各非空输出指针有效可写。
#[no_mangle]
pub unsafe extern "C" fn ws_stroke_json_view(
    out: *const StrokeJsonOut,
    codepoints_ptr: *mut *const u32,
    n_glyphs: *mut usize,
    glyph_start_ptr: *mut *const i32,
    n_glyph_start: *mut usize,
    stroke_start_ptr: *mut *const i32,
    n_stroke_start: *mut usize,
    pts_ptr: *mut *const f64,
    n_pts_len: *mut usize,
    ascent: *mut f64,
    descent: *mut f64,
) -> i32 {
    let res = catch_unwind(|| {
        if out.is_null() {
            return -1;
        }
        let o = &*out;
        if !codepoints_ptr.is_null() {
            *codepoints_ptr = o.codepoints.as_ptr();
        }
        if !n_glyphs.is_null() {
            *n_glyphs = o.codepoints.len();
        }
        if !glyph_start_ptr.is_null() {
            *glyph_start_ptr = o.glyph_start.as_ptr();
        }
        if !n_glyph_start.is_null() {
            *n_glyph_start = o.glyph_start.len();
        }
        if !stroke_start_ptr.is_null() {
            *stroke_start_ptr = o.stroke_start.as_ptr();
        }
        if !n_stroke_start.is_null() {
            *n_stroke_start = o.stroke_start.len();
        }
        if !pts_ptr.is_null() {
            *pts_ptr = o.pts.as_ptr();
        }
        if !n_pts_len.is_null() {
            *n_pts_len = o.pts.len();
        }
        if !ascent.is_null() {
            *ascent = o.ascent;
        }
        if !descent.is_null() {
            *descent = o.descent;
        }
        0
    });
    res.unwrap_or(-1)
}

/// 释放 `StrokeJsonOut`。
///
/// # Safety
/// `out` 必须由 `ws_stroke_json_parse` 返回且未释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_stroke_json_free(out: *mut StrokeJsonOut) {
    if !out.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(out));
        }));
    }
}

/// 读取 `VecStrokeOut` 内部坐标数组、笔画元信息与 JSON 摘要视图。
///
/// # Safety
/// `out` 必须由矢量导入/优化函数返回且尚未释放，各非空输出指针有效可写。
#[no_mangle]
pub unsafe extern "C" fn ws_vec_out_view(
    out: *const VecStrokeOut,
    pts_ptr: *mut *const f64,
    n_pts_len: *mut usize,
    lens_ptr: *mut *const u32,
    n_strokes: *mut usize,
    closed_ptr: *mut *const u8,
    roles_ptr: *mut *const u8,
    meta_ptr: *mut *const u8,
    meta_len: *mut usize,
) -> i32 {
    let res = catch_unwind(|| {
        if out.is_null() {
            return -1;
        }
        let o = &*out;
        if !pts_ptr.is_null() {
            *pts_ptr = o.points_xy.as_ptr();
        }
        if !n_pts_len.is_null() {
            *n_pts_len = o.points_xy.len();
        }
        if !lens_ptr.is_null() {
            *lens_ptr = o.stroke_lens.as_ptr();
        }
        if !n_strokes.is_null() {
            *n_strokes = o.stroke_lens.len();
        }
        if !closed_ptr.is_null() {
            *closed_ptr = o.stroke_closed.as_ptr();
        }
        if !roles_ptr.is_null() {
            *roles_ptr = o.stroke_roles.as_ptr();
        }
        if !meta_ptr.is_null() {
            *meta_ptr = o.meta_json.as_ptr();
        }
        if !meta_len.is_null() {
            *meta_len = o.meta_json.len();
        }
        0
    });
    res.unwrap_or(-1)
}

/// 释放 `VecStrokeOut`。
///
/// # Safety
/// `out` 必须由矢量导入/优化函数返回且未释放，或为空指针。
#[no_mangle]
pub unsafe extern "C" fn ws_vec_out_free(out: *mut VecStrokeOut) {
    if !out.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            drop(Box::from_raw(out));
        }));
    }
}

/// 矢量合理化（三角网格消边、共线去重、端点拼接），失败返回空指针。
///
/// # Safety
/// 当 `n_points > 0` / `n_strokes > 0` 时调用方必须保证对应指针有效可读。
#[no_mangle]
pub unsafe extern "C" fn ws_pdf_optimize_strokes(
    pts_xy: *const f64,
    n_points: usize,
    lens: *const u32,
    closed: *const u8,
    roles: *const u8,
    n_strokes: usize,
    tol_mm: f64,
    simplify_eps_mm: f64,
) -> *mut VecStrokeOut {
    let res = catch_unwind(|| {
        if n_strokes == 0 || n_points == 0 {
            return Box::into_raw(Box::new(VecStrokeOut::from_strokes(&[], "{}".to_string())));
        }
        if pts_xy.is_null() || lens.is_null() || closed.is_null() || roles.is_null() {
            return std::ptr::null_mut();
        }
        let xy = slice::from_raw_parts(pts_xy, n_points.saturating_mul(2));
        let lens_s = slice::from_raw_parts(lens, n_strokes);
        let closed_s = slice::from_raw_parts(closed, n_strokes);
        let roles_s = slice::from_raw_parts(roles, n_strokes);

        let mut strokes = Vec::with_capacity(n_strokes);
        let mut cursor = 0usize;
        for i in 0..n_strokes {
            let l = lens_s[i] as usize;
            if cursor.saturating_add(l) > n_points {
                return std::ptr::null_mut();
            }
            let mut pts = Vec::with_capacity(l);
            for k in 0..l {
                let idx = (cursor + k) * 2;
                pts.push([xy[idx], xy[idx + 1]]);
            }
            cursor += l;
            strokes.push(NativeStroke {
                pts,
                closed: closed_s[i] != 0,
                role: roles_s[i],
            });
        }
        let optimized = optimize_pdf_strokes_native(&strokes, tol_mm, simplify_eps_mm);
        Box::into_raw(Box::new(VecStrokeOut::from_strokes(&optimized, "{}".to_string())))
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 解释 PDF 内容流（支持 XObject 与旋转）并完成缩放与可选矢量优化。
///
/// # Safety
/// 当长度或标志非零时，调用方必须保证指针有效可读。
#[no_mangle]
pub unsafe extern "C" fn ws_pdf_interpret_stream(
    stream_ptr: *const u8,
    stream_len: usize,
    xobj_ptr: *const u8,
    xobj_len: usize,
    rotate_deg: i32,
    tolerance_pt: f64,
    target_width_mm: f64,
    has_extra_bbox: u8,
    extra_bbox4: *const f64,
    do_optimize: u8,
    opt_tol_mm: f64,
    opt_simplify_eps_mm: f64,
) -> *mut VecStrokeOut {
    let res = catch_unwind(|| {
        let stream = if stream_len == 0 {
            &[]
        } else {
            if stream_ptr.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(stream_ptr, stream_len)
        };
        let xobj_blob = if xobj_len == 0 {
            &[]
        } else {
            if xobj_ptr.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(xobj_ptr, xobj_len)
        };
        let eb4 = if has_extra_bbox != 0 {
            if extra_bbox4.is_null() {
                return std::ptr::null_mut();
            }
            let s = slice::from_raw_parts(extra_bbox4, 4);
            [s[0], s[1], s[2], s[3]]
        } else {
            [0.0; 4]
        };
        match interpret_pdf_stream_native(
            stream,
            xobj_blob,
            rotate_deg,
            tolerance_pt,
            target_width_mm,
            has_extra_bbox != 0,
            eb4,
            do_optimize != 0,
            opt_tol_mm,
            opt_simplify_eps_mm,
        ) {
            Some(out) => Box::into_raw(Box::new(out)),
            None => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 解析 SVG 字节流，遇到复杂 CSS `<style>` 或异常结构时返回空指针供 Python 回退。
///
/// # Safety
/// `data` 在 `len > 0` 时必须指向至少 `len` 字节有效可读内存。
#[no_mangle]
pub unsafe extern "C" fn ws_svg_parse(
    data: *const u8,
    len: usize,
    tolerance: f64,
) -> *mut VecStrokeOut {
    let res = catch_unwind(|| {
        let buf = if len == 0 {
            &[]
        } else {
            if data.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(data, len)
        };
        match parse_svg_bytes(buf, tolerance) {
            Some(out) => Box::into_raw(Box::new(out)),
            None => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 解析 ASCII DXF UTF-8 字节流为归一化（mm）笔画与元数据。
///
/// # Safety
/// 当各长度非零时，调用方必须保证对应指针有效可读。
#[no_mangle]
pub unsafe extern "C" fn ws_dxf_parse(
    data: *const u8,
    len: usize,
    target_width_mm: f64,
    tolerance: f64,
    unit_ptr: *const u8,
    unit_len: usize,
    layers_ptr: *const u8,
    layers_len: usize,
) -> *mut VecStrokeOut {
    let res = catch_unwind(|| {
        let buf = if len == 0 {
            &[]
        } else {
            if data.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(data, len)
        };
        let unit_s = if unit_len == 0 {
            ""
        } else {
            if unit_ptr.is_null() {
                return std::ptr::null_mut();
            }
            std::str::from_utf8(slice::from_raw_parts(unit_ptr, unit_len)).unwrap_or("")
        };
        let layers_s = if layers_len == 0 {
            &[]
        } else {
            if layers_ptr.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(layers_ptr, layers_len)
        };
        match parse_dxf_utf8(buf, target_width_mm, tolerance, unit_s, layers_s) {
            Some(out) => Box::into_raw(Box::new(out)),
            None => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

/// 探测 ASCII DXF UTF-8 字节流的图层与单位信息。
///
/// # Safety
/// `data` 在 `len > 0` 时必须指向至少 `len` 字节有效可读内存。
#[no_mangle]
pub unsafe extern "C" fn ws_dxf_inspect(data: *const u8, len: usize) -> *mut VecStrokeOut {
    let res = catch_unwind(|| {
        let buf = if len == 0 {
            &[]
        } else {
            if data.is_null() {
                return std::ptr::null_mut();
            }
            slice::from_raw_parts(data, len)
        };
        match inspect_dxf_utf8(buf) {
            Some(out) => Box::into_raw(Box::new(out)),
            None => std::ptr::null_mut(),
        }
    });
    res.unwrap_or(std::ptr::null_mut())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pixel_argb(buf: &[u8], w: usize, x: usize, y: usize) -> (u8, u8, u8, u8) {
        let off = (y * w + x) * 4;
        let v = u32::from_ne_bytes([buf[off], buf[off + 1], buf[off + 2], buf[off + 3]]);
        (
            ((v >> 24) & 0xFF) as u8,
            ((v >> 16) & 0xFF) as u8,
            ((v >> 8) & 0xFF) as u8,
            (v & 0xFF) as u8,
        )
    }

    #[test]
    fn test_mesh_bbox_and_hit_test() {
        // 一条水平线 (0, 0) -> (10, 0) 与一个闭合三角形
        let pts = [0.0f32, 0.0, 10.0, 0.0, 20.0, 0.0, 24.0, 0.0, 22.0, 4.0];
        let lens = [2u32, 3u32];
        let closed = [0u8, 1u8];
        let mesh = StrokeMesh::from_raw(&pts, &lens, &closed).unwrap();
        assert_eq!(mesh.bbox, Some([0.0, 0.0, 24.0, 4.0]));

        // 线中段命中与容差外未命中
        assert!(mesh.hit_test(5.0, 0.5, 0.8));
        assert!(!mesh.hit_test(5.0, 1.2, 0.8));
        // 闭合边 (22,4)->(20,0) 附近命中
        assert!(mesh.hit_test(21.0, 2.0, 0.5));
        assert!(!mesh.hit_test(15.0, 2.0, 0.5));
    }

    #[test]
    fn test_raster_capsule_and_clipping() {
        // 线段 (2, 10) -> (30, 10)
        let pts = [2.0f32, 10.0, 30.0, 10.0];
        let lens = [2u32];
        let closed = [0u8];
        let mesh = StrokeMesh::from_raw(&pts, &lens, &closed).unwrap();
        let mut canvas = RenderCanvas::new();
        let w = 40;
        let h = 24;
        let mut buf = vec![0u8; w * h * 4];
        let t = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0];

        let drawn = render_mesh(
            &mut canvas,
            &mesh,
            &t,
            &mut buf,
            w,
            h,
            w * 4,
            2.0,
            [30, 30, 40, 255],
            1,
            [255, 255, 255],
            false,
        )
        .unwrap();
        assert!(drawn);
        // 中心线 (15, 10) 应全不透明
        let (a_mid, _, _, _) = pixel_argb(&buf, w, 15, 10);
        assert!(a_mid > 200, "中心像素 alpha 过低: {a_mid}");
        // 远离线段的角落 (0, 0) 应为透明
        let (a_far, _, _, _) = pixel_argb(&buf, w, 0, 0);
        assert_eq!(a_far, 0);

        // 完全移出视口外应返回 false
        let t_out = [1.0, 0.0, 0.0, 1.0, 500.0, 0.0];
        let drawn2 = render_mesh(
            &mut canvas,
            &mesh,
            &t_out,
            &mut buf,
            w,
            h,
            w * 4,
            2.0,
            [30, 30, 40, 255],
            1,
            [255, 255, 255],
            false,
        )
        .unwrap();
        assert!(!drawn2);
    }

    #[test]
    fn test_raster_single_point_and_opaque_clear() {
        let pts = [10.0f32, 10.0];
        let lens = [1u32];
        let closed = [0u8];
        let mesh = StrokeMesh::from_raw(&pts, &lens, &closed).unwrap();
        let mut canvas = RenderCanvas::new();
        let w = 24;
        let h = 24;
        let mut buf = vec![0u8; w * h * 4];
        let t = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0];

        let drawn = render_mesh(
            &mut canvas,
            &mesh,
            &t,
            &mut buf,
            w,
            h,
            w * 4,
            2.4,
            [17, 17, 17, 255],
            2,
            [255, 255, 255],
            true,
        )
        .unwrap();
        assert!(drawn);
        let (a_dot, r_dot, _, _) = pixel_argb(&buf, w, 10, 10);
        assert_eq!(a_dot, 255);
        assert!(r_dot < 30);
        let (a_bg, r_bg, g_bg, b_bg) = pixel_argb(&buf, w, 0, 0);
        assert_eq!((a_bg, r_bg, g_bg, b_bg), (255, 255, 255, 255));
    }

    #[test]
    fn test_optimize_order_matches_bruteforce() {
        // 构造含并列等距与反向候选的测试集
        let starts = [10.0, 0.0, 10.0, 0.0, 30.0, 5.0, 2.0, 1.0, 50.0, 20.0];
        let ends = [20.0, 0.0, 15.0, 4.0, 25.0, 5.0, 8.0, 1.0, 45.0, 10.0];
        let n = 5;
        let mut out_idx = vec![0u32; n];
        let mut out_rev = vec![0u8; n];
        optimize_order_grid(&starts, &ends, [0.0, 0.0], true, &mut out_idx, &mut out_rev).unwrap();

        // 暴力最近邻校验
        let mut used = vec![false; n];
        let mut cur = [0.0, 0.0];
        let mut exp_idx = Vec::new();
        let mut exp_rev = Vec::new();
        for _ in 0..n {
            let mut best = (f64::INFINITY, u32::MAX, u8::MAX);
            for i in 0..n {
                if used[i] {
                    continue;
                }
                let d0 = (cur[0] - starts[2 * i]).powi(2) + (cur[1] - starts[2 * i + 1]).powi(2);
                let c0 = (d0, i as u32, 0u8);
                if c0 < best {
                    best = c0;
                }
                let d1 = (cur[0] - ends[2 * i]).powi(2) + (cur[1] - ends[2 * i + 1]).powi(2);
                let c1 = (d1, i as u32, 1u8);
                if c1 < best {
                    best = c1;
                }
            }
            let idx = best.1 as usize;
            used[idx] = true;
            exp_idx.push(best.1);
            exp_rev.push(best.2);
            cur = if best.2 == 1 {
                [starts[2 * idx], starts[2 * idx + 1]]
            } else {
                [ends[2 * idx], ends[2 * idx + 1]]
            };
        }

        assert_eq!(out_idx, exp_idx);
        assert_eq!(out_rev, exp_rev);
    }

    #[test]
    fn test_gfont_classify_frames_basic() {
        // 构造一个空框「口」(0..10 x 0..10, 四边各1笔) 与一个非框「一」
        let pts: [f32; 20] = [
            0.0, 0.0, 0.0, 10.0, // 左
            10.0, 0.0, 10.0, 10.0, // 右
            0.0, 0.0, 10.0, 0.0, // 下
            0.0, 10.0, 10.0, 10.0, // 上
            0.0, 5.0, 10.0, 5.0, // 一横
        ];
        let ss = [0i32, 2, 4, 6, 8, 9, 10];
        let gs = [0i32, 4, 5];
        let cands = [0i32, 1];
        let mut out = [9u8; 2];
        classify_frames(&pts, &ss, &gs, &cands, &mut out);
        assert_eq!(out, [1, 0]);
    }

    #[test]
    fn test_merge_touching_basic() {
        let starts = [0.0, 0.0, 5.05, 0.0, 30.0, 0.0];
        let ends = [5.0, 0.0, 10.0, 0.0, 40.0, 0.0];
        let res = merge_touching_grid(&starts, &ends, 0.2).unwrap();
        assert_eq!(res.chain_offsets, vec![0, 2, 3]);
        assert_eq!(res.member_indices, vec![0, 1, 2]);
        assert_eq!(res.member_reversed, vec![0, 0, 0]);
    }

    #[test]
    fn test_perturb_batch_basic() {
        let in_pts = [0.0, 0.0, 10.0, 0.0];
        let in_lens = [2u32];
        let in_flags = [0u8];
        let cidx = [0i32];
        let cp = [0.0, 0.0, 2.0, 0.0, 0.0, 5.0, 3.0];
        let sp = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0];
        let out = perturb_batch(&in_pts, &in_lens, &in_flags, &cidx, &cp, &sp, 0.0, 0.0, 0.0).unwrap();
        assert_eq!(out.lens, vec![2]);
        assert_eq!(out.pts, vec![5.0, 3.0, 25.0, 3.0]);
    }

    #[test]
    fn test_gcode_body_basic() {
        let pts = [0.0, 5.0, 10.0, 5.0];
        let lens = [2u32];
        let p = GCodeParams {
            page_h: 80.0,
            swap_xy: false,
            invert_x: false,
            invert_y: false,
            offset_x: 0.0,
            offset_y: 0.0,
            has_start_pt: false,
            start_pt_x: 0.0,
            start_pt_y: 0.0,
            decimals: 3,
            do_taper: false,
            entry_taper_mm: 0.0,
            stroke_taper_mm: 0.0,
            pen_down_z: 2.0,
            pen_up_z: 0.0,
            slope_cap: 0.0,
        };
        let out = generate_gcode_body(&pts, &lens, &p, "M5", "M3 S800", "3000", "1500", "").unwrap();
        let text = String::from_utf8(out.text).unwrap();
        assert!(text.contains("G0 X0 Y75"));
        assert!(text.contains("G1 X10 Y75 F1500"));
        assert!((out.draw_len - 10.0).abs() < 1e-9);
    }

    #[test]
    fn test_project_split_basic() {
        let src = br#"{
          "format": "writerstudio-project",
          "history_pool": [
            { "name": "a", "pts": [ [1, 2], [3, 4] ] },
            123,
            { "text": "hello \"world\"\n", "u": "\u4e2d", "url": "a\/b" }
          ],
          "doc": {"objects": []}
        }"#;
        let out = split_project_json(src).unwrap();
        let trimmed = std::str::from_utf8(&out.trimmed_json).unwrap();
        assert!(trimmed.contains(r#""history_pool": null"#) || trimmed.contains(r#""history_pool":null"#));
        assert_eq!(out.pool_offsets.len(), 3);
        assert_eq!(out.pool_flags, vec![0, 1]);
        let item0 = std::str::from_utf8(&out.pool_blob[out.pool_offsets[0]..out.pool_offsets[1]]).unwrap();
        let item1 = std::str::from_utf8(&out.pool_blob[out.pool_offsets[1]..out.pool_offsets[2]]).unwrap();
        assert_eq!(item0, r#"{"name":"a","pts":[[1,2],[3,4]]}"#);
        assert_eq!(item1, r#"{"text":"hello \"world\"\n","u":"\u4e2d","url":"a\/b"}"#);

        // 仅含 `\/` 转义时也应置位 flag=1
        let slash_only = br#"{"history_pool":[{"url":"x\/y"}]}"#;
        let slash_out = split_project_json(slash_only).unwrap();
        assert_eq!(slash_out.pool_flags, vec![1]);

        // 非列表损坏 pool、损坏项、尾随逗号、括号错配均应返回 None 回退
        assert!(split_project_json(br#"{"history_pool":"not-a-list"}"#).is_none());
        assert!(split_project_json(br#"{"history_pool":[{"a": BROKEN}]}"#).is_none());
        assert!(split_project_json(br#"{"history_pool":[{"a": 1,}]}"#).is_none());
        assert!(split_project_json(br#"{"history_pool":[{"a": [1}}]}"#).is_none());
    }

    #[test]
    fn test_stroke_json_parse_basic() {
        let src = br#"{
          "U+4E00": [[[0.1, 0.5], [0.9, 0.5]]],
          "A": [[], [[0.0, 0.0], [0.5, 1.0], [1.0, 0.0]]],
          "bad_key": [[[0.0, 0.0]]]
        }"#;
        let out = parse_stroke_json_bytes(src).unwrap();
        assert_eq!(out.codepoints, vec![0x4E00, b'A' as u32]);
        assert_eq!(out.glyph_start, vec![0, 1, 2]);
        assert_eq!(out.stroke_start, vec![0, 2, 5]);
        assert_eq!(out.pts.len(), 10);
        assert!((out.ascent - 1.0).abs() < 1e-12);
        assert!((out.descent - (-0.2)).abs() < 1e-12);
    }
}
