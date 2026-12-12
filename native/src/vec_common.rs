//! SVG / PDF / DXF 原生导入与矢量合理化公共几何模块（纯 std 零外部依赖）。

use std::collections::{BTreeMap, HashMap};
use std::f64::consts::PI;

pub const ROLE_STRUCTURE: u8 = 0;
pub const ROLE_GLYPH: u8 = 1;

/// 内部双精度矢量笔画结构。
#[derive(Clone, Debug)]
pub struct NativeStroke {
    pub pts: Vec<[f64; 2]>,
    pub closed: bool,
    pub role: u8,
}

/// 跨 FFI 返回的扁平矢量笔画与 JSON 元信息容器。
pub struct VecStrokeOut {
    pub points_xy: Vec<f64>,
    pub stroke_lens: Vec<u32>,
    pub stroke_closed: Vec<u8>,
    pub stroke_roles: Vec<u8>,
    pub meta_json: Vec<u8>,
}

impl VecStrokeOut {
    pub fn from_strokes(strokes: &[NativeStroke], meta_json: String) -> Self {
        let mut total_pts = 0usize;
        let mut n_valid = 0usize;
        for s in strokes {
            if s.pts.len() >= 2 {
                total_pts += s.pts.len();
                n_valid += 1;
            }
        }
        let mut points_xy = Vec::with_capacity(total_pts * 2);
        let mut stroke_lens = Vec::with_capacity(n_valid);
        let mut stroke_closed = Vec::with_capacity(n_valid);
        let mut stroke_roles = Vec::with_capacity(n_valid);
        for s in strokes {
            if s.pts.len() < 2 {
                continue;
            }
            let len = s.pts.len().min(u32::MAX as usize) as u32;
            stroke_lens.push(len);
            stroke_closed.push(if s.closed { 1 } else { 0 });
            stroke_roles.push(s.role);
            for &[x, y] in &s.pts {
                points_xy.push(x);
                points_xy.push(y);
            }
        }
        Self {
            points_xy,
            stroke_lens,
            stroke_closed,
            stroke_roles,
            meta_json: meta_json.into_bytes(),
        }
    }
}

/// 将字符串转义为合法 JSON 字符串（含外层双引号）。
pub fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 4);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                use std::fmt::Write;
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// 序列化字符串数组为 JSON 数组。
pub fn json_str_array(items: &[String]) -> String {
    let mut out = String::from("[");
    for (idx, item) in items.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        out.push_str(&json_escape(item));
    }
    out.push(']');
    out
}

/// 轴对齐二维包围盒。
#[derive(Clone, Copy, Debug)]
pub struct BBox {
    pub x0: f64,
    pub y0: f64,
    pub x1: f64,
    pub y1: f64,
    pub valid: bool,
}

impl BBox {
    pub fn empty() -> Self {
        Self {
            x0: 0.0,
            y0: 0.0,
            x1: 0.0,
            y1: 0.0,
            valid: false,
        }
    }

    #[inline]
    pub fn expand(&mut self, x: f64, y: f64) {
        if !x.is_finite() || !y.is_finite() {
            return;
        }
        if !self.valid {
            self.x0 = x;
            self.x1 = x;
            self.y0 = y;
            self.y1 = y;
            self.valid = true;
        } else {
            if x < self.x0 {
                self.x0 = x;
            }
            if x > self.x1 {
                self.x1 = x;
            }
            if y < self.y0 {
                self.y0 = y;
            }
            if y > self.y1 {
                self.y1 = y;
            }
        }
    }

    pub fn from_strokes(strokes: &[NativeStroke]) -> Self {
        let mut b = Self::empty();
        for s in strokes {
            for &[x, y] in &s.pts {
                b.expand(x, y);
            }
        }
        b
    }

    #[inline]
    pub fn width(&self) -> f64 {
        if self.valid {
            self.x1 - self.x0
        } else {
            0.0
        }
    }

    #[inline]
    pub fn height(&self) -> f64 {
        if self.valid {
            self.y1 - self.y0
        } else {
            0.0
        }
    }
}

