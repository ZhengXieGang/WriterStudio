//! 高速零依赖 ASCII CAD DXF 解析与几何离散模块。
//!
//! 功能与 `writerstudio/content/dxf_import.py` 完全对齐：支持 HEADER 单位检测、
//! TABLES 图层状态、BLOCKS/INSERT（含行列阵列与旋转缩放）、11 类实体及 NURBS 样条。

use std::collections::{HashMap, HashSet};
use std::f64::consts::PI;

use crate::vec_common::{
    apply_mat, json_escape, json_str_array, mat_compose, BBox, Mat6, NativeStroke, VecStrokeOut,
    IDENTITY_MAT, ROLE_STRUCTURE,
};

const MAX_INSERT_DEPTH: usize = 16;

fn dxf_unit_to_mm(name: &str) -> Option<f64> {
    match name {
        "mm" => Some(1.0),
        "cm" => Some(10.0),
        "m" => Some(1000.0),
        "in" => Some(25.4),
        "ft" => Some(304.8),
        "pt" => Some(25.4 / 72.0),
        _ => None,
    }
}

fn insunits_map(code: i32) -> (&'static str, f64) {
    match code {
        0 => ("unitless", 1.0),
        1 => ("in", 25.4),
        2 => ("ft", 304.8),
        3 => ("mi", 1_609_344.0),
        4 => ("mm", 1.0),
        5 => ("cm", 10.0),
        6 => ("m", 1000.0),
        7 => ("km", 1_000_000.0),
        8 => ("uin", 25.4e-6),
        9 => ("mil", 25.4e-3),
        10 => ("yd", 914.4),
        11 => ("A", 1e-7),
        12 => ("nm", 1e-6),
        13 => ("um", 1e-3),
        14 => ("dm", 100.0),
        15 => ("dam", 10_000.0),
        16 => ("hm", 100_000.0),
        17 => ("Gm", 1e12),
        18 => ("au", 1.495978707e14),
        19 => ("ly", 9.4607304725808e18),
        20 => ("pc", 3.085677581491367e19),
        _ => ("mm", 1.0),
    }
}

#[inline]
fn is_drawable_type(t: &str) -> bool {
    matches!(
        t,
        "LINE"
            | "LWPOLYLINE"
            | "POLYLINE"
            | "CIRCLE"
            | "ARC"
            | "ELLIPSE"
            | "SPLINE"
            | "SOLID"
            | "TRACE"
            | "3DFACE"
            | "INSERT"
    )
}

#[inline]
fn to_f64(s: &str, default: f64) -> f64 {
    s.trim().parse::<f64>().ok().filter(|v| v.is_finite()).unwrap_or(default)
}

#[inline]
fn to_i32(s: &str, default: i32) -> i32 {
    if let Ok(v) = s.trim().parse::<i32>() {
        return v;
    }
    s.trim()
        .parse::<f64>()
        .ok()
        .filter(|v| v.is_finite())
        .map(|v| v as i32)
        .unwrap_or(default)
}

struct Pair<'a> {
    code: i32,
    val: &'a str,
}

fn split_dxf_lines(text: &str) -> Vec<&str> {
    let b = text.as_bytes();
    let n = b.len();
    let mut out = Vec::new();
    let mut start = 0usize;
    let mut i = 0usize;
    while i < n {
        if b[i] == b'\r' {
            out.push(&text[start..i]);
            if i + 1 < n && b[i + 1] == b'\n' {
                i += 2;
            } else {
                i += 1;
            }
            start = i;
        } else if b[i] == b'\n' {
            out.push(&text[start..i]);
            i += 1;
            start = i;
        } else {
            i += 1;
        }
    }
    if start < n {
        out.push(&text[start..n]);
    }
    out
}

fn tokenize_pairs(text: &str) -> Result<Vec<Pair<'_>>, String> {
    let lines = split_dxf_lines(text);
    let mut pairs = Vec::with_capacity(lines.len() / 2);
    let mut i = 0usize;
    while i + 1 < lines.len() {
        let code_str = lines[i].trim();
        let val_str = lines[i + 1].trim_end_matches(&['\r', '\n'][..]).trim();
        i += 2;
        if code_str.is_empty() {
            continue;
        }
        let code = code_str
            .parse::<i32>()
            .map_err(|_| format!("DXF 格式错误（非整型组码 '{code_str}'）"))?;
        pairs.push(Pair { code, val: val_str });
    }
    Ok(pairs)
}

#[derive(Clone, Copy)]
struct LayerInfo {
    frozen: bool,
    off: bool,
}

struct DxfEntity<'a> {
    etype: String,
    pairs: Vec<Pair<'a>>,
    sub_entities: Vec<DxfEntity<'a>>,
    layer: String,
    space: i32,
}

impl<'a> DxfEntity<'a> {
    fn first(&self, code: i32) -> Option<&'a str> {
        for p in &self.pairs {
            if p.code == code {
                return Some(p.val);
            }
        }
        None
    }

    fn first_f64(&self, code: i32, default: f64) -> f64 {
        self.first(code).map(|s| to_f64(s, default)).unwrap_or(default)
    }

    fn first_i32(&self, code: i32, default: i32) -> i32 {
        self.first(code).map(|s| to_i32(s, default)).unwrap_or(default)
    }
}

struct BlockDef<'a> {
    base_x: f64,
    base_y: f64,
    entities: Vec<DxfEntity<'a>>,
}

struct ParsedDxf<'a> {
    unit_name: String,
    unit_scale: f64,
    layers_meta: HashMap<String, LayerInfo>,
    blocks: HashMap<String, BlockDef<'a>>,
    entities: Vec<DxfEntity<'a>>,
}

