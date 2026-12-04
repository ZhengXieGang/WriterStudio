//! 基于距离场胶囊扫描的实时抗锯齿笔画光栅化器。

use crate::mesh::{Chunk, StrokeMesh};

/// 可复用的渲染上下文，持有一块连续覆盖率缓冲与可见分块列表，避免每帧重复分配。
pub struct RenderCanvas {
    cov: Vec<u8>,
    visible_chunks: Vec<usize>,
}

impl RenderCanvas {
    pub fn new() -> Self {
        Self {
            cov: Vec::new(),
            visible_chunks: Vec::new(),
        }
    }
}

impl Default for RenderCanvas {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Clone, Copy)]
struct RasterParams {
    r_outer: f64,
    r_outer2: f64,
    r_inner2: f64,
    peak: f64,
    peak_u8: u8,
    width: usize,
    height: usize,
    draw_single_points: bool,
}

#[derive(Clone, Copy)]
struct ScreenSeg {
    x0: f32,
    y0: f32,
    x1: f32,
    y1: f32,
}

/// 将 `StrokeMesh` 按给定 `transform6` 直接光栅化到 `out_bgra`（`ARGB32_Premultiplied` / `RGB32` 内存布局）。
///
/// 返回 `true` 表示像素缓冲已被写入（至少有可见内容或执行了不透明清屏）；
/// 返回 `false` 表示所有笔画均在视口外且无需清屏（调用方可跳过贴图）。
#[allow(clippy::too_many_arguments)]
pub fn render_mesh(
    canvas: &mut RenderCanvas,
    mesh: &StrokeMesh,
    transform6: &[f64; 6],
    out_bgra: &mut [u8],
    width: usize,
    height: usize,
    stride_bytes: usize,
    stroke_width_px: f32,
    rgba: [u8; 4],
    clear_mode: u32,
    bg_rgb: [u8; 3],
    draw_single_points: bool,
) -> Result<bool, &'static str> {
    if width == 0 || height == 0 {
        return Ok(false);
    }
    let min_stride = width.checked_mul(4).ok_or("宽度溢出")?;
    if stride_bytes < min_stride {
        return Err("stride_bytes 小于 width * 4");
    }
    let required_bytes = (height - 1)
        .checked_mul(stride_bytes)
        .and_then(|v| v.checked_add(min_stride))
        .ok_or("输出缓冲尺寸溢出")?;
    if out_bgra.len() < required_bytes {
        return Err("out_bgra 缓冲长度不足");
    }

    let w_eff = (stroke_width_px as f64).max(0.05);
    let r = 0.5 * w_eff;
    let r_outer = r + 0.5;
    let r_inner = (r - 0.5).max(0.0);
    let peak = w_eff.min(1.0);
    let peak_u8 = (peak * 255.0).round().clamp(0.0, 255.0) as u8;

    let params = RasterParams {
        r_outer,
        r_outer2: r_outer * r_outer,
        r_inner2: r_inner * r_inner,
        peak,
        peak_u8,
        width,
        height,
        draw_single_points,
    };

    // 1) Chunk 级视口粗裁剪
    canvas.visible_chunks.clear();
    let margin = r_outer + 1.0;
    let vx0 = -margin;
    let vy0 = -margin;
    let vx1 = width as f64 + margin;
    let vy1 = height as f64 + margin;

    let mut visible_points = 0usize;
    for (ci, ch) in mesh.chunks.iter().enumerate() {
        if chunk_intersects_viewport(ch, transform6, vx0, vy0, vx1, vy1) {
            canvas.visible_chunks.push(ci);
            visible_points += ch.point_count;
        }
    }

    if canvas.visible_chunks.is_empty() {
        if clear_mode == 2 {
            fill_bg_opaque(out_bgra, width, height, stride_bytes, bg_rgb);
            return Ok(true);
        }
        if clear_mode == 1 {
            // 若全不可见，调用方通常直接跳过贴图；为安全起见返回 false（不写缓冲）
            return Ok(false);
        }
        return Ok(false);
    }

    // 2) 确保覆盖率缓冲容量足够并保持全 0
    let pixel_count = width.checked_mul(height).ok_or("像素数溢出")?;
    if canvas.cov.len() < pixel_count {
        canvas.cov.resize(pixel_count, 0);
    }

    let lut = build_lut(rgba, bg_rgb, clear_mode);
    let n_threads = choose_thread_count(visible_points, height);

    if n_threads <= 1 {
        let cov = &mut canvas.cov[..pixel_count];
        rasterize_band(
            mesh,
            &canvas.visible_chunks,
            transform6,
            &params,
            cov,
            0,
            height,
        );
        shade_band_and_clear(
            cov,
            out_bgra,
            width,
            height,
            stride_bytes,
            rgba,
            clear_mode,
            &lut,
        );
    } else {
        // 先在主线程完成可见笔画的坐标变换、亚像素抽稀与视口裁剪，收集为紧凑线段表，
        // 再按水平条带多线程并行光栅化+着色，避免每个线程重复遍历全部点并做矩阵乘法。
        let mut segs: Vec<ScreenSeg> = Vec::with_capacity(visible_points);
        collect_screen_segments(
            mesh,
            &canvas.visible_chunks,
            transform6,
            &params,
            &mut segs,
        );
        if segs.is_empty() {
            if clear_mode == 2 {
                fill_bg_opaque(out_bgra, width, height, stride_bytes, bg_rgb);
                return Ok(true);
            }
            return Ok(false);
        }

        let band_h = height.div_ceil(n_threads);
        let cov_slice = &mut canvas.cov[..pixel_count];
        let segs_ref = &segs;
        let lut_ref = &lut;

        std::thread::scope(|s| {
            let mut rem_cov = cov_slice;
            let mut rem_out = out_bgra;
            let mut y_start = 0usize;

            while y_start < height {
                let this_h = band_h.min(height - y_start);
                let y_end = y_start + this_h;
                let (cov_band, cov_rest) = rem_cov.split_at_mut(this_h * width);
                let split_out_bytes = if y_end < height {
                    this_h * stride_bytes
                } else {
                    rem_out.len()
                };
                let (out_band, out_rest) = rem_out.split_at_mut(split_out_bytes);
                rem_cov = cov_rest;
                rem_out = out_rest;

                let band_top_clip = y_start as f32 - (r_outer as f32 + 1.0);
                let band_bot_clip = y_end as f32 + (r_outer as f32 + 1.0);

                s.spawn(move || {
                    for seg in segs_ref {
                        if seg.y1 < band_top_clip || seg.y0 > band_bot_clip {
                            continue;
                        }
                        rasterize_segment_band(
                            seg.x0 as f64,
                            seg.y0 as f64,
                            seg.x1 as f64,
                            seg.y1 as f64,
                            &params,
                            cov_band,
                            y_start,
                            y_end,
                        );
                    }
                    shade_band_and_clear(
                        cov_band,
                        out_band,
                        width,
                        this_h,
                        stride_bytes,
                        rgba,
                        clear_mode,
                        lut_ref,
                    );
                });

                y_start = y_end;
            }
        });
    }

    Ok(true)
}