/// 2D 仿射矩阵 `[a, b, c, d, e, f]`，对应点变换 `x' = a*x + c*y + e, y' = b*x + d*y + f`。
pub type Mat6 = [f64; 6];

pub const IDENTITY_MAT: Mat6 = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0];

/// 矩阵组合 `compose(m1, m2)`：先施加 `m2`，再施加 `m1`。
#[inline]
pub fn mat_compose(m1: Mat6, m2: Mat6) -> Mat6 {
    let [a1, b1, c1, d1, e1, f1] = m1;
    let [a2, b2, c2, d2, e2, f2] = m2;
    [
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    ]
}

/// PDF `cm` 矩阵组合（与 `pdf_import.py::_mat_mul` 完全一致）。
#[inline]
pub fn pdf_mat_mul(m_cur: Mat6, m_new: Mat6) -> Mat6 {
    mat_compose(m_cur, m_new)
}

#[inline]
pub fn apply_mat(p: [f64; 2], m: Mat6) -> [f64; 2] {
    [m[0] * p[0] + m[2] * p[1] + m[4], m[1] * p[0] + m[3] * p[1] + m[5]]
}

/// 与 Python `round(x)` 一致的银行家舍入取整。
#[inline]
fn round_i64(v: f64) -> i64 {
    v.round_ties_even() as i64
}

/// 迭代版 Douglas-Peucker 折线抽稀（防深路径栈溢出）。
pub fn rdp_iter(pts: &[[f64; 2]], eps: f64) -> Vec<[f64; 2]> {
    let n = pts.len();
    if n <= 2 {
        return pts.to_vec();
    }
    let mut keep = vec![false; n];
    keep[0] = true;
    keep[n - 1] = true;
    let mut stack = vec![(0usize, n - 1)];
    while let Some((a, b)) = stack.pop() {
        if b - a <= 1 {
            continue;
        }
        let [x0, y0] = pts[a];
        let [x1, y1] = pts[b];
        let dx = x1 - x0;
        let dy = y1 - y0;
        let l2 = dx * dx + dy * dy;
        let mut max_d = -1.0f64;
        let mut max_i = a;
        for (i, &[px, py]) in pts.iter().enumerate().take(b).skip(a + 1) {
            let d = if l2 < 1e-12 {
                (px - x0).hypot(py - y0)
            } else {
                let t = (((px - x0) * dx + (py - y0) * dy) / l2).clamp(0.0, 1.0);
                (px - (x0 + t * dx)).hypot(py - (y0 + t * dy))
            };
            if d > max_d {
                max_d = d;
                max_i = i;
            }
        }
        if max_d > eps {
            keep[max_i] = true;
            stack.push((a, max_i));
            stack.push((max_i, b));
        }
    }
    pts.iter()
        .zip(keep.iter())
        .filter_map(|(&p, &k)| if k { Some(p) } else { None })
        .collect()
}

