//! 批量手写几何扰动引擎（与 `perturb/engine.py` 数值步骤严格一致）。

/// 批量扰动结果缓冲（一次性由 Rust 分配并返回给 Python 拷贝）。
pub struct PerturbBatchOut {
    pub pts: Vec<f64>,
    pub lens: Vec<u32>,
}

#[derive(Clone, Copy)]
struct Mat2D {
    a: f64,
    b: f64,
    c: f64,
    d: f64,
    e: f64,
    f: f64,
}

impl Mat2D {
    #[inline]
    fn scale_about(s: f64, ox: f64, oy: f64) -> Self {
        Self {
            a: s,
            b: 0.0,
            c: 0.0,
            d: s,
            e: ox * (1.0 - s),
            f: oy * (1.0 - s),
        }
    }

    #[inline]
    fn rotate_about(deg: f64, cx: f64, cy: f64) -> Self {
        let r = deg.to_radians();
        let cs = r.cos();
        let sn = r.sin();
        Self {
            a: cs,
            b: -sn,
            c: sn,
            d: cs,
            e: cx - cs * cx + sn * cy,
            f: cy - sn * cx - cs * cy,
        }
    }

    #[inline]
    fn shear_x_about(k: f64, cy: f64) -> Self {
        Self {
            a: 1.0,
            b: k,
            c: 0.0,
            d: 1.0,
            e: -k * cy,
            f: 0.0,
        }
    }

    #[inline]
    fn apply(&self, p: [f64; 2]) -> [f64; 2] {
        [
            self.a * p[0] + self.b * p[1] + self.e,
            self.c * p[0] + self.d * p[1] + self.f,
        ]
    }
}

#[inline]
fn bbox_of(pts: &[[f64; 2]]) -> Option<[f64; 4]> {
    if pts.is_empty() {
        return None;
    }
    let mut x0 = f64::INFINITY;
    let mut y0 = f64::INFINITY;
    let mut x1 = f64::NEG_INFINITY;
    let mut y1 = f64::NEG_INFINITY;
    for &[x, y] in pts {
        x0 = x0.min(x);
        y0 = y0.min(y);
        x1 = x1.max(x);
        y1 = y1.max(y);
    }
    Some([x0, y0, x1, y1])
}

fn rdp_simplify(pts: &[[f64; 2]], tol: f64) -> Vec<[f64; 2]> {
    if tol <= 0.0 || pts.len() <= 2 {
        return pts.to_vec();
    }
    let n = pts.len();
    let mut keep = vec![false; n];
    keep[0] = true;
    keep[n - 1] = true;
    let mut stack = vec![(0usize, n - 1)];

    while let Some((i0, i1)) = stack.pop() {
        if i1 <= i0 + 1 {
            continue;
        }
        let ax = pts[i0][0];
        let ay = pts[i0][1];
        let bx = pts[i1][0];
        let by = pts[i1][1];
        let dx = bx - ax;
        let dy = by - ay;
        let seg2 = dx * dx + dy * dy;
        let mut best_i = 0usize;
        let mut best_d = -1.0f64;
        for (idx, p) in pts.iter().enumerate().take(i1).skip(i0 + 1) {
            let d = if seg2 <= 1e-18 {
                (p[0] - ax).hypot(p[1] - ay)
            } else {
                let t = (((p[0] - ax) * dx + (p[1] - ay) * dy) / seg2).clamp(0.0, 1.0);
                (p[0] - (ax + t * dx)).hypot(p[1] - (ay + t * dy))
            };
            if d > best_d {
                best_d = d;
                best_i = idx;
            }
        }
        if best_d > tol {
            keep[best_i] = true;
            stack.push((i0, best_i));
            stack.push((best_i, i1));
        }
    }

    let mut out = Vec::with_capacity(n);
    for (idx, &k) in keep.iter().enumerate() {
        if k {
            out.push(pts[idx]);
        }
    }
    out
}

