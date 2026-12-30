//! G-code 主体生成引擎（与 `gcode_gen.py` 语义逐行一致）。

use std::fmt::Write;

/// G-code 主体输出缓冲与统计指标。
pub struct GCodeBodyOut {
    pub text: Vec<u8>,
    pub draw_len: f64,
    pub travel_len: f64,
    pub start_x: f64,
    pub start_y: f64,
    pub point_count: usize,
    pub stroke_lens: Vec<f64>,
    pub travel_lens: Vec<f64>,
}

#[derive(Clone, Copy)]
pub struct GCodeParams {
    pub page_h: f64,
    pub swap_xy: bool,
    pub invert_x: bool,
    pub invert_y: bool,
    pub offset_x: f64,
    pub offset_y: f64,
    pub has_start_pt: bool,
    pub start_pt_x: f64,
    pub start_pt_y: f64,
    pub decimals: u32,
    pub do_taper: bool,
    pub entry_taper_mm: f64,
    pub stroke_taper_mm: f64,
    pub pen_down_z: f64,
    pub pen_up_z: f64,
    pub slope_cap: f64,
}

#[inline]
fn map_pt(px: f64, py: f64, p: &GCodeParams) -> (f64, f64) {
    let mut x = px;
    let mut y = p.page_h - py;
    if p.swap_xy {
        std::mem::swap(&mut x, &mut y);
    }
    if p.invert_x && x != 0.0 {
        x = -x;
    }
    if p.invert_y && y != 0.0 {
        y = -y;
    }
    (x + p.offset_x, y + p.offset_y)
}

#[inline]
fn fmt_f(v: f64, decimals: u32, out: &mut String) {
    let start = out.len();
    let _ = write!(out, "{:.*}", decimals as usize, v);
    let slice = &out[start..];
    if slice.contains('.') {
        let trimmed = slice.trim_end_matches('0').trim_end_matches('.');
        let keep = start + trimmed.len();
        out.truncate(keep);
    }
    // 消除极其罕见的负零残留
    let cur = &out[start..];
    if cur == "-0" || cur == "-" {
        out.truncate(start);
        out.push('0');
    }
}

#[inline]
fn dist(a: [f64; 2], b: [f64; 2]) -> f64 {
    (b[0] - a[0]).hypot(b[1] - a[1])
}

fn split_taper_boundaries(pts: &[[f64; 2]], e_len: f64, x_len: f64, total: f64) -> Vec<[f64; 2]> {
    let mut bounds = [0.0f64; 2];
    let mut b_cnt = 0usize;
    if e_len > 1e-9 && e_len < total - 1e-9 {
        bounds[b_cnt] = e_len;
        b_cnt += 1;
    }
    if x_len > 0.0 {
        let b = total - x_len;
        if b > 1e-9 && b < total - 1e-9 {
            bounds[b_cnt] = b;
            b_cnt += 1;
        }
    }
    if b_cnt == 0 {
        return pts.to_vec();
    }
    if b_cnt == 2 && bounds[0] > bounds[1] {
        bounds.swap(0, 1);
    }

    let mut out = Vec::with_capacity(pts.len() + b_cnt);
    out.push(pts[0]);
    let mut cum = 0.0f64;
    let mut bi = 0usize;
    for w in pts.windows(2) {
        let a = w[0];
        let b = w[1];
        let seg = dist(a, b);
        let seg_end = cum + seg;
        while bi < b_cnt && bounds[bi] > cum + 1e-9 && bounds[bi] < seg_end - 1e-9 {
            let t = (bounds[bi] - cum) / seg;
            out.push([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]);
            bi += 1;
        }
        out.push(b);
        cum = seg_end;
    }
    out
}