/// 按角度归桶、桶内法向截距聚类并合并共线重叠/衔接 2 点线段。
pub fn dedup_collinear_segments(
    segs: &[([f64; 2], [f64; 2])],
    tol: f64,
) -> Vec<([f64; 2], [f64; 2])> {
    if segs.is_empty() {
        return Vec::new();
    }
    #[derive(Clone, Copy)]
    struct SegItem {
        d: f64,
        t0: f64,
        t1: f64,
        ux: f64,
        uy: f64,
        nx: f64,
        ny: f64,
    }

    let mut buckets: BTreeMap<i64, Vec<SegItem>> = BTreeMap::new();
    for &(p0, p1) in segs {
        let dx = p1[0] - p0[0];
        let dy = p1[1] - p0[1];
        if dx.hypot(dy) < 1e-5 {
            continue;
        }
        let mut ang = dy.atan2(dx);
        if ang < 0.0 {
            ang += PI;
        }
        if ang >= PI - 1e-4 {
            ang = 0.0;
        }
        let (uy, ux) = ang.sin_cos();
        let nx = -uy;
        let ny = ux;
        let d = nx * p0[0] + ny * p0[1];
        let mut t0 = ux * p0[0] + uy * p0[1];
        let mut t1 = ux * p1[0] + uy * p1[1];
        if t0 > t1 {
            std::mem::swap(&mut t0, &mut t1);
        }
        let key = round_i64(ang * 500.0);
        buckets.entry(key).or_default().push(SegItem {
            d,
            t0,
            t1,
            ux,
            uy,
            nx,
            ny,
        });
    }

    let mut out = Vec::new();
    for (_k, mut items) in buckets {
        items.sort_by(|a, b| a.d.total_cmp(&b.d));
        // 按连续法向截距聚类，避免固定整数格边界分裂共线线
        let mut start = 0usize;
        while start < items.len() {
            let mut end = start + 1;
            while end < items.len() && (items[end].d - items[end - 1].d).abs() <= tol {
                end += 1;
            }
            let cl = &mut items[start..end];
            cl.sort_by(|a, b| a.t0.total_cmp(&b.t0));
            let mut cur_t0 = cl[0].t0;
            let mut cur_t1 = cl[0].t1;
            let mut ux = cl[0].ux;
            let mut uy = cl[0].uy;
            let mut nx = cl[0].nx;
            let mut ny = cl[0].ny;
            let mut cur_d = cl[0].d;
            for it in cl.iter().skip(1) {
                if it.t0 <= cur_t1 + tol {
                    if it.t1 > cur_t1 {
                        cur_t1 = it.t1;
                    }
                } else {
                    if cur_t1 - cur_t0 >= 1e-5 {
                        out.push((
                            [ux * cur_t0 + nx * cur_d, uy * cur_t0 + ny * cur_d],
                            [ux * cur_t1 + nx * cur_d, uy * cur_t1 + ny * cur_d],
                        ));
                    }
                    cur_t0 = it.t0;
                    cur_t1 = it.t1;
                    ux = it.ux;
                    uy = it.uy;
                    nx = it.nx;
                    ny = it.ny;
                    cur_d = it.d;
                }
            }
            if cur_t1 - cur_t0 >= 1e-5 {
                out.push((
                    [ux * cur_t0 + nx * cur_d, uy * cur_t0 + ny * cur_d],
                    [ux * cur_t1 + nx * cur_d, uy * cur_t1 + ny * cur_d],
                ));
            }
            start = end;
        }
    }
    out
}

/// 按端点空间邻近关系拼接开放折线，减少写字机频繁抬落笔。
pub fn chain_open_strokes(polylines: &[Vec<[f64; 2]>], tol: f64) -> Vec<NativeStroke> {
    if polylines.is_empty() {
        return Vec::new();
    }
    let q = 1.0 / tol.max(1e-4);
    let qpt = |p: [f64; 2]| -> (i64, i64) { (round_i64(p[0] * q), round_i64(p[1] * q)) };

    let mut adj: HashMap<(i64, i64), Vec<(usize, bool)>> = HashMap::with_capacity(polylines.len() * 2);
    for (idx, pts) in polylines.iter().enumerate() {
        if pts.len() < 2 {
            continue;
        }
        adj.entry(qpt(pts[0])).or_default().push((idx, true));
        adj.entry(qpt(*pts.last().unwrap())).or_default().push((idx, false));
    }

    let mut used = vec![false; polylines.len()];
    let mut out = Vec::new();
    for i in 0..polylines.len() {
        if used[i] || polylines[i].len() < 2 {
            continue;
        }
        used[i] = true;
        let mut chain = polylines[i].clone();

        // 向链尾延伸
        loop {
            let key = qpt(*chain.last().unwrap());
            let mut found = None;
            if let Some(cands) = adj.get(&key) {
                for &(idx, is_start) in cands {
                    if !used[idx] {
                        found = Some((idx, is_start));
                        break;
                    }
                }
            }
            let Some((idx, is_start)) = found else { break };
            used[idx] = true;
            if is_start {
                chain.extend_from_slice(&polylines[idx][1..]);
            } else {
                for &pt in polylines[idx].iter().rev().skip(1) {
                    chain.push(pt);
                }
            }
        }

        // 向链首延伸
        loop {
            let key = qpt(chain[0]);
            let mut found = None;
            if let Some(cands) = adj.get(&key) {
                for &(idx, is_start) in cands {
                    if !used[idx] {
                        found = Some((idx, is_start));
                        break;
                    }
                }
            }
            let Some((idx, is_start)) = found else { break };
            used[idx] = true;
            let prefix_len = polylines[idx].len() - 1;
            let mut new_chain = Vec::with_capacity(prefix_len + chain.len());
            if is_start {
                for &pt in polylines[idx].iter().rev().take(prefix_len) {
                    new_chain.push(pt);
                }
            } else {
                new_chain.extend_from_slice(&polylines[idx][..prefix_len]);
            }
            new_chain.extend_from_slice(&chain);
            chain = new_chain;
        }

        let first = chain[0];
        let last = *chain.last().unwrap();
        let closed = chain.len() >= 4 && (first[0] - last[0]).hypot(first[1] - last[1]) <= tol;
        if closed {
            chain.pop();
        }
        if chain.len() >= 2 {
            out.push(NativeStroke {
                pts: chain,
                closed,
                role: ROLE_STRUCTURE,
            });
        }
    }
    out
}