#[inline]
fn choose_thread_count(visible_points: usize, height: usize) -> usize {
    if visible_points < 8000 || height < 256 {
        return 1;
    }
    let avail = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(1);
    avail.clamp(1, 8).min(height / 64)
}

#[inline]
fn map_pt(transform6: &[f64; 6], x: f64, y: f64) -> (f64, f64) {
    (
        transform6[0] * x + transform6[1] * y + transform6[4],
        transform6[2] * x + transform6[3] * y + transform6[5],
    )
}

#[inline]
fn chunk_intersects_viewport(
    ch: &Chunk,
    t: &[f64; 6],
    vx0: f64,
    vy0: f64,
    vx1: f64,
    vy1: f64,
) -> bool {
    let corners = [
        (ch.min_x as f64, ch.min_y as f64),
        (ch.max_x as f64, ch.min_y as f64),
        (ch.max_x as f64, ch.max_y as f64),
        (ch.min_x as f64, ch.max_y as f64),
    ];
    let mut sx0 = f64::INFINITY;
    let mut sy0 = f64::INFINITY;
    let mut sx1 = f64::NEG_INFINITY;
    let mut sy1 = f64::NEG_INFINITY;
    for (cx, cy) in corners {
        let (px, py) = map_pt(t, cx, cy);
        if px < sx0 {
            sx0 = px;
        }
        if py < sy0 {
            sy0 = py;
        }
        if px > sx1 {
            sx1 = px;
        }
        if py > sy1 {
            sy1 = py;
        }
    }
    sx1 >= vx0 && sx0 <= vx1 && sy1 >= vy0 && sy0 <= vy1
}