#[allow(clippy::too_many_arguments)]
pub fn generate_gcode_body(
    pts_xy: &[f64],
    stroke_lens_in: &[u32],
    params: &GCodeParams,
    pen_up_block: &str,
    pen_down_block: &str,
    pen_z_feed_str: &str,
    draw_feed_str: &str,
    pen_on_delay_line: &str,
) -> Result<GCodeBodyOut, &'static str> {
    if pts_xy.len() % 2 != 0 {
        return Err("pts_xy 长度必须为偶数");
    }
    let total_pts: usize = stroke_lens_in.iter().map(|&n| n as usize).sum();
    if total_pts * 2 != pts_xy.len() {
        return Err("stroke_lens 与 pts_xy 点数不匹配");
    }
    if stroke_lens_in.is_empty() {
        return Err("笔画为空");
    }

    // 1) 先全部映射到机器坐标（拒绝空笔画与非有限坐标）
    let mut mapped: Vec<Vec<[f64; 2]>> = Vec::with_capacity(stroke_lens_in.len());
    let mut cursor = 0usize;
    for &len_u32 in stroke_lens_in {
        let len = len_u32 as usize;
        if len == 0 {
            return Err("包含空笔画");
        }
        let mut s = Vec::with_capacity(len);
        for k in 0..len {
            let base = (cursor + k) * 2;
            let px = pts_xy[base];
            let py = pts_xy[base + 1];
            if !px.is_finite() || !py.is_finite() {
                return Err("笔画包含非有限坐标");
            }
            let (mx, my) = map_pt(px, py, params);
            if !mx.is_finite() || !my.is_finite() {
                return Err("坐标映射结果非有限");
            }
            s.push([mx, my]);
        }
        mapped.push(s);
        cursor += len;
    }

    let (sx, sy) = if params.has_start_pt {
        map_pt(params.start_pt_x, params.start_pt_y, params)
    } else {
        (mapped[0][0][0], mapped[0][0][1])
    };

    let mut out = String::with_capacity(total_pts * 26);

    let push_block = |out: &mut String, block: &str| {
        if !block.is_empty() {
            out.push_str(block);
            if !block.ends_with('\n') {
                out.push('\n');
            }
        }
    };

    // 初始抬笔 + 移动到起始点
    push_block(&mut out, pen_up_block);
    out.push_str("G0 X");
    fmt_f(sx, params.decimals, &mut out);
    out.push_str(" Y");
    fmt_f(sy, params.decimals, &mut out);
    out.push('\n');

    let mut draw_len = 0.0f64;
    let mut travel_len = 0.0f64;
    let mut point_count = 0usize;
    let mut stroke_lens = Vec::with_capacity(mapped.len());
    let mut travel_lens = Vec::with_capacity(mapped.len());
    let mut cur = [sx, sy];
    let mut pen_down = false;
    let full_z = params.pen_down_z - params.pen_up_z;

    for pts_ref in &mapped {
        if pts_ref.is_empty() {
            continue;
        }
        if pen_down {
            push_block(&mut out, pen_up_block);
        }
        let s0 = pts_ref[0];
        if s0 != cur {
            let d = dist(cur, s0);
            out.push_str("G0 X");
            fmt_f(s0[0], params.decimals, &mut out);
            out.push_str(" Y");
            fmt_f(s0[1], params.decimals, &mut out);
            out.push('\n');
            travel_len += d;
            travel_lens.push(d);
            cur = s0;
        }

        // 斜坡计划
        let mut e_len = 0.0f64;
        let mut dz_e = 0.0f64;
        let mut x_len = 0.0f64;
        let mut dz_x = 0.0f64;
        let mut total = 0.0f64;
        let mut has_plan = false;

        if params.do_taper {
            total = pts_ref.windows(2).map(|w| dist(w[0], w[1])).sum();
            if total > 1e-9 {
                e_len = if params.entry_taper_mm > 0.0 {
                    params.entry_taper_mm.min(total * 0.5)
                } else {
                    0.0
                };
                x_len = if params.stroke_taper_mm > 0.0 {
                    params.stroke_taper_mm.min(total * 0.5)
                } else {
                    0.0
                };
                dz_e = if e_len > 0.0 {
                    full_z.min(params.slope_cap * e_len)
                } else {
                    0.0
                };
                dz_x = if x_len > 0.0 {
                    full_z.min(params.slope_cap * x_len)
                } else {
                    0.0
                };
                if dz_e > 1e-9 || dz_x > 1e-9 {
                    has_plan = true;
                } else {
                    e_len = 0.0;
                    dz_e = 0.0;
                    x_len = 0.0;
                    dz_x = 0.0;
                }
            }
        }

        let split_buf;
        let pts: &[[f64; 2]] = if has_plan {
            split_buf = split_taper_boundaries(pts_ref, e_len, x_len, total);
            &split_buf
        } else {
            pts_ref.as_slice()
        };

        if dz_e > 0.0 {
            out.push_str("G1 Z");
            fmt_f(params.pen_down_z - dz_e, params.decimals, &mut out);
            out.push_str(" F");
            out.push_str(pen_z_feed_str);
            out.push('\n');
            if !pen_on_delay_line.is_empty() {
                out.push_str(pen_on_delay_line);
                if !pen_on_delay_line.ends_with('\n') {
                    out.push('\n');
                }
            }
        } else {
            push_block(&mut out, pen_down_block);
        }
        pen_down = true;

        let mut cum = 0.0f64;
        for &p in &pts[1..] {
            if p == cur {
                continue;
            }
            let seg = dist(cur, p);
            cum += seg;
            let mut z_word: Option<f64> = None;
            if dz_e > 0.0 && cum <= e_len {
                z_word = Some(params.pen_down_z - dz_e + dz_e * (cum / e_len));
            } else if dz_x > 0.0 && (total - cum) < x_len {
                let frac = (x_len - (total - cum)) / x_len;
                z_word = Some(params.pen_down_z - dz_x * frac);
            }

            out.push_str("G1 X");
            fmt_f(p[0], params.decimals, &mut out);
            out.push_str(" Y");
            fmt_f(p[1], params.decimals, &mut out);
            if let Some(zw) = z_word {
                out.push_str(" Z");
                fmt_f(zw, params.decimals, &mut out);
            }
            out.push_str(" F");
            out.push_str(draw_feed_str);
            out.push('\n');

            draw_len += seg;
            cur = p;
            point_count += 1;
        }
        stroke_lens.push(cum);
        point_count += 1;
    }

    if pen_down {
        push_block(&mut out, pen_up_block);
    }

    Ok(GCodeBodyOut {
        text: out.into_bytes(),
        draw_len,
        travel_len,
        start_x: sx,
        start_y: sy,
        point_count,
        stroke_lens,
        travel_lens,
    })
}