/// PDF 矢量笔画合理化管道（退化清理、密集三角网格消边、共线去重与开放线拼接）。
///
/// 算法与 `pdf_import.py::optimize_pdf_strokes` 完全对齐，`ROLE_GLYPH` 文字笔画原样保护。
pub fn optimize_pdf_strokes_native(
    strokes: &[NativeStroke],
    tol_mm: f64,
    simplify_eps_mm: f64,
) -> Vec<NativeStroke> {
    let mut glyph_strokes: Vec<NativeStroke> = Vec::new();
    let mut open_2pt: Vec<([f64; 2], [f64; 2])> = Vec::new();
    let mut open_multi: Vec<Vec<[f64; 2]>> = Vec::new();
    let mut closed_other: Vec<NativeStroke> = Vec::new();

    struct TriItem {
        p0: [f64; 2],
        p1: [f64; 2],
        p2: [f64; 2],
        max_edge: f64,
    }
    let mut triangles: Vec<TriItem> = Vec::new();

    for s in strokes {
        if s.role == ROLE_GLYPH {
            glyph_strokes.push(s.clone());
            continue;
        }
        if s.pts.len() < 2 {
            continue;
        }
        let mut dedup = Vec::with_capacity(s.pts.len());
        dedup.push(s.pts[0]);
        for &p in &s.pts[1..] {
            let last = *dedup.last().unwrap();
            if (p[0] - last[0]).hypot(p[1] - last[1]) > 1e-5 {
                dedup.push(p);
            }
        }
        if s.closed && dedup.len() >= 2 {
            let f = dedup[0];
            let l = *dedup.last().unwrap();
            if (f[0] - l[0]).hypot(f[1] - l[1]) < 1e-3 {
                dedup.pop();
            }
        }
        if dedup.len() < 2 {
            continue;
        }
        if s.closed && dedup.len() < 3 {
            continue;
        }

        if s.closed && dedup.len() == 3 {
            let [p0, p1, p2] = [dedup[0], dedup[1], dedup[2]];
            let area2 = ((p1[0] - p0[0]) * (p2[1] - p0[1]) - (p2[0] - p0[0]) * (p1[1] - p0[1])).abs();
            if area2 < 1e-6 {
                continue;
            }
            let e0 = (p1[0] - p0[0]).hypot(p1[1] - p0[1]);
            let e1 = (p2[0] - p1[0]).hypot(p2[1] - p1[1]);
            let e2 = (p0[0] - p2[0]).hypot(p0[1] - p2[1]);
            let max_edge = e0.max(e1).max(e2);
            triangles.push(TriItem { p0, p1, p2, max_edge });
            continue;
        }

        if s.closed {
            closed_other.push(NativeStroke {
                pts: dedup,
                closed: true,
                role: ROLE_STRUCTURE,
            });
        } else if dedup.len() == 2 {
            open_2pt.push((dedup[0], dedup[1]));
        } else {
            open_multi.push(dedup);
        }
    }

    let mesh_mode = triangles.len() >= 16;
    type QPt = (i64, i64);
    type EdgeKey = (QPt, QPt);
    let qpt_tri = |p: [f64; 2]| -> QPt { (round_i64(p[0] * 1000.0), round_i64(p[1] * 1000.0)) };

    let mut tri_edges: HashMap<EdgeKey, (usize, usize, [f64; 2], [f64; 2])> = HashMap::new();
    let mut next_order: usize = 0;
    for t in &triangles {
        if mesh_mode && t.max_edge <= 5.0 {
            let ps = [t.p0, t.p1, t.p2];
            let qs = [qpt_tri(t.p0), qpt_tri(t.p1), qpt_tri(t.p2)];
            for i in 0..3 {
                let j = (i + 1) % 3;
                let a = qs[i];
                let b = qs[j];
                if a == b {
                    continue;
                }
                let (k, pa, pb) = if a < b {
                    ((a, b), ps[i], ps[j])
                } else {
                    ((b, a), ps[j], ps[i])
                };
                if let Some(entry) = tri_edges.get_mut(&k) {
                    entry.0 += 1;
                } else {
                    tri_edges.insert(k, (1, next_order, pa, pb));
                    next_order += 1;
                }
            }
        } else {
            closed_other.push(NativeStroke {
                pts: vec![t.p0, t.p1, t.p2],
                closed: true,
                role: ROLE_STRUCTURE,
            });
        }
    }

    let mut boundary_strokes: Vec<NativeStroke> = Vec::new();
    if !tri_edges.is_empty() {
        let mut b_edges: Vec<(usize, QPt, QPt, [f64; 2], [f64; 2])> = Vec::new();
        for ((a, b), (cnt, ord, pa, pb)) in tri_edges {
            if cnt % 2 == 1 {
                b_edges.push((ord, a, b, pa, pb));
            }
        }
        // 按首次插入顺序排序，对齐 Python Counter/defaultdict 确定性遍历顺序
        b_edges.sort_unstable_by_key(|e| e.0);

        let mut node_id: HashMap<QPt, usize> = HashMap::with_capacity(b_edges.len());
        let mut adj: Vec<Vec<(usize, usize)>> = Vec::with_capacity(b_edges.len());
        let mut edge_nodes: Vec<(usize, usize, [f64; 2], [f64; 2])> =
            Vec::with_capacity(b_edges.len());
        for (idx, &(_ord, a, b, pa, pb)) in b_edges.iter().enumerate() {
            let aid = if let Some(&id) = node_id.get(&a) {
                id
            } else {
                let id = adj.len();
                node_id.insert(a, id);
                adj.push(Vec::new());
                id
            };
            let bid = if let Some(&id) = node_id.get(&b) {
                id
            } else {
                let id = adj.len();
                node_id.insert(b, id);
                adj.push(Vec::new());
                id
            };
            edge_nodes.push((aid, bid, pa, pb));
            adj[aid].push((bid, idx));
            adj[bid].push((aid, idx));
        }

        let mut used = vec![false; edge_nodes.len()];
        let pt_of = |qnode: usize, idx: usize| -> [f64; 2] {
            let (aid, _, pa, pb) = edge_nodes[idx];
            if qnode == aid { pa } else { pb }
        };

        for pass_idx in 0..2 {
            for nid in 0..adj.len() {
                if pass_idx == 0 && adj[nid].len() == 2 {
                    continue;
                }
                for &(nxt, eidx) in &adj[nid] {
                    if used[eidx] {
                        continue;
                    }
                    used[eidx] = true;
                    let mut chain_q = vec![nid, nxt];
                    let mut chain_p = vec![pt_of(nid, eidx), pt_of(nxt, eidx)];
                    let mut cur = nxt;
                    loop {
                        let mut found = None;
                        for &(nb, ei) in &adj[cur] {
                            if !used[ei] {
                                found = Some((nb, ei));
                                break;
                            }
                        }
                        let Some((nb, ei)) = found else { break };
                        used[ei] = true;
                        chain_q.push(nb);
                        chain_p.push(pt_of(nb, ei));
                        cur = nb;
                        if cur == nid {
                            break;
                        }
                    }
                    let is_closed = chain_q.len() >= 3 && chain_q[0] == *chain_q.last().unwrap();
                    if is_closed {
                        chain_p.pop();
                    }
                    if is_closed && chain_p.len() >= 3 {
                        let mut ring = chain_p;
                        ring.push(ring[0]);
                        let mut pts_s = rdp_iter(&ring, simplify_eps_mm);
                        if pts_s.len() >= 4 {
                            pts_s.pop();
                            boundary_strokes.push(NativeStroke {
                                pts: pts_s,
                                closed: true,
                                role: ROLE_STRUCTURE,
                            });
                        }
                    } else if chain_p.len() >= 2 {
                        let pts_s = rdp_iter(&chain_p, simplify_eps_mm);
                        if pts_s.len() >= 2 {
                            boundary_strokes.push(NativeStroke {
                                pts: pts_s,
                                closed: false,
                                role: ROLE_STRUCTURE,
                            });
                        }
                    }
                }
            }
        }
    }

    let merged_2pt = dedup_collinear_segments(&open_2pt, tol_mm);
    let mut open_all: Vec<Vec<[f64; 2]>> = Vec::with_capacity(merged_2pt.len() + open_multi.len());
    for (p0, p1) in merged_2pt {
        open_all.push(vec![p0, p1]);
    }
    open_all.extend(open_multi);
    let mut out = chain_open_strokes(&open_all, tol_mm);
    out.extend(closed_other);
    out.extend(boundary_strokes);
    out.extend(glyph_strokes);
    out
}