/// Liang-Barsky 线段裁剪到扩展视口 `[-pad, width + pad] × [-pad, height + pad]`。
#[inline]
fn clip_segment(
    x0: f64,
    y0: f64,
    x1: f64,
    y1: f64,
    xmin: f64,
    ymin: f64,
    xmax: f64,
    ymax: f64,
) -> Option<(f64, f64, f64, f64)> {
    let dx = x1 - x0;
    let dy = y1 - y0;
    let mut t0 = 0.0f64;
    let mut t1 = 1.0f64;

    let checks = [
        (-dx, x0 - xmin),
        (dx, xmax - x0),
        (-dy, y0 - ymin),
        (dy, ymax - y0),
    ];
    for (p, q) in checks {
        if p.abs() <= 1e-18 {
            if q < 0.0 {
                return None;
            }
        } else {
            let r = q / p;
            if p < 0.0 {
                if r > t1 {
                    return None;
                }
                if r > t0 {
                    t0 = r;
                }
            } else {
                if r < t0 {
                    return None;
                }
                if r < t1 {
                    t1 = r;
                }
            }
        }
    }
    Some((x0 + t0 * dx, y0 + t0 * dy, x0 + t1 * dx, y0 + t1 * dy))
}

fn collect_screen_segments(
    mesh: &StrokeMesh,
    visible_chunks: &[usize],
    t: &[f64; 6],
    params: &RasterParams,
    out: &mut Vec<ScreenSeg>,
) {
    let pad = params.r_outer + 4.0;
    let xmin = -pad;
    let ymin = -pad;
    let xmax = params.width as f64 + pad;
    let ymax = params.height as f64 + pad;

    for &ci in visible_chunks {
        let ch = &mesh.chunks[ci];
        for span in &mesh.strokes[ch.stroke_start..ch.stroke_end] {
            let len = span.len as usize;
            if len == 0 {
                continue;
            }
            let pts = &mesh.points[span.start as usize..span.start as usize + len];
            let (fx, fy) = map_pt(t, pts[0][0] as f64, pts[0][1] as f64);
            if len == 1 {
                if params.draw_single_points {
                    if let Some((cx0, cy0, cx1, cy1)) =
                        clip_segment(fx, fy, fx, fy, xmin, ymin, xmax, ymax)
                    {
                        out.push(ScreenSeg {
                            x0: cx0 as f32,
                            y0: cy0 as f32,
                            x1: cx1 as f32,
                            y1: cy1 as f32,
                        });
                    }
                }
                continue;
            }

            let mut last = (fx, fy);
            let mut emitted_any = false;
            for (idx, p) in pts.iter().enumerate().skip(1) {
                let (px, py) = map_pt(t, p[0] as f64, p[1] as f64);
                let is_last = idx + 1 == len;
                let manhattan = (px - last.0).abs() + (py - last.1).abs();
                if !is_last && manhattan < 0.25 {
                    continue;
                }
                if manhattan > 0.0 || is_last {
                    if let Some((mut cx0, mut cy0, mut cx1, mut cy1)) =
                        clip_segment(last.0, last.1, px, py, xmin, ymin, xmax, ymax)
                    {
                        if cy0 > cy1 {
                            std::mem::swap(&mut cx0, &mut cx1);
                            std::mem::swap(&mut cy0, &mut cy1);
                        }
                        out.push(ScreenSeg {
                            x0: cx0 as f32,
                            y0: cy0 as f32,
                            x1: cx1 as f32,
                            y1: cy1 as f32,
                        });
                    }
                    emitted_any = true;
                    last = (px, py);
                }
            }
            if !emitted_any && params.draw_single_points {
                if let Some((cx0, cy0, cx1, cy1)) =
                    clip_segment(fx, fy, fx, fy, xmin, ymin, xmax, ymax)
                {
                    out.push(ScreenSeg {
                        x0: cx0 as f32,
                        y0: cy0 as f32,
                        x1: cx1 as f32,
                        y1: cy1 as f32,
                    });
                }
            }
            if span.closed && len >= 2 {
                let dx = fx - last.0;
                let dy = fy - last.1;
                if dx.abs() + dy.abs() > 1e-6 {
                    if let Some((mut cx0, mut cy0, mut cx1, mut cy1)) =
                        clip_segment(last.0, last.1, fx, fy, xmin, ymin, xmax, ymax)
                    {
                        if cy0 > cy1 {
                            std::mem::swap(&mut cx0, &mut cx1);
                            std::mem::swap(&mut cy0, &mut cy1);
                        }
                        out.push(ScreenSeg {
                            x0: cx0 as f32,
                            y0: cy0 as f32,
                            x1: cx1 as f32,
                            y1: cy1 as f32,
                        });
                    }
                }
            }
        }
    }
}