/// 批量执行手写几何扰动管线。
///
/// - `char_params`: 每字符 7 个 `f64`：`[ox, oy, size_factor, rot_deg, shear_deg, dx, dy]`
/// - `stroke_params`: 每笔 6 个 `f64`：`[theta_deg, sdx, sdy, stretch_factor, trim_u1_raw, trim_u2_raw]`
///   其中 `trim_u1_raw / trim_u2_raw` 为未按线长封顶的原始随机修剪长度；在刚性旋转与伸缩之后由 Rust 按当前弧长 * `0.05` 封顶！
#[allow(clippy::too_many_arguments)]
pub fn perturb_batch(
    in_pts: &[f64],
    in_lens: &[u32],
    in_flags: &[u8],
    stroke_char_idx: &[i32],
    char_params: &[f64],
    stroke_params: &[f64],
    smoothing: f64,
    flare_mm: f64,
    simplify_mm: f64,
) -> Result<PerturbBatchOut, &'static str> {
    if in_pts.len() % 2 != 0 {
        return Err("in_pts 长度必须为偶数");
    }
    let n_strokes = in_lens.len();
    if in_flags.len() != n_strokes || stroke_char_idx.len() != n_strokes {
        return Err("输入数组长度不一致");
    }
    if stroke_params.len() != n_strokes * 6 {
        return Err("stroke_params 长度不匹配");
    }
    let n_chars = char_params.len() / 7;
    if char_params.len() != n_chars * 7 {
        return Err("char_params 长度必须为 7 的倍数");
    }
    let total_pts: usize = in_lens.iter().map(|&n| n as usize).sum();
    if total_pts * 2 != in_pts.len() {
        return Err("in_lens 与 in_pts 点数不匹配");
    }

    // 1) 解包所有笔画到工作缓冲
    let mut strokes: Vec<Vec<[f64; 2]>> = Vec::with_capacity(n_strokes);
    let mut cur = 0usize;
    for &len_u32 in in_lens {
        let len = len_u32 as usize;
        let mut s = Vec::with_capacity(len);
        for k in 0..len {
            let base = (cur + k) * 2;
            s.push([in_pts[base], in_pts[base + 1]]);
        }
        strokes.push(s);
        cur += len;
    }

    // 2) 按字符索引分桶施加字符级变换（与 _transform_points 一致）
    if n_chars > 0 {
        let mut char_strokes: Vec<Vec<usize>> = vec![Vec::new(); n_chars];
        for (si, &ci) in stroke_char_idx.iter().enumerate() {
            if ci >= 0 && (ci as usize) < n_chars {
                char_strokes[ci as usize].push(si);
            }
        }
        for (ci, idxs) in char_strokes.iter().enumerate() {
            if idxs.is_empty() {
                continue;
            }
            let cp = &char_params[ci * 7..ci * 7 + 7];
            let ox = cp[0];
            let oy = cp[1];
            let size_factor = cp[2];
            let rot_deg = cp[3];
            let shear_deg = cp[4];
            let dx = cp[5];
            let dy = cp[6];

            if size_factor != 1.0 {
                let m = Mat2D::scale_about(size_factor, ox, oy);
                for &si in idxs {
                    for p in &mut strokes[si] {
                        *p = m.apply(*p);
                    }
                }
            }
            if rot_deg != 0.0 {
                let mut x0 = f64::INFINITY;
                let mut y0 = f64::INFINITY;
                let mut x1 = f64::NEG_INFINITY;
                let mut y1 = f64::NEG_INFINITY;
                let mut any = false;
                for &si in idxs {
                    for &[x, y] in &strokes[si] {
                        x0 = x0.min(x);
                        y0 = y0.min(y);
                        x1 = x1.max(x);
                        y1 = y1.max(y);
                        any = true;
                    }
                }
                if any {
                    let m = Mat2D::rotate_about(rot_deg, 0.5 * (x0 + x1), 0.5 * (y0 + y1));
                    for &si in idxs {
                        for p in &mut strokes[si] {
                            *p = m.apply(*p);
                        }
                    }
                }
            }
            if shear_deg != 0.0 {
                let mut y0 = f64::INFINITY;
                let mut y1 = f64::NEG_INFINITY;
                let mut any = false;
                for &si in idxs {
                    for &[_, y] in &strokes[si] {
                        y0 = y0.min(y);
                        y1 = y1.max(y);
                        any = true;
                    }
                }
                if any {
                    let k = shear_deg.clamp(-60.0, 60.0).to_radians().tan();
                    let m = Mat2D::shear_x_about(k, 0.5 * (y0 + y1));
                    for &si in idxs {
                        for p in &mut strokes[si] {
                            *p = m.apply(*p);
                        }
                    }
                }
            }
            if dx != 0.0 || dy != 0.0 {
                for &si in idxs {
                    for p in &mut strokes[si] {
                        p[0] += dx;
                        p[1] += dy;
                    }
                }
            }
        }
    }

    // 3) 逐笔执行笔画级变换与后处理
    let mut out_pts: Vec<f64> = Vec::with_capacity(in_pts.len());
    let mut out_lens: Vec<u32> = Vec::with_capacity(n_strokes);

    for si in 0..n_strokes {
        let closed = (in_flags[si] & 1) != 0;
        let structural = (in_flags[si] & 2) != 0;
        let sp = &stroke_params[si * 6..si * 6 + 6];
        let theta = sp[0];
        let sdx = sp[1];
        let sdy = sp[2];
        let stretch = sp[3];
        let trim_start = sp[4];
        let trim_end = sp[5];

        let mut pts = std::mem::take(&mut strokes[si]);

        if !structural {
            // 3a) _perturb_stroke_once
            if theta != 0.0 || sdx != 0.0 || sdy != 0.0 {
                if let Some([x0, y0, x1, y1]) = bbox_of(&pts) {
                    if theta != 0.0 {
                        let m = Mat2D::rotate_about(theta, 0.5 * (x0 + x1), 0.5 * (y0 + y1));
                        for p in &mut pts {
                            *p = m.apply(*p);
                        }
                    }
                }
                if sdx != 0.0 || sdy != 0.0 {
                    for p in &mut pts {
                        p[0] += sdx;
                        p[1] += sdy;
                    }
                }
            }

            // 3b) _stretch_stroke（先记录伸缩前长度，用于 _trim_stroke 封顶！）
            let len_before_stretch = if !closed && pts.len() >= 2 && (trim_start > 0.0 || trim_end > 0.0) {
                pts.windows(2).map(|w| (w[1][0] - w[0][0]).hypot(w[1][1] - w[0][1])).sum()
            } else {
                0.0
            };
            if (stretch - 1.0).abs() >= 1e-9 && pts.len() >= 2 {
                let dx = pts[pts.len() - 1][0] - pts[0][0];
                let dy = pts[pts.len() - 1][1] - pts[0][1];
                let dl = dx.hypot(dy);
                if dl >= 1e-9 {
                    if let Some([x0, y0, x1, y1]) = bbox_of(&pts) {
                        let ux = dx / dl;
                        let uy = dy / dl;
                        let q = stretch - 1.0;
                        let m11 = 1.0 + q * ux * ux;
                        let m12 = q * ux * uy;
                        let m22 = 1.0 + q * uy * uy;
                        let cx = 0.5 * (x0 + x1);
                        let cy = 0.5 * (y0 + y1);
                        for p in &mut pts {
                            let rx = p[0] - cx;
                            let ry = p[1] - cy;
                            p[0] = cx + m11 * rx + m12 * ry;
                            p[1] = cy + m12 * rx + m22 * ry;
                        }
                    }
                }
            }

            // 3c) _trim_stroke（封顶按 _finish_stroke 入口即 stretch 前线长计算，与 Python 一致）
            if !closed && pts.len() >= 2 && (trim_start > 0.0 || trim_end > 0.0) {
                let mut arc = Vec::with_capacity(pts.len());
                arc.push(0.0);
                for w in pts.windows(2) {
                    let prev = *arc.last().unwrap();
                    arc.push(prev + (w[1][0] - w[0][0]).hypot(w[1][1] - w[0][1]));
                }
                let total = *arc.last().unwrap();
                let cap = len_before_stretch * 0.05;
                let t_lo = trim_start.min(cap);
                let t_hi = trim_end.min(cap);
                if total > t_lo + t_hi + 1e-9 {
                    let lo = t_lo;
                    let hi = total - t_hi;
                    let point_at = |t: f64| -> [f64; 2] {
                        for i in 1..arc.len() {
                            if arc[i] >= t {
                                let seg = arc[i] - arc[i - 1];
                                let u = if seg < 1e-12 {
                                    0.0
                                } else {
                                    (t - arc[i - 1]) / seg
                                };
                                let a = pts[i - 1];
                                let b = pts[i];
                                return [a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u];
                            }
                        }
                        pts[pts.len() - 1]
                    };
                    let mut trimmed = Vec::with_capacity(pts.len());
                    trimmed.push(point_at(lo));
                    for (&p, &a) in pts.iter().zip(arc.iter()) {
                        if a >= lo + 1e-9 && a <= hi - 1e-9 {
                            trimmed.push(p);
                        }
                    }
                    trimmed.push(point_at(hi));
                    pts = trimmed;
                }
            }
        }

        // 3d) smooth_stroke
        if smoothing > 0.0 && pts.len() >= 3 {
            let a = smoothing.clamp(0.0, 1.0);
            let mut sm = Vec::with_capacity(pts.len());
            sm.push(pts[0]);
            for i in 1..(pts.len() - 1) {
                let nx = 0.5 * (pts[i - 1][0] + pts[i + 1][0]);
                let ny = 0.5 * (pts[i - 1][1] + pts[i + 1][1]);
                sm.push([pts[i][0] + (nx - pts[i][0]) * a, pts[i][1] + (ny - pts[i][1]) * a]);
            }
            sm.push(pts[pts.len() - 1]);
            pts = sm;
        }

        // 3e) _add_flare
        if !structural && !closed && flare_mm > 0.0 && pts.len() >= 2 {
            let total: f64 = pts
                .windows(2)
                .map(|w| (w[1][0] - w[0][0]).hypot(w[1][1] - w[0][1]))
                .sum();
            if total >= flare_mm * 3.0 {
                let unit_dir = |a: [f64; 2], b: [f64; 2]| -> [f64; 2] {
                    let dx = b[0] - a[0];
                    let dy = b[1] - a[1];
                    let dl = dx.hypot(dy);
                    if dl > 1e-9 {
                        [dx / dl, dy / dl]
                    } else {
                        [1.0, 0.0]
                    }
                };
                let d_in = unit_dir(pts[0], pts[1]);
                let nx = -d_in[1];
                let ny = d_in[0];
                let entry = [
                    pts[0][0] - d_in[0] * flare_mm + nx * flare_mm * 0.25,
                    pts[0][1] - d_in[1] * flare_mm + ny * flare_mm * 0.25,
                ];
                let last = pts[pts.len() - 1];
                let prev = pts[pts.len() - 2];
                let d_out = unit_dir(prev, last);
                let tx = -d_out[1];
                let ty = d_out[0];
                let mid = [
                    last[0] + d_out[0] * flare_mm * 0.55 + tx * flare_mm * 0.12,
                    last[1] + d_out[1] * flare_mm * 0.55 + ty * flare_mm * 0.12,
                ];
                let tip = [
                    last[0] + d_out[0] * flare_mm + tx * flare_mm * 0.30,
                    last[1] + d_out[1] * flare_mm + ty * flare_mm * 0.30,
                ];
                let mut flared = Vec::with_capacity(pts.len() + 3);
                flared.push(entry);
                flared.extend_from_slice(&pts);
                flared.push(mid);
                flared.push(tip);
                pts = flared;
            }
        }

        // 3f) _maybe_simplify
        if !closed && simplify_mm > 0.0 {
            let simp = rdp_simplify(&pts, simplify_mm);
            if simp.len() >= 2 {
                pts = simp;
            }
        }

        out_lens.push(pts.len() as u32);
        for p in pts {
            out_pts.push(p[0]);
            out_pts.push(p[1]);
        }
    }

    Ok(PerturbBatchOut {
        pts: out_pts,
        lens: out_lens,
    })
}