/// PDF 三次贝塞尔曲线自适应离散（不含起点 `p0`）。
pub fn pdf_cubic_bezier_flatten(
    p0: [f64; 2],
    p1: [f64; 2],
    p2: [f64; 2],
    p3: [f64; 2],
    tolerance_pt: f64,
) -> Vec<[f64; 2]> {
    let dx = p3[0] - p0[0];
    let dy = p3[1] - p0[1];
    let chord = dx.hypot(dy);
    if chord < 1e-6 && (p1[0] - p0[0]).hypot(p1[1] - p0[1]) < 1e-6 {
        return vec![p3];
    }
    let poly_len = (p1[0] - p0[0]).hypot(p1[1] - p0[1])
        + (p2[0] - p1[0]).hypot(p2[1] - p1[1])
        + (p3[0] - p2[0]).hypot(p3[1] - p2[1]);
    if (poly_len - chord).abs() <= (tolerance_pt * 0.05).max(1e-5) {
        return vec![p3];
    }
    let n = ((poly_len / (tolerance_pt * 3.0).max(0.25)) as usize + 2).clamp(4, 64);
    let mut pts = Vec::with_capacity(n);
    for k in 1..=n {
        let t = (k as f64) / (n as f64);
        let mt = 1.0 - t;
        let a = mt * mt * mt;
        let b = 3.0 * mt * mt * t;
        let c = 3.0 * mt * t * t;
        let d = t * t * t;
        pts.push([
            a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
            a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1],
        ]);
    }
    pts
}