fn rasterize_band(
    mesh: &StrokeMesh,
    visible_chunks: &[usize],
    t: &[f64; 6],
    params: &RasterParams,
    cov_band: &mut [u8],
    band_y0: usize,
    band_y1: usize,
) {
    let pad = params.r_outer + 4.0;
    let xmin = -pad;
    let ymin = band_y0 as f64 - pad;
    let xmax = params.width as f64 + pad;
    let ymax = band_y1 as f64 + pad;

    for &ci in visible_chunks {
        let ch = &mesh.chunks[ci];
        for span in &mesh.strokes[ch.stroke_start..ch.stroke_end] {
            let len = span.len as usize;
            if len == 0 {
                continue;
            }
            let pts = &mesh.points[span.start as usize..span.start as usize + len];
            let (fx, fy) = map_pt(t, pts[0][0] as f64, pts[0][1] as f64);
            if len == 1 {
                if params.draw_single_points {
                    if let Some((cx0, cy0, cx1, cy1)) =
                        clip_segment(fx, fy, fx, fy, xmin, ymin, xmax, ymax)
                    {
                        rasterize_segment_band(
                            cx0, cy0, cx1, cy1, params, cov_band, band_y0, band_y1,
                        );
                    }
                }
                continue;
            }

            let mut last = (fx, fy);
            let mut emitted_any = false;
            for (idx, p) in pts.iter().enumerate().skip(1) {
                let (px, py) = map_pt(t, p[0] as f64, p[1] as f64);
                let is_last = idx + 1 == len;
                let manhattan = (px - last.0).abs() + (py - last.1).abs();
                if !is_last && manhattan < 0.25 {
                    continue;
                }
                if manhattan > 0.0 || is_last {
                    if let Some((cx0, cy0, cx1, cy1)) =
                        clip_segment(last.0, last.1, px, py, xmin, ymin, xmax, ymax)
                    {
                        rasterize_segment_band(
                            cx0, cy0, cx1, cy1, params, cov_band, band_y0, band_y1,
                        );
                    }
                    emitted_any = true;
                    last = (px, py);
                }
            }
            if !emitted_any && params.draw_single_points {
                if let Some((cx0, cy0, cx1, cy1)) =
                    clip_segment(fx, fy, fx, fy, xmin, ymin, xmax, ymax)
                {
                    rasterize_segment_band(
                        cx0, cy0, cx1, cy1, params, cov_band, band_y0, band_y1,
                    );
                }
            }
            if span.closed && len >= 2 {
                let dx = fx - last.0;
                let dy = fy - last.1;
                if dx.abs() + dy.abs() > 1e-6 {
                    if let Some((cx0, cy0, cx1, cy1)) =
                        clip_segment(last.0, last.1, fx, fy, xmin, ymin, xmax, ymax)
                    {
                        rasterize_segment_band(
                            cx0, cy0, cx1, cy1, params, cov_band, band_y0, band_y1,
                        );
                    }
                }
            }
        }
    }
}