fn make_entity<'a>(etype: String, pairs: Vec<Pair<'a>>) -> DxfEntity<'a> {
    let mut layer = String::from("0");
    let mut space = 0i32;
    for p in &pairs {
        if p.code == 8 && !p.val.is_empty() {
            layer = p.val.to_string();
        } else if p.code == 67 {
            space = to_i32(p.val, 0);
        }
    }
    DxfEntity {
        etype,
        pairs,
        sub_entities: Vec::new(),
        layer,
        space,
    }
}

fn read_entities_stream<'a>(
    pairs: &[Pair<'a>],
    start: usize,
    stop_values: &[&str],
) -> (Vec<DxfEntity<'a>>, usize) {
    let mut entities: Vec<DxfEntity<'a>> = Vec::new();
    let mut i = start;
    let mut cur_type: Option<String> = None;
    let mut cur_pairs: Vec<Pair<'a>> = Vec::new();
    let mut cur_poly: Option<DxfEntity<'a>> = None;

    let flush = |cur_type: &mut Option<String>,
                 cur_pairs: &mut Vec<Pair<'a>>,
                 cur_poly: &mut Option<DxfEntity<'a>>,
                 entities: &mut Vec<DxfEntity<'a>>| {
        let Some(et) = cur_type.take() else { return };
        let ps = std::mem::take(cur_pairs);
        let ent = make_entity(et, ps);
        if let Some(mut poly) = cur_poly.take() {
            if ent.etype == "VERTEX" {
                poly.sub_entities.push(ent);
                *cur_poly = Some(poly);
            } else if ent.etype == "SEQEND" {
                entities.push(poly);
            } else {
                entities.push(poly);
                entities.push(ent);
            }
        } else if ent.etype == "POLYLINE" {
            *cur_poly = Some(ent);
        } else {
            entities.push(ent);
        }
    };

    while i < pairs.len() {
        let p = &pairs[i];
        if p.code == 0 {
            flush(&mut cur_type, &mut cur_pairs, &mut cur_poly, &mut entities);
            let uval = p.val.to_ascii_uppercase();
            if stop_values.iter().any(|&s| s == uval) {
                if let Some(poly) = cur_poly.take() {
                    entities.push(poly);
                }
                return (entities, i);
            }
            cur_type = Some(uval);
        } else if cur_type.is_some() {
            cur_pairs.push(Pair {
                code: p.code,
                val: p.val,
            });
        }
        i += 1;
    }

    flush(&mut cur_type, &mut cur_pairs, &mut cur_poly, &mut entities);
    if let Some(poly) = cur_poly.take() {
        entities.push(poly);
    }
    (entities, i)
}

fn parse_dxf_pairs<'a>(pairs: &[Pair<'a>]) -> ParsedDxf<'a> {
    let mut layers_meta: HashMap<String, LayerInfo> = HashMap::new();
    let mut blocks: HashMap<String, BlockDef<'a>> = HashMap::new();
    let mut entities: Vec<DxfEntity<'a>> = Vec::new();
    let mut insunits: Option<i32> = None;
    let mut measurement: Option<i32> = None;

    let n = pairs.len();
    let mut i = 0usize;
    while i < n {
        if pairs[i].code == 0 && pairs[i].val.eq_ignore_ascii_case("SECTION") {
            i += 1;
            if i >= n {
                break;
            }
            let sec = if pairs[i].code == 2 {
                pairs[i].val.to_ascii_uppercase()
            } else {
                String::new()
            };
            i += 1;
            match sec.as_str() {
                "HEADER" => {
                    let mut cur_var = String::new();
                    while i < n {
                        let c = pairs[i].code;
                        let v = pairs[i].val;
                        if c == 0 && v.eq_ignore_ascii_case("ENDSEC") {
                            i += 1;
                            break;
                        }
                        if c == 9 {
                            cur_var = v.to_ascii_uppercase();
                        } else if cur_var == "$INSUNITS" && c == 70 {
                            insunits = Some(to_i32(v, 0));
                        } else if cur_var == "$MEASUREMENT" && c == 70 {
                            measurement = Some(to_i32(v, 1));
                        }
                        i += 1;
                    }
                }
                "TABLES" => {
                    let mut in_layer_table = false;
                    let mut in_layer_entry = false;
                    let mut l_name = String::new();
                    let mut l_flags = 0i32;
                    let mut l_color = 7i32;
                    while i < n {
                        let c = pairs[i].code;
                        let v = pairs[i].val;
                        if c == 0 && v.eq_ignore_ascii_case("ENDSEC") {
                            if in_layer_entry && !l_name.is_empty() {
                                layers_meta.insert(
                                    l_name.to_lowercase(),
                                    LayerInfo {
                                        frozen: (l_flags & 1) != 0,
                                        off: l_color < 0,
                                    },
                                );
                            }
                            i += 1;
                            break;
                        }
                        if c == 0 {
                            if in_layer_entry && !l_name.is_empty() {
                                layers_meta.insert(
                                    l_name.to_lowercase(),
                                    LayerInfo {
                                        frozen: (l_flags & 1) != 0,
                                        off: l_color < 0,
                                    },
                                );
                            }
                            in_layer_entry = false;
                            if v.eq_ignore_ascii_case("TABLE") || v.eq_ignore_ascii_case("ENDTAB") {
                                in_layer_table = false;
                            } else if v.eq_ignore_ascii_case("LAYER") && in_layer_table {
                                in_layer_entry = true;
                                l_name.clear();
                                l_flags = 0;
                                l_color = 7;
                            }
                        } else if c == 2 && !in_layer_entry && v.eq_ignore_ascii_case("LAYER") {
                            in_layer_table = true;
                        } else if in_layer_entry {
                            if c == 2 {
                                l_name = v.to_string();
                            } else if c == 70 {
                                l_flags = to_i32(v, 0);
                            } else if c == 62 {
                                l_color = to_i32(v, 7);
                            }
                        }
                        i += 1;
                    }
                }
                "BLOCKS" => {
                    while i < n {
                        let c = pairs[i].code;
                        let v = pairs[i].val;
                        if c == 0 && v.eq_ignore_ascii_case("ENDSEC") {
                            i += 1;
                            break;
                        }
                        if c == 0 && v.eq_ignore_ascii_case("BLOCK") {
                            i += 1;
                            let mut bname = String::new();
                            let mut bx = 0.0f64;
                            let mut by = 0.0f64;
                            while i < n {
                                let bc = pairs[i].code;
                                let bv = pairs[i].val;
                                if bc == 0 {
                                    break;
                                }
                                if bc == 2 {
                                    bname = bv.to_string();
                                } else if bc == 3 && bname.is_empty() {
                                    bname = bv.to_string();
                                } else if bc == 10 {
                                    bx = to_f64(bv, 0.0);
                                } else if bc == 20 {
                                    by = to_f64(bv, 0.0);
                                }
                                i += 1;
                            }
                            let (ents, next_i) = read_entities_stream(pairs, i, &["ENDBLK", "ENDSEC"]);
                            i = next_i;
                            if !bname.is_empty() {
                                blocks.insert(
                                    bname,
                                    BlockDef {
                                        base_x: bx,
                                        base_y: by,
                                        entities: ents,
                                    },
                                );
                            }
                            if i < n && pairs[i].val.eq_ignore_ascii_case("ENDBLK") {
                                i += 1;
                                while i < n && pairs[i].code != 0 {
                                    i += 1;
                                }
                            }
                            continue;
                        }
                        i += 1;
                    }
                }
                "ENTITIES" => {
                    let (ents, next_i) = read_entities_stream(pairs, i, &["ENDSEC"]);
                    entities.extend(ents);
                    i = next_i;
                    if i < n && pairs[i].val.eq_ignore_ascii_case("ENDSEC") {
                        i += 1;
                    }
                }
                _ => {
                    while i < n {
                        let c = pairs[i].code;
                        let v = pairs[i].val;
                        i += 1;
                        if c == 0 && v.eq_ignore_ascii_case("ENDSEC") {
                            break;
                        }
                    }
                }
            }
        } else {
            i += 1;
        }
    }

    let (unit_name, unit_scale) = if let Some(iu) = insunits {
        if iu == 0 && measurement == Some(0) {
            ("in", 25.4)
        } else {
            insunits_map(iu)
        }
    } else if measurement == Some(0) {
        ("in", 25.4)
    } else {
        ("mm", 1.0)
    };

    ParsedDxf {
        unit_name: unit_name.to_string(),
        unit_scale,
        layers_meta,
        blocks,
        entities,
    }
}