/// SVG 二次/三次贝塞尔曲线离散（与 `svg_import.py::_flatten_curve` 策略对齐，不含起点 `p0`）。
pub fn svg_bezier_flatten(
    p0: [f64; 2],
    c1: [f64; 2],
    c2: Option<[f64; 2]>,
    p_end: [f64; 2],
    samples: usize,
) -> Vec<[f64; 2]> {
    let dx = p_end[0] - p0[0];
    let dy = p_end[1] - p0[1];
    let chord2 = dx * dx + dy * dy;
    if chord2 <= 1e-18 {
        return vec![p_end];
    }
    let mut dev = 0.0f64;
    let mut poly_len = chord2.sqrt();
    let mut prev = p0;
    let ctrls: [Option<[f64; 2]>; 3] = [Some(c1), c2, Some(p_end)];
    for opt in ctrls {
        if let Some(c) = opt {
            let cross = ((c[0] - prev[0]) * dy - (c[1] - prev[1]) * dx).abs();
            if cross > dev {
                dev = cross;
            }
            poly_len += (c[0] - prev[0]).hypot(c[1] - prev[1]);
            prev = c;
        }
    }
    if dev * dev <= chord2 * 1e-6 {
        return vec![p_end];
    }
    let n = ((poly_len / 2.0) as usize + 1).clamp(1, samples);
    let mut pts = Vec::with_capacity(n);
    match c2 {
        None => {
            for i in 1..=n {
                let t = (i as f64) / (n as f64);
                let mt = 1.0 - t;
                let a = mt * mt;
                let b = 2.0 * mt * t;
                let c = t * t;
                pts.push([
                    a * p0[0] + b * c1[0] + c * p_end[0],
                    a * p0[1] + b * c1[1] + c * p_end[1],
                ]);
            }
        }
        Some(cc2) => {
            for i in 1..=n {
                let t = (i as f64) / (n as f64);
                let mt = 1.0 - t;
                let a = mt * mt * mt;
                let b = 3.0 * mt * mt * t;
                let c = 3.0 * mt * t * t;
                let d = t * t * t;
                pts.push([
                    a * p0[0] + b * c1[0] + c * cc2[0] + d * p_end[0],
                    a * p0[1] + b * c1[1] + c * cc2[1] + d * p_end[1],
                ]);
            }
        }
    }
    pts
}