/// 将单条线段作为带圆形端点的 SDF 胶囊光栅化到 `cov_band`（行范围 `[band_y0, band_y1)`）。
#[inline]
#[allow(clippy::too_many_arguments)]
fn rasterize_segment_band(
    mut x0: f64,
    mut y0: f64,
    mut x1: f64,
    mut y1: f64,
    p: &RasterParams,
    cov_band: &mut [u8],
    band_y0: usize,
    band_y1: usize,
) {
    if y0 > y1 {
        std::mem::swap(&mut x0, &mut x1);
        std::mem::swap(&mut y0, &mut y1);
    }

    let r_outer = p.r_outer;
    let py_start = ((y0 - r_outer - 0.5).floor() as isize).max(band_y0 as isize);
    let py_end = ((y1 + r_outer - 0.5).ceil() as isize).min(band_y1 as isize - 1);
    if py_start > py_end {
        return;
    }

    let dx = x1 - x0;
    let dy = y1 - y0;
    let len2 = dx * dx + dy * dy;
    let inv_len2 = if len2 > 1e-18 { 1.0 / len2 } else { 0.0 };
    let near_horiz = dy < 1e-3;
    let inv_dy = if near_horiz { 0.0 } else { 1.0 / dy };
    let seg_xmin = x0.min(x1) - r_outer;
    let seg_xmax = x0.max(x1) + r_outer;
    let w = p.width;

    // 退化为圆点（长度极短）
    if len2 <= 1e-18 {
        for py in py_start..=py_end {
            let cy = py as f64 + 0.5;
            let dy0 = cy - y0;
            let rem2 = p.r_outer2 - dy0 * dy0;
            if rem2 <= 0.0 {
                continue;
            }
            let rx = rem2.sqrt();
            let px0 = ((x0 - rx - 0.5).floor() as isize).max(0);
            let px1 = ((x0 + rx - 0.5).ceil() as isize).min(w as isize - 1);
            if px0 > px1 {
                continue;
            }
            let row_off = (py as usize - band_y0) * w;
            let row = &mut cov_band[row_off..row_off + w];
            for px in px0..=px1 {
                let cx = px as f64 + 0.5;
                let ex = cx - x0;
                let d2 = ex * ex + dy0 * dy0;
                if d2 < p.r_outer2 {
                    let c = if d2 <= p.r_inner2 {
                        p.peak_u8
                    } else {
                        ((r_outer - d2.sqrt()).clamp(0.0, p.peak) * 255.0).round() as u8
                    };
                    let slot = &mut row[px as usize];
                    if c > *slot {
                        *slot = c;
                    }
                }
            }
        }
        return;
    }

    for py in py_start..=py_end {
        let cy = py as f64 + 0.5;
        let (x_lo_f, x_hi_f) = if near_horiz {
            (seg_xmin, seg_xmax)
        } else {
            let t_min = ((cy - r_outer - y0) * inv_dy).clamp(0.0, 1.0);
            let t_max = ((cy + r_outer - y0) * inv_dy).clamp(0.0, 1.0);
            let xa = x0 + t_min * dx;
            let xb = x0 + t_max * dx;
            (xa.min(xb) - r_outer, xa.max(xb) + r_outer)
        };
        let px0 = ((x_lo_f - 0.5).floor() as isize).max(0);
        let px1 = ((x_hi_f - 0.5).ceil() as isize).min(w as isize - 1);
        if px0 > px1 {
            continue;
        }

        let row_off = (py as usize - band_y0) * w;
        let row = &mut cov_band[row_off..row_off + w];
        let cy_y0 = cy - y0;
        let base_proj = cy_y0 * dy;

        for px in px0..=px1 {
            let cx = px as f64 + 0.5;
            let cx_x0 = cx - x0;
            let t = ((cx_x0 * dx + base_proj) * inv_len2).clamp(0.0, 1.0);
            let ex = cx_x0 - t * dx;
            let ey = cy_y0 - t * dy;
            let d2 = ex * ex + ey * ey;
            if d2 >= p.r_outer2 {
                continue;
            }
            let c = if d2 <= p.r_inner2 {
                p.peak_u8
            } else {
                ((r_outer - d2.sqrt()).clamp(0.0, p.peak) * 255.0).round() as u8
            };
            let slot = &mut row[px as usize];
            if c > *slot {
                *slot = c;
            }
        }
    }
}

#[inline]
fn pack_argb(a: u8, r: u8, g: u8, b: u8) -> [u8; 4] {
    let val: u32 = ((a as u32) << 24) | ((r as u32) << 16) | ((g as u32) << 8) | (b as u32);
    val.to_ne_bytes()
}