fn arc_segments_count(radius: f64, sweep_rad: f64, tolerance: f64) -> usize {
    let tol = tolerance.max(1e-3);
    let r = radius.abs().max(1e-6);
    let max_step = if r <= tol {
        PI / 6.0
    } else {
        let cos_v = (1.0 - tol / r).clamp(-1.0, 1.0);
        (2.0 * cos_v.acos()).max(PI / 256.0)
    };
    let n = (sweep_rad.abs() / max_step).ceil() as usize;
    let min_n = ((sweep_rad.abs() / (PI / 12.0)).ceil() as usize).max(6);
    n.max(min_n).min(512)
}

fn bulge_arc_points(
    p0: [f64; 2],
    p1: [f64; 2],
    bulge: f64,
    tolerance: f64,
) -> Vec<[f64; 2]> {
    if bulge.abs() < 1e-9 {
        return vec![p1];
    }
    let dx = p1[0] - p0[0];
    let dy = p1[1] - p0[1];
    let chord = dx.hypot(dy);
    if chord < 1e-9 {
        return vec![p1];
    }
    let theta = 4.0 * bulge.atan();
    let sin_half = (theta.abs() * 0.5).sin();
    if sin_half < 1e-9 {
        return vec![p1];
    }
    let radius = (chord * 0.5) / sin_half;
    let cot_half = (theta * 0.5).cos() / (theta * 0.5).sin();
    let mx = (p0[0] + p1[0]) * 0.5;
    let my = (p0[1] + p1[1]) * 0.5;
    let cx = mx - dy * 0.5 * cot_half;
    let cy = my + dx * 0.5 * cot_half;
    let start_ang = (p0[1] - cy).atan2(p0[0] - cx);
    let steps = arc_segments_count(radius, theta, tolerance);
    let mut pts = Vec::with_capacity(steps);
    for k in 1..steps {
        let ang = start_ang + theta * (k as f64) / (steps as f64);
        let (sa, ca) = ang.sin_cos();
        pts.push([cx + radius * ca, cy + radius * sa]);
    }
    pts.push(p1);
    pts
}

fn expand_poly_with_bulge(
    verts: &[(f64, f64, f64)],
    closed: bool,
    tolerance: f64,
) -> Vec<[f64; 2]> {
    if verts.len() < 2 {
        return verts.iter().map(|v| [v.0, v.1]).collect();
    }
    let mut pts = Vec::with_capacity(verts.len());
    pts.push([verts[0].0, verts[0].1]);
    for i in 0..verts.len() - 1 {
        let p0 = [verts[i].0, verts[i].1];
        let p1 = [verts[i + 1].0, verts[i + 1].1];
        pts.extend(bulge_arc_points(p0, p1, verts[i].2, tolerance));
    }
    if closed && verts.last().unwrap().2.abs() >= 1e-9 {
        let p0 = [verts.last().unwrap().0, verts.last().unwrap().1];
        let p1 = [verts[0].0, verts[0].1];
        let arc_pts = bulge_arc_points(p0, p1, verts.last().unwrap().2, tolerance);
        if arc_pts.len() > 1 {
            pts.extend_from_slice(&arc_pts[..arc_pts.len() - 1]);
        }
    }
    pts
}