/// W3C SVG 1.1 F.6.5/F.6.6 椭圆弧离散（不含起点 `(x1, y1)`，精确落到终点 `(x2, y2)`）。
#[allow(clippy::too_many_arguments)]
pub fn svg_arc_flatten(
    x1: f64,
    y1: f64,
    mut rx: f64,
    mut ry: f64,
    phi_deg: f64,
    large_arc: bool,
    sweep: bool,
    x2: f64,
    y2: f64,
) -> Vec<[f64; 2]> {
    if (x1 - x2).abs() < 1e-9 && (y1 - y2).abs() < 1e-9 {
        return Vec::new();
    }
    rx = rx.abs();
    ry = ry.abs();
    if rx < 1e-9 || ry < 1e-9 {
        return vec![[x2, y2]];
    }
    let phi = phi_deg.to_radians();
    let (sin_phi, cos_phi) = phi.sin_cos();

    let dx2 = (x1 - x2) * 0.5;
    let dy2 = (y1 - y2) * 0.5;
    let x1p = cos_phi * dx2 + sin_phi * dy2;
    let y1p = -sin_phi * dx2 + cos_phi * dy2;

    let mut rx2 = rx * rx;
    let mut ry2 = ry * ry;
    let x1p2 = x1p * x1p;
    let y1p2 = y1p * y1p;
    let lambda = x1p2 / rx2 + y1p2 / ry2;
    if lambda > 1.0 {
        let s = lambda.sqrt();
        rx *= s;
        ry *= s;
        rx2 = rx * rx;
        ry2 = ry * ry;
    }

    let num = (rx2 * ry2 - rx2 * y1p2 - ry2 * x1p2).max(0.0);
    let den = rx2 * y1p2 + ry2 * x1p2;
    let coef_abs = if den > 1e-18 { (num / den).sqrt() } else { 0.0 };
    let sign = if large_arc == sweep { -1.0 } else { 1.0 };
    let cxp = sign * coef_abs * (rx * y1p / ry);
    let cyp = sign * coef_abs * (-ry * x1p / rx);

    let cx = cos_phi * cxp - sin_phi * cyp + (x1 + x2) * 0.5;
    let cy = sin_phi * cxp + cos_phi * cyp + (y1 + y2) * 0.5;

    let vec_angle = |ux: f64, uy: f64, vx: f64, vy: f64| -> f64 {
        let dot = ux * vx + uy * vy;
        let len = (ux * ux + uy * uy).sqrt() * (vx * vx + vy * vy).sqrt();
        let cos_v = if len > 1e-18 { (dot / len).clamp(-1.0, 1.0) } else { 1.0 };
        let mut ang = cos_v.acos();
        if ux * vy - uy * vx < 0.0 {
            ang = -ang;
        }
        ang
    };

    let vx1 = (x1p - cxp) / rx;
    let vy1 = (y1p - cyp) / ry;
    let vx2 = (-x1p - cxp) / rx;
    let vy2 = (-y1p - cyp) / ry;

    let theta1 = vec_angle(1.0, 0.0, vx1, vy1);
    let mut dtheta = vec_angle(vx1, vy1, vx2, vy2);
    if !sweep && dtheta > 0.0 {
        dtheta -= 2.0 * PI;
    } else if sweep && dtheta < 0.0 {
        dtheta += 2.0 * PI;
    }

    let n = ((64.0 * dtheta.abs() / (2.0 * PI)) as usize).clamp(12, 256);
    let mut pts = Vec::with_capacity(n);
    for i in 1..n {
        let t = theta1 + dtheta * (i as f64) / (n as f64);
        let (st, ct) = t.sin_cos();
        let x = cx + cos_phi * (rx * ct) - sin_phi * (ry * st);
        let y = cy + sin_phi * (rx * ct) + cos_phi * (ry * st);
        pts.push([x, y]);
    }
    pts.push([x2, y2]);
    pts
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_optimize_preserves_large_shared_triangles_and_merges_fine_mesh() {
        // 1) 2 个共边 10mm 大三角形不应被消边
        let big = vec![
            NativeStroke {
                pts: vec![[0.0, 0.0], [10.0, 0.0], [10.0, 10.0]],
                closed: true,
                role: ROLE_STRUCTURE,
            },
            NativeStroke {
                pts: vec![[0.0, 0.0], [10.0, 10.0], [0.0, 10.0]],
                closed: true,
                role: ROLE_STRUCTURE,
            },
        ];
        let out_big = optimize_pdf_strokes_native(&big, 0.02, 0.03);
        assert_eq!(out_big.len(), 2);

        // 2) 20 个 1x1 小格子三角网格（共 10x1 的 20 个三角）应提取为外轮廓
        let mut mesh = Vec::new();
        for i in 0..10 {
            let x0 = i as f64;
            let x1 = (i + 1) as f64;
            mesh.push(NativeStroke {
                pts: vec![[x0, 0.0], [x1, 0.0], [x1, 1.0]],
                closed: true,
                role: ROLE_STRUCTURE,
            });
            mesh.push(NativeStroke {
                pts: vec![[x0, 0.0], [x1, 1.0], [x0, 1.0]],
                closed: true,
                role: ROLE_STRUCTURE,
            });
        }
        let out_mesh = optimize_pdf_strokes_native(&mesh, 0.02, 0.03);
        assert_eq!(out_mesh.len(), 1);
        assert!(out_mesh[0].closed);
    }

    #[test]
    fn test_collinear_dedup_cross_bucket_and_glyph_preserved() {
        let mut segs = Vec::new();
        segs.push(NativeStroke {
            pts: vec![[0.0, 1.0001], [10.0, 1.0001]],
            closed: false,
            role: ROLE_STRUCTURE,
        });
        segs.push(NativeStroke {
            pts: vec![[10.0, 0.9999], [20.0, 0.9999]],
            closed: false,
            role: ROLE_STRUCTURE,
        });
        let glyph_pts = vec![[0.0, 0.0], [0.5, 0.01], [1.0, 0.0]];
        segs.push(NativeStroke {
            pts: glyph_pts.clone(),
            closed: false,
            role: ROLE_GLYPH,
        });
        let out = optimize_pdf_strokes_native(&segs, 0.02, 0.5);
        assert_eq!(out.len(), 2);
        assert_eq!(out[0].role, ROLE_STRUCTURE);
        assert_eq!(out[0].pts.len(), 2);
        assert_eq!(out[1].role, ROLE_GLYPH);
        assert_eq!(out[1].pts, glyph_pts);
    }
}