fn build_lut(rgba: [u8; 4], bg_rgb: [u8; 3], clear_mode: u32) -> [[u8; 4]; 256] {
    let mut lut = [[0u8; 4]; 256];
    let [sr, sg, sb, sa] = rgba;
    let [br, bg, bb] = bg_rgb;

    if clear_mode == 2 {
        for (c, entry) in lut.iter_mut().enumerate() {
            let eff_a = (c * sa as usize + 127) / 255;
            let inv = 255 - eff_a;
            let r = ((sr as usize * eff_a + br as usize * inv + 127) / 255) as u8;
            let g = ((sg as usize * eff_a + bg as usize * inv + 127) / 255) as u8;
            let b = ((sb as usize * eff_a + bb as usize * inv + 127) / 255) as u8;
            *entry = pack_argb(255, r, g, b);
        }
    } else {
        // Premultiplied ARGB32
        for (c, entry) in lut.iter_mut().enumerate() {
            if c == 0 || sa == 0 {
                *entry = [0, 0, 0, 0];
            } else {
                let pa = (c * sa as usize + 127) / 255;
                let pr = (sr as usize * pa + 127) / 255;
                let pg = (sg as usize * pa + 127) / 255;
                let pb = (sb as usize * pa + 127) / 255;
                *entry = pack_argb(pa as u8, pr as u8, pg as u8, pb as u8);
            }
        }
    }
    lut
}

fn fill_bg_opaque(
    out_bgra: &mut [u8],
    width: usize,
    height: usize,
    stride_bytes: usize,
    bg_rgb: [u8; 3],
) {
    let px = pack_argb(255, bg_rgb[0], bg_rgb[1], bg_rgb[2]);
    for y in 0..height {
        let row = &mut out_bgra[y * stride_bytes..y * stride_bytes + width * 4];
        for dst in row.chunks_exact_mut(4) {
            dst.copy_from_slice(&px);
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn shade_band_and_clear(
    cov_band: &mut [u8],
    out_band: &mut [u8],
    width: usize,
    height: usize,
    stride_bytes: usize,
    rgba: [u8; 4],
    clear_mode: u32,
    lut: &[[u8; 4]; 256],
) {
    if clear_mode == 1 || clear_mode == 2 {
        for y in 0..height {
            let cov_row = &mut cov_band[y * width..(y + 1) * width];
            let out_row = &mut out_band[y * stride_bytes..y * stride_bytes + width * 4];
            for (c_slot, dst) in cov_row.iter_mut().zip(out_row.chunks_exact_mut(4)) {
                let c = *c_slot as usize;
                *c_slot = 0;
                dst.copy_from_slice(&lut[c]);
            }
        }
    } else {
        // clear_mode == 0: 在现有 Premultiplied ARGB32 上做 src-over 混合
        let [sr, sg, sb, sa] = rgba;
        for y in 0..height {
            let cov_row = &mut cov_band[y * width..(y + 1) * width];
            let out_row = &mut out_band[y * stride_bytes..y * stride_bytes + width * 4];
            for (c_slot, dst) in cov_row.iter_mut().zip(out_row.chunks_exact_mut(4)) {
                let c = *c_slot as usize;
                if c == 0 {
                    continue;
                }
                *c_slot = 0;
                let pa = (c * sa as usize + 127) / 255;
                if pa == 0 {
                    continue;
                }
                let pr = (sr as usize * pa + 127) / 255;
                let pg = (sg as usize * pa + 127) / 255;
                let pb = (sb as usize * pa + 127) / 255;
                let inv = 255 - pa;

                let d_val = u32::from_ne_bytes([dst[0], dst[1], dst[2], dst[3]]);
                let da = ((d_val >> 24) & 0xFF) as usize;
                let dr = ((d_val >> 16) & 0xFF) as usize;
                let dg = ((d_val >> 8) & 0xFF) as usize;
                let db = (d_val & 0xFF) as usize;

                let oa = (pa + (da * inv + 127) / 255).min(255) as u8;
                let or = (pr + (dr * inv + 127) / 255).min(255) as u8;
                let og = (pg + (dg * inv + 127) / 255).min(255) as u8;
                let ob = (pb + (db * inv + 127) / 255).min(255) as u8;
                dst.copy_from_slice(&pack_argb(oa, or, og, ob));
            }
        }
    }
}