fn eval_bspline(
    degree: usize,
    knots: &[f64],
    ctrl_pts: &[[f64; 2]],
    weights: &[f64],
    closed: bool,
    tolerance: f64,
) -> Vec<[f64; 2]> {
    let m = ctrl_pts.len();
    if m < 2 {
        return ctrl_pts.to_vec();
    }
    let p = degree.clamp(1, m - 1);

    let (ctrl_use, w_use, knots_u): (Vec<[f64; 2]>, Vec<f64>, Vec<f64>) =
        if closed && knots.len() < m + p + 1 {
            let mut wp = Vec::with_capacity(m + p);
            wp.extend_from_slice(ctrl_pts);
            wp.extend_from_slice(&ctrl_pts[..p]);
            let ww = if weights.len() == m {
                let mut v = Vec::with_capacity(m + p);
                v.extend_from_slice(weights);
                v.extend_from_slice(&weights[..p]);
                v
            } else {
                vec![1.0; m + p]
            };
            let n_ctrl = wp.len();
            let ku: Vec<f64> = (0..n_ctrl + p + 1).map(|i| i as f64).collect();
            (wp, ww, ku)
        } else {
            let cu = ctrl_pts.to_vec();
            let n_ctrl = cu.len();
            let wu = if weights.len() == n_ctrl {
                weights.to_vec()
            } else {
                vec![1.0; n_ctrl]
            };
            let ku = if knots.len() == n_ctrl + p + 1 {
                knots.to_vec()
            } else {
                let interior = n_ctrl.saturating_sub(p + 1);
                let mut v = Vec::with_capacity(n_ctrl + p + 1);
                v.extend(std::iter::repeat(0.0).take(p + 1));
                for idx in 0..interior {
                    v.push((idx + 1) as f64);
                }
                let end_k = (interior + 1).max(1) as f64;
                v.extend(std::iter::repeat(end_k).take(p + 1));
                v
            };
            (cu, wu, ku)
        };

    let n_ctrl = ctrl_use.len();
    let t_min = knots_u[p];
    let t_max = knots_u[n_ctrl];
    if t_max <= t_min + 1e-12 {
        return ctrl_pts.to_vec();
    }

    let poly_len: f64 = ctrl_use
        .windows(2)
        .map(|w| (w[1][0] - w[0][0]).hypot(w[1][1] - w[0][1]))
        .sum();
    let samples = ((poly_len / (tolerance * 2.0).max(0.05)) as usize + 16).clamp(24, 512);

    let mut basis = vec![0.0f64; p + 1];
    let mut out = Vec::with_capacity(samples + 1);
    for i in 0..=samples {
        let t = t_min + (t_max - t_min) * (i as f64) / (samples as f64);
        if t >= t_max - 1e-12 && !closed {
            out.push(*ctrl_use.last().unwrap());
            continue;
        }
        let mut k = n_ctrl - 1;
        for idx in p..n_ctrl {
            if knots_u[idx] <= t && t < knots_u[idx + 1] {
                k = idx;
                break;
            }
        }
        basis.fill(0.0);
        basis[0] = 1.0;
        for d in 1..=p {
            let mut saved = 0.0;
            for r in 0..d {
                let left_k = knots_u[k - d + 1 + r];
                let right_k = knots_u[k + 1 + r];
                let denom = right_k - left_k;
                if denom.abs() < 1e-15 {
                    basis[r] = saved;
                    saved = 0.0;
                    continue;
                }
                let temp = basis[r] / denom;
                basis[r] = saved + (right_k - t) * temp;
                saved = (t - left_k) * temp;
            }
            basis[d] = saved;
        }
        let mut wx = 0.0;
        let mut wy = 0.0;
        let mut wsum = 0.0;
        for r in 0..=p {
            let ci = (k + r).wrapping_sub(p);
            if ci < n_ctrl {
                let bw = basis[r] * w_use[ci];
                wx += bw * ctrl_use[ci][0];
                wy += bw * ctrl_use[ci][1];
                wsum += bw;
            }
        }
        if wsum.abs() < 1e-15 {
            out.push(ctrl_use[k.min(n_ctrl - 1)]);
        } else {
            out.push([wx / wsum, wy / wsum]);
        }
    }
    out
}

#[inline]
fn apply_ocs_mirror(pts: &mut Vec<[f64; 2]>, ez: f64) {
    if ez < 0.0 {
        for p in pts.iter_mut() {
            p[0] = -p[0];
        }
    }
}

fn entity_to_local_strokes(
    ent: &DxfEntity<'_>,
    tolerance: f64,
    text_counter: &mut usize,
) -> Vec<NativeStroke> {
    match ent.etype.as_str() {
        "TEXT" | "MTEXT" => {
            *text_counter += 1;
            Vec::new()
        }
        "LINE" => {
            let x0 = ent.first_f64(10, 0.0);
            let y0 = ent.first_f64(20, 0.0);
            let x1 = ent.first_f64(11, 0.0);
            let y1 = ent.first_f64(21, 0.0);
            vec![NativeStroke {
                pts: vec![[x0, y0], [x1, y1]],
                closed: false,
                role: ROLE_STRUCTURE,
            }]
        }
        "LWPOLYLINE" => {
            let flags = ent.first_i32(70, 0);
            let closed = (flags & 1) != 0;
            let ez = ent.first_f64(230, 1.0);
            let mut verts: Vec<(f64, f64, f64)> = Vec::new();
            let mut cur_x: Option<f64> = None;
            let mut cur_y = 0.0;
            let mut cur_b = 0.0;
            for p in &ent.pairs {
                if p.code == 10 {
                    if let Some(x) = cur_x {
                        verts.push((x, cur_y, cur_b));
                    }
                    cur_x = Some(to_f64(p.val, 0.0));
                    cur_y = 0.0;
                    cur_b = 0.0;
                } else if p.code == 20 && cur_x.is_some() {
                    cur_y = to_f64(p.val, 0.0);
                } else if p.code == 42 && cur_x.is_some() {
                    cur_b = to_f64(p.val, 0.0);
                }
            }
            if let Some(x) = cur_x {
                verts.push((x, cur_y, cur_b));
            }
            let mut pts = expand_poly_with_bulge(&verts, closed, tolerance);
            apply_ocs_mirror(&mut pts, ez);
            if pts.len() >= 2 {
                vec![NativeStroke {
                    pts,
                    closed,
                    role: ROLE_STRUCTURE,
                }]
            } else {
                Vec::new()
            }
        }
        "POLYLINE" => {
            let flags = ent.first_i32(70, 0);
            if (flags & (16 | 64)) != 0 {
                return Vec::new();
            }
            let closed = (flags & 1) != 0;
            let ez = ent.first_f64(230, 1.0);
            let mut verts = Vec::with_capacity(ent.sub_entities.len());
            for sub in &ent.sub_entities {
                let vflags = sub.first_i32(70, 0);
                if (vflags & 128) != 0 {
                    continue;
                }
                verts.push((
                    sub.first_f64(10, 0.0),
                    sub.first_f64(20, 0.0),
                    sub.first_f64(42, 0.0),
                ));
            }
            let mut pts = expand_poly_with_bulge(&verts, closed, tolerance);
            apply_ocs_mirror(&mut pts, ez);
            if pts.len() >= 2 {
                vec![NativeStroke {
                    pts,
                    closed,
                    role: ROLE_STRUCTURE,
                }]
            } else {
                Vec::new()
            }
        }
        "CIRCLE" => {
            let cx = ent.first_f64(10, 0.0);
            let cy = ent.first_f64(20, 0.0);
            let r = ent.first_f64(40, 0.0).abs();
            let ez = ent.first_f64(230, 1.0);
            if r <= 1e-9 {
                return Vec::new();
            }
            let steps = arc_segments_count(r, 2.0 * PI, tolerance).max(24);
            let mut pts = Vec::with_capacity(steps);
            for k in 0..steps {
                let ang = 2.0 * PI * (k as f64) / (steps as f64);
                let (sa, ca) = ang.sin_cos();
                pts.push([cx + r * ca, cy + r * sa]);
            }
            apply_ocs_mirror(&mut pts, ez);
            vec![NativeStroke {
                pts,
                closed: true,
                role: ROLE_STRUCTURE,
            }]
        }
        "ARC" => {
            let cx = ent.first_f64(10, 0.0);
            let cy = ent.first_f64(20, 0.0);
            let r = ent.first_f64(40, 0.0).abs();
            let a0 = ent.first_f64(50, 0.0);
            let mut a1 = ent.first_f64(51, 360.0);
            let ez = ent.first_f64(230, 1.0);
            if r <= 1e-9 {
                return Vec::new();
            }
            if a1 <= a0 {
                a1 += 360.0;
            }
            let sweep = (a1 - a0).to_radians();
            let start = a0.to_radians();
            let steps = arc_segments_count(r, sweep, tolerance);
            let mut pts = Vec::with_capacity(steps + 1);
            for k in 0..=steps {
                let ang = start + sweep * (k as f64) / (steps as f64);
                let (sa, ca) = ang.sin_cos();
                pts.push([cx + r * ca, cy + r * sa]);
            }
            apply_ocs_mirror(&mut pts, ez);
            vec![NativeStroke {
                pts,
                closed: false,
                role: ROLE_STRUCTURE,
            }]
        }
        "ELLIPSE" => {
            let cx = ent.first_f64(10, 0.0);
            let cy = ent.first_f64(20, 0.0);
            let mx = ent.first_f64(11, 1.0);
            let my = ent.first_f64(21, 0.0);
            let ratio = ent.first_f64(40, 1.0).abs();
            let u0 = ent.first_f64(41, 0.0);
            let mut u1 = ent.first_f64(42, 2.0 * PI);
            let ez = ent.first_f64(230, 1.0);
            let major = mx.hypot(my);
            if major <= 1e-9 {
                return Vec::new();
            }
            let minor = major * ratio;
            let vx = -my * ratio;
            let vy = mx * ratio;
            if u1 <= u0 {
                u1 += 2.0 * PI;
            }
            let sweep = u1 - u0;
            let full = (sweep - 2.0 * PI).abs() < 1e-4;
            let steps = arc_segments_count(major.max(minor), sweep, tolerance)
                .max(if full { 24 } else { 8 });
            let end_k = if full { steps } else { steps + 1 };
            let mut pts = Vec::with_capacity(end_k);
            for k in 0..end_k {
                let u = u0 + sweep * (k as f64) / (steps as f64);
                let (su, cu) = u.sin_cos();
                pts.push([cx + mx * cu + vx * su, cy + my * cu + vy * su]);
            }
            apply_ocs_mirror(&mut pts, ez);
            vec![NativeStroke {
                pts,
                closed: full,
                role: ROLE_STRUCTURE,
            }]
        }
        "SPLINE" => {
            let flags = ent.first_i32(70, 0);
            let closed = (flags & 1) != 0;
            let degree = ent.first_i32(71, 3).max(1) as usize;
            let mut knots = Vec::new();
            let mut weights = Vec::new();
            let mut ctrl_pts: Vec<[f64; 2]> = Vec::new();
            let mut fit_pts: Vec<[f64; 2]> = Vec::new();
            let mut cx: Option<f64> = None;
            let mut cy = 0.0;
            let mut fx: Option<f64> = None;
            let mut fy = 0.0;
            for p in &ent.pairs {
                match p.code {
                    40 => knots.push(to_f64(p.val, 0.0)),
                    41 => weights.push(to_f64(p.val, 1.0)),
                    10 => {
                        if let Some(x) = cx {
                            ctrl_pts.push([x, cy]);
                        }
                        cx = Some(to_f64(p.val, 0.0));
                        cy = 0.0;
                    }
                    20 if cx.is_some() => cy = to_f64(p.val, 0.0),
                    11 => {
                        if let Some(x) = fx {
                            fit_pts.push([x, fy]);
                        }
                        fx = Some(to_f64(p.val, 0.0));
                        fy = 0.0;
                    }
                    21 if fx.is_some() => fy = to_f64(p.val, 0.0),
                    _ => {}
                }
            }
            if let Some(x) = cx {
                ctrl_pts.push([x, cy]);
            }
            if let Some(x) = fx {
                fit_pts.push([x, fy]);
            }
            if ctrl_pts.len() >= 2 {
                let mut pts = eval_bspline(degree, &knots, &ctrl_pts, &weights, closed, tolerance);
                if closed && pts.len() >= 2 {
                    let f = pts[0];
                    let l = *pts.last().unwrap();
                    if (f[0] - l[0]).hypot(f[1] - l[1]) < 1e-6 {
                        pts.pop();
                    }
                }
                if pts.len() >= 2 {
                    vec![NativeStroke {
                        pts,
                        closed,
                        role: ROLE_STRUCTURE,
                    }]
                } else {
                    Vec::new()
                }
            } else if fit_pts.len() >= 2 {
                vec![NativeStroke {
                    pts: fit_pts,
                    closed,
                    role: ROLE_STRUCTURE,
                }]
            } else {
                Vec::new()
            }
        }
        "SOLID" | "TRACE" | "3DFACE" => {
            let mut corners: Vec<[f64; 2]> = Vec::with_capacity(4);
            for idx in 0..4 {
                if let (Some(xs), Some(ys)) = (ent.first(10 + idx), ent.first(20 + idx)) {
                    corners.push([to_f64(xs, 0.0), to_f64(ys, 0.0)]);
                }
            }
            if corners.len() < 3 {
                return Vec::new();
            }
            let poly = if corners.len() == 4 {
                let [p0, p1, p2, p3] = [corners[0], corners[1], corners[2], corners[3]];
                if p2 == p3 {
                    vec![p0, p1, p2]
                } else if ent.etype == "SOLID" || ent.etype == "TRACE" {
                    vec![p0, p1, p3, p2]
                } else {
                    vec![p0, p1, p2, p3]
                }
            } else {
                corners
            };
            vec![NativeStroke {
                pts: poly,
                closed: true,
                role: ROLE_STRUCTURE,
            }]
        }
        _ => Vec::new(),
    }
}

fn insert_matrix(ent: &DxfEntity<'_>, blk: &BlockDef<'_>, col: usize, row: usize) -> Mat6 {
    let ix = ent.first_f64(10, 0.0);
    let iy = ent.first_f64(20, 0.0);
    let sx = ent.first_f64(41, 1.0);
    let sy = ent.first_f64(42, 1.0);
    let ang = ent.first_f64(50, 0.0).to_radians();
    let col_sp = ent.first_f64(44, 0.0);
    let row_sp = ent.first_f64(45, 0.0);
    let ox = (col as f64) * col_sp;
    let oy = (row as f64) * row_sp;
    let (sin_a, cos_a) = ang.sin_cos();
    let tx = ix + ox * cos_a - oy * sin_a;
    let ty = iy + ox * sin_a + oy * cos_a;
    let a = sx * cos_a;
    let b = sx * sin_a;
    let c = -sy * sin_a;
    let d = sy * cos_a;
    let e = tx - a * blk.base_x - c * blk.base_y;
    let f = ty - b * blk.base_x - d * blk.base_y;
    [a, b, c, d, e, f]
}

fn select_active_entities<'a, 'b>(
    doc: &'a ParsedDxf<'b>,
    warnings: &mut Vec<String>,
) -> Vec<&'a DxfEntity<'b>> {
    let model_ents: Vec<&DxfEntity<'b>> = doc.entities.iter().filter(|e| e.space != 1).collect();
    if model_ents.iter().any(|e| is_drawable_type(&e.etype)) {
        return model_ents;
    }
    let paper_ents: Vec<&DxfEntity<'b>> = doc.entities.iter().filter(|e| e.space == 1).collect();
    if paper_ents.iter().any(|e| is_drawable_type(&e.etype)) {
        warnings.push("ModelSpace 中无几何实体，已回退导入 PaperSpace 内容".to_string());
        return paper_ents;
    }
    model_ents
}

#[allow(clippy::too_many_arguments)]
const MAX_DXF_STROKES: usize = 200_000;

#[inline]
fn finite_or_zero(v: f64) -> f64 {
    if v.is_finite() { v } else { 0.0 }
}

fn collect_entities_strokes<'a>(
    doc: &ParsedDxf<'a>,
    entities: &[&DxfEntity<'a>],
    mat: Mat6,
    tolerance: f64,
    want_layers: Option<&HashSet<String>>,
    parent_layer: Option<&str>,
    depth: usize,
    out: &mut Vec<NativeStroke>,
    seen_layers: &mut Vec<String>,
    seen_layer_keys: &mut HashSet<String>,
    warnings: &mut Vec<String>,
    text_counter: &mut usize,
    visiting: &mut HashSet<String>,
) {
    for &ent in entities {
        if out.len() >= MAX_DXF_STROKES {
            warnings.push("DXF 实体数量超过安全上限，已停止继续展开".to_string());
            break;
        }
        let layer_name = if ent.layer.is_empty() { "0" } else { ent.layer.as_str() };
        let eff_layer = match parent_layer {
            Some(pl) if layer_name == "0" => pl,
            _ => layer_name,
        };
        let eff_key = eff_layer.to_lowercase();

        if ent.etype == "INSERT" {
            if depth >= MAX_INSERT_DEPTH {
                warnings.push("DXF 块嵌套过深，已跳过部分 INSERT 引用".to_string());
                continue;
            }
            let bname = ent.first(2).unwrap_or("");
            if visiting.contains(bname) {
                warnings.push(format!("检测到 DXF 块循环引用：{bname}，已跳过"));
                continue;
            }
            let Some(blk) = doc.blocks.get(bname) else { continue };
            let mut cols = ent.first_i32(70, 1).max(1) as usize;
            let mut rows = ent.first_i32(71, 1).max(1) as usize;
            if cols.saturating_mul(rows) > 10_000 {
                cols = 1;
                rows = 1;
                warnings.push(format!("块 {bname} 阵列数量过大，已退化为单个实例"));
            }
            let blk_refs: Vec<&DxfEntity<'a>> = blk.entities.iter().collect();
            visiting.insert(bname.to_string());
            'array_loop: for r in 0..rows {
                for c in 0..cols {
                    if out.len() >= MAX_DXF_STROKES {
                        warnings.push("DXF 实体数量超过安全上限，已停止继续展开".to_string());
                        break 'array_loop;
                    }
                    let sub_mat = mat_compose(mat, insert_matrix(ent, blk, c, r));
                    collect_entities_strokes(
                        doc,
                        &blk_refs,
                        sub_mat,
                        tolerance,
                        want_layers,
                        Some(eff_layer),
                        depth + 1,
                        out,
                        seen_layers,
                        seen_layer_keys,
                        warnings,
                        text_counter,
                        visiting,
                    );
                }
            }
            visiting.remove(bname);
            continue;
        }

        if is_drawable_type(&ent.etype) && seen_layer_keys.insert(eff_key.clone()) {
            seen_layers.push(eff_layer.to_string());
        }

        if let Some(wl) = want_layers {
            if !wl.contains(&eff_key) {
                continue;
            }
        } else if let Some(linfo) = doc.layers_meta.get(&eff_key) {
            if linfo.frozen || linfo.off {
                continue;
            }
        }

        for s in entity_to_local_strokes(ent, tolerance, text_counter) {
            let pts: Vec<[f64; 2]> = s.pts.into_iter().map(|p| apply_mat(p, mat)).collect();
            if pts.len() >= 2 {
                out.push(NativeStroke {
                    pts,
                    closed: s.closed,
                    role: ROLE_STRUCTURE,
                });
            }
        }
    }
}

fn scan_layers<'a>(
    doc: &ParsedDxf<'a>,
    entities: &[&DxfEntity<'a>],
    parent_layer: Option<&str>,
    depth: usize,
    layers: &mut Vec<String>,
    seen: &mut HashSet<String>,
    drawable_count: &mut usize,
    visiting: &mut HashSet<String>,
) {
    for &ent in entities {
        if *drawable_count >= MAX_DXF_STROKES {
            break;
        }
        let layer_name = if ent.layer.is_empty() { "0" } else { ent.layer.as_str() };
        let eff = match parent_layer {
            Some(pl) if layer_name == "0" => pl,
            _ => layer_name,
        };
        if ent.etype == "INSERT" {
            if depth < MAX_INSERT_DEPTH {
                if let Some(bname) = ent.first(2) {
                    if !visiting.contains(bname) {
                        if let Some(blk) = doc.blocks.get(bname) {
                            let blk_refs: Vec<&DxfEntity<'a>> = blk.entities.iter().collect();
                            visiting.insert(bname.to_string());
                            scan_layers(doc, &blk_refs, Some(eff), depth + 1, layers, seen, drawable_count, visiting);
                            visiting.remove(bname);
                        }
                    }
                }
            }
            continue;
        }
        if is_drawable_type(&ent.etype) {
            *drawable_count += 1;
            let k = eff.to_lowercase();
            if seen.insert(k) {
                layers.push(eff.to_string());
            }
        }
    }
}

fn error_out(msg: &str) -> VecStrokeOut {
    let meta = format!("{{\"error\":{}}}", json_escape(msg));
    VecStrokeOut::from_strokes(&[], meta)
}

/// 探测 ASCII DXF 图层、单位与可绘制实体数量。
pub fn inspect_dxf_utf8(utf8_bytes: &[u8]) -> Option<VecStrokeOut> {
    let text = std::str::from_utf8(utf8_bytes).ok()?;
    let pairs = match tokenize_pairs(text) {
        Ok(p) => p,
        Err(e) => return Some(error_out(&e)),
    };
    if pairs.is_empty() {
        return Some(error_out("DXF 文件为空或格式无效"));
    }
    let doc = parse_dxf_pairs(&pairs);
    let mut warnings = Vec::new();
    let active = select_active_entities(&doc, &mut warnings);
    let mut layers = Vec::new();
    let mut seen = HashSet::new();
    let mut drawable_count = 0usize;
    let mut visiting = HashSet::new();
    scan_layers(&doc, &active, None, 0, &mut layers, &mut seen, &mut drawable_count, &mut visiting);

    let meta = format!(
        "{{\"layers\":{},\"unit_name\":{},\"unit_scale\":{:.15},\"entity_count\":{},\"warnings\":{}}}",
        json_str_array(&layers),
        json_escape(&doc.unit_name),
        finite_or_zero(doc.unit_scale),
        drawable_count,
        json_str_array(&warnings),
    );
    Some(VecStrokeOut::from_strokes(&[], meta))
}

/// 解析 ASCII DXF 为归一化（mm、左下角对齐原点）`VecStrokeOut`。
pub fn parse_dxf_utf8(
    utf8_bytes: &[u8],
    target_width_mm: f64,
    tolerance: f64,
    unit_override: &str,
    layers_filter_json: &[u8],
) -> Option<VecStrokeOut> {
    let text = std::str::from_utf8(utf8_bytes).ok()?;
    let pairs = match tokenize_pairs(text) {
        Ok(p) => p,
        Err(e) => return Some(error_out(&e)),
    };
    if pairs.is_empty() {
        return Some(error_out("DXF 文件为空或格式无效"));
    }
    let doc = parse_dxf_pairs(&pairs);
    let mut unit_name = doc.unit_name.clone();
    let mut scale_unit = doc.unit_scale;
    let uo = unit_override.trim();
    if !uo.is_empty() && uo != "auto" {
        let Some(su) = dxf_unit_to_mm(uo) else {
            return Some(error_out(&format!("不支持的 DXF 单位：{uo}")));
        };
        unit_name = uo.to_string();
        scale_unit = su;
    }

    // 解析以 `\n` 分隔的图层过滤列表（空则不过滤）
    let mut want_layers_set: Option<HashSet<String>> = None;
    if !layers_filter_json.is_empty() {
        let fstr = std::str::from_utf8(layers_filter_json).ok()?;
        let mut s = HashSet::new();
        for item in fstr.split('\n') {
            let trimmed = item.trim();
            if !trimmed.is_empty() {
                s.insert(trimmed.to_lowercase());
            }
        }
        if !s.is_empty() {
            want_layers_set = Some(s);
        }
    }

    let mut warnings = Vec::new();
    let active = select_active_entities(&doc, &mut warnings);
    let mut raw_strokes = Vec::new();
    let mut seen_layers = Vec::new();
    let mut seen_layer_keys = HashSet::new();
    let mut text_counter = 0usize;

    let tol_dxf = (tolerance / scale_unit.max(1e-6)).max(1e-4);
    let mut visiting = HashSet::new();
    collect_entities_strokes(
        &doc,
        &active,
        IDENTITY_MAT,
        tol_dxf,
        want_layers_set.as_ref(),
        None,
        0,
        &mut raw_strokes,
        &mut seen_layers,
        &mut seen_layer_keys,
        &mut warnings,
        &mut text_counter,
        &mut visiting,
    );
    if text_counter > 0 {
        warnings.push(format!(
            "DXF 包含 {text_counter} 个文字实体，当前仅导入几何线条；如需书写请在 CAD 中将文字分解为轮廓线后导入"
        ));
    }

    if raw_strokes.is_empty() {
        warnings.push("DXF 中未找到可绘制的几何实体".to_string());
        let meta = format!(
            "{{\"width\":0.0,\"height\":0.0,\"layers\":{},\"unit_name\":{},\"unit_scale\":{:.15},\"warnings\":{}}}",
            json_str_array(&seen_layers),
            json_escape(&unit_name),
            scale_unit,
            json_str_array(&warnings),
        );
        return Some(VecStrokeOut::from_strokes(&[], meta));
    }

    let box_dxf = BBox::from_strokes(&raw_strokes);
    let scale = if target_width_mm > 0.0 && box_dxf.width() > 1e-9 {
        target_width_mm / box_dxf.width()
    } else {
        scale_unit
    };

    let scaled: Vec<NativeStroke> = raw_strokes
        .into_iter()
        .map(|s| NativeStroke {
            pts: s
                .pts
                .into_iter()
                .map(|[x, y]| [(x - box_dxf.x0) * scale, (y - box_dxf.y0) * scale])
                .collect(),
            closed: s.closed,
            role: ROLE_STRUCTURE,
        })
        .collect();
    let nb = BBox::from_strokes(&scaled);
    let meta = format!(
        "{{\"width\":{:.9},\"height\":{:.9},\"layers\":{},\"unit_name\":{},\"unit_scale\":{:.15},\"warnings\":{}}}",
        finite_or_zero(nb.width()),
        finite_or_zero(nb.height()),
        json_str_array(&seen_layers),
        json_escape(&unit_name),
        finite_or_zero(scale_unit),
        json_str_array(&warnings),
    );
    Some(VecStrokeOut::from_strokes(&scaled, meta))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_dxf_parse_entities_and_layers() {
        let dxf = b"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n\
0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nLAYER\n0\nLAYER\n2\n0\n70\n0\n62\n7\n\
0\nLAYER\n2\nOFF\n70\n0\n62\n-1\n0\nENDTAB\n0\nENDSEC\n\
0\nSECTION\n2\nENTITIES\n\
0\nLINE\n8\n0\n10\n0\n20\n0\n11\n50\n21\n0\n\
0\nCIRCLE\n8\n0\n10\n25\n20\n25\n40\n10\n\
0\nLINE\n8\nOFF\n10\n0\n20\n0\n11\n500\n21\n500\n\
0\nENDSEC\n0\nEOF\n";
        let out = parse_dxf_utf8(dxf, 0.0, 0.1, "", b"").unwrap();
        assert_eq!(out.stroke_lens.len(), 2);
        let meta = std::str::from_utf8(&out.meta_json).unwrap();
        assert!(meta.contains("\"unit_name\":\"mm\""));
        assert!(meta.contains("\"width\":50."));
    }

    #[test]
    fn test_dxf_cr_only_line_endings() {
        let dxf = b"0\rSECTION\r2\rENTITIES\r0\rLINE\r8\r0\r10\r0\r20\r0\r11\r50\r21\r0\r0\rENDSEC\r0\rEOF\r";
        let out = parse_dxf_utf8(dxf, 0.0, 0.1, "", b"").unwrap();
        assert_eq!(out.stroke_lens.len(), 1);
    }
}
