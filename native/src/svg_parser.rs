//! 高速零依赖 SVG XML 解析器与路径离散模块。
//!
//! 坐标系与 `svgelements.SVG.parse` 完全对齐（96dpi px、Y 向下），
//! 遇到 `<style>` CSS 规则块或结构异常时返回 `None`，交由 Python 回退 `svgelements`。

use std::collections::{HashMap, HashSet};
use std::f64::consts::PI;

use crate::vec_common::{
    apply_mat, json_str_array, mat_compose, svg_arc_flatten, svg_bezier_flatten, Mat6, NativeStroke,
    VecStrokeOut, IDENTITY_MAT, ROLE_STRUCTURE,
};

const MAX_USE_DEPTH: usize = 16;
const MAX_SVG_STROKES: usize = 200_000;

/// `96dpi px` 与常用 SVG 长度单位换算系数。
#[inline]
fn unit_to_px(unit: &str) -> Option<f64> {
    match unit {
        "" | "px" => Some(1.0),
        "mm" => Some(96.0 / 25.4),
        "cm" => Some(96.0 / 2.54),
        "in" => Some(96.0),
        "pt" => Some(96.0 / 72.0),
        "pc" => Some(96.0 / 6.0),
        _ => None,
    }
}

fn parse_len(raw: &str, pct_ref: f64) -> Option<f64> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    if let Some(prefix) = s.strip_suffix('%') {
        if pct_ref <= 0.0 {
            // 无父级参考尺寸时百分比长度未知，返回 None 以便回退 viewBox
            return None;
        }
        let v: f64 = prefix.trim().parse().ok()?;
        return if v.is_finite() { Some(v * 0.01 * pct_ref) } else { None };
    }
    let bytes = s.as_bytes();
    let mut split = bytes.len();
    while split > 0 && bytes[split - 1].is_ascii_alphabetic() {
        split -= 1;
    }
    let num_str = s[..split].trim();
    let unit = s[split..].trim();
    let v: f64 = num_str.parse().ok()?;
    if !v.is_finite() {
        return None;
    }
    let scale = unit_to_px(unit)?;
    Some(v * scale)
}

fn decode_entities(raw: &str) -> String {
    if !raw.contains('&') {
        return raw.to_string();
    }
    let mut out = String::with_capacity(raw.len());
    let mut i = 0usize;
    let bytes = raw.as_bytes();
    while i < bytes.len() {
        if bytes[i] == b'&' {
            if let Some(rel_semi) = raw[i..].find(';') {
                let ent = &raw[i + 1..i + rel_semi];
                let decoded = match ent {
                    "amp" => Some('&'),
                    "lt" => Some('<'),
                    "gt" => Some('>'),
                    "quot" => Some('"'),
                    "apos" => Some('\''),
                    _ if ent.starts_with("#x") || ent.starts_with("#X") => {
                        u32::from_str_radix(&ent[2..], 16)
                            .ok()
                            .and_then(char::from_u32)
                    }
                    _ if ent.starts_with('#') => ent[1..]
                        .parse::<u32>()
                        .ok()
                        .and_then(char::from_u32),
                    _ => None,
                };
                if let Some(ch) = decoded {
                    out.push(ch);
                    i += rel_semi + 1;
                    continue;
                }
            }
        }
        let ch = raw[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn parse_float_list(raw: &str) -> Vec<f64> {
    let mut out = Vec::new();
    let b = raw.as_bytes();
    let n = b.len();
    let mut i = 0usize;
    while i < n {
        while i < n && (b[i].is_ascii_whitespace() || b[i] == b',') {
            i += 1;
        }
        if i >= n {
            break;
        }
        let start = i;
        if b[i] == b'+' || b[i] == b'-' {
            i += 1;
        }
        let mut seen_dot = false;
        while i < n {
            let c = b[i];
            if c.is_ascii_digit() {
                i += 1;
            } else if c == b'.' && !seen_dot {
                seen_dot = true;
                i += 1;
            } else if (c == b'e' || c == b'E')
                && i > start
                && i + 1 < n
                && (b[i + 1].is_ascii_digit() || b[i + 1] == b'+' || b[i + 1] == b'-')
            {
                i += 1;
                if i < n && (b[i] == b'+' || b[i] == b'-') {
                    i += 1;
                }
                while i < n && b[i].is_ascii_digit() {
                    i += 1;
                }
                break;
            } else {
                break;
            }
        }
        if i == start {
            break;
        }
        if let Ok(v) = raw[start..i].parse::<f64>() {
            if v.is_finite() {
                out.push(v);
            }
        }
    }
    out
}

fn parse_transform(raw: &str) -> Mat6 {
    let mut mat = IDENTITY_MAT;
    let s = raw.trim();
    let bytes = s.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        while i < bytes.len() && (bytes[i].is_ascii_whitespace() || bytes[i] == b',') {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        let name_start = i;
        while i < bytes.len() && bytes[i] != b'(' {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        let name = s[name_start..i].trim();
        i += 1; // '('
        let arg_start = i;
        while i < bytes.len() && bytes[i] != b')' {
            i += 1;
        }
        let args = parse_float_list(&s[arg_start..i]);
        if i < bytes.len() {
            i += 1;
        }
        let step: Mat6 = match name {
            "matrix" if args.len() >= 6 => [args[0], args[1], args[2], args[3], args[4], args[5]],
            "translate" if !args.is_empty() => {
                let tx = args[0];
                let ty = if args.len() >= 2 { args[1] } else { 0.0 };
                [1.0, 0.0, 0.0, 1.0, tx, ty]
            }
            "scale" if !args.is_empty() => {
                let sx = args[0];
                let sy = if args.len() >= 2 { args[1] } else { sx };
                [sx, 0.0, 0.0, sy, 0.0, 0.0]
            }
            "rotate" if !args.is_empty() => {
                let rad = args[0].to_radians();
                let (st, ct) = rad.sin_cos();
                if args.len() >= 3 {
                    let cx = args[1];
                    let cy = args[2];
                    let tx = cx - ct * cx + st * cy;
                    let ty = cy - st * cx - ct * cy;
                    [ct, st, -st, ct, tx, ty]
                } else {
                    [ct, st, -st, ct, 0.0, 0.0]
                }
            }
            "skewX" if !args.is_empty() => [1.0, 0.0, args[0].to_radians().tan(), 1.0, 0.0, 0.0],
            "skewY" if !args.is_empty() => [1.0, args[0].to_radians().tan(), 0.0, 1.0, 0.0, 0.0],
            _ => IDENTITY_MAT,
        };
        mat = mat_compose(mat, step);
    }
    mat
}

fn is_hidden_attrs(attrs: &HashMap<&str, String>) -> bool {
    if let Some(d) = attrs.get("display") {
        if d.trim().eq_ignore_ascii_case("none") {
            return true;
        }
    }
    if let Some(v) = attrs.get("visibility") {
        let vt = v.trim();
        if vt.eq_ignore_ascii_case("hidden") || vt.eq_ignore_ascii_case("collapse") {
            return true;
        }
    }
    if let Some(st) = attrs.get("style") {
        for decl in st.split(';') {
            if let Some((k, v)) = decl.split_once(':') {
                let kt = k.trim();
                let vt = v.trim();
                if kt.eq_ignore_ascii_case("display") && vt.eq_ignore_ascii_case("none") {
                    return true;
                }
                if kt.eq_ignore_ascii_case("visibility")
                    && (vt.eq_ignore_ascii_case("hidden") || vt.eq_ignore_ascii_case("collapse"))
                {
                    return true;
                }
            }
        }
    }
    false
}

/// 从 SVG `<path d="...">` 字符串提取所有子路径（与 `svg_import.py` 一致保持连续性）。
fn parse_path_d(d: &str, ctm: Mat6, samples: usize) -> Vec<NativeStroke> {
    struct PathScanner<'a> {
        raw: &'a str,
        b: &'a [u8],
        pos: usize,
    }
    impl<'a> PathScanner<'a> {
        fn skip_sep(&mut self) {
            while self.pos < self.b.len()
                && (self.b[self.pos].is_ascii_whitespace() || self.b[self.pos] == b',')
            {
                self.pos += 1;
            }
        }
        fn peek_is_cmd(&mut self) -> bool {
            self.skip_sep();
            self.pos < self.b.len() && self.b[self.pos].is_ascii_alphabetic()
        }
        fn next_cmd(&mut self) -> Option<u8> {
            self.skip_sep();
            if self.pos < self.b.len() && self.b[self.pos].is_ascii_alphabetic() {
                let ch = self.b[self.pos];
                self.pos += 1;
                Some(ch)
            } else {
                None
            }
        }
        fn has_num(&mut self) -> bool {
            self.skip_sep();
            if self.pos >= self.b.len() {
                return false;
            }
            let c = self.b[self.pos];
            c.is_ascii_digit() || c == b'+' || c == b'-' || c == b'.'
        }
        fn next_num(&mut self) -> Option<f64> {
            self.skip_sep();
            let start = self.pos;
            let n = self.b.len();
            if start >= n {
                return None;
            }
            if self.b[self.pos] == b'+' || self.b[self.pos] == b'-' {
                self.pos += 1;
            }
            let mut seen_dot = false;
            let mut digits = 0usize;
            while self.pos < n {
                let c = self.b[self.pos];
                if c.is_ascii_digit() {
                    digits += 1;
                    self.pos += 1;
                } else if c == b'.' && !seen_dot {
                    seen_dot = true;
                    self.pos += 1;
                } else if (c == b'e' || c == b'E') && digits > 0 {
                    let save = self.pos;
                    self.pos += 1;
                    if self.pos < n && (self.b[self.pos] == b'+' || self.b[self.pos] == b'-') {
                        self.pos += 1;
                    }
                    let exp_start = self.pos;
                    while self.pos < n && self.b[self.pos].is_ascii_digit() {
                        self.pos += 1;
                    }
                    if self.pos == exp_start {
                        self.pos = save;
                    }
                    break;
                } else {
                    break;
                }
            }
            if digits == 0 {
                self.pos = start;
                return None;
            }
            self.raw[start..self.pos].parse::<f64>().ok().filter(|v| v.is_finite())
        }
        fn next_flag(&mut self) -> Option<bool> {
            self.skip_sep();
            let c = *self.b.get(self.pos)?;
            if c == b'0' {
                self.pos += 1;
                Some(false)
            } else if c == b'1' {
                self.pos += 1;
                Some(true)
            } else {
                None
            }
        }
    }

    let mut out = Vec::new();
    let mut cur: Vec<[f64; 2]> = Vec::new();
    let mut cx = 0.0f64;
    let mut cy = 0.0f64;
    let mut sx = 0.0f64;
    let mut sy = 0.0f64;
    let mut prev_c2: Option<[f64; 2]> = None;
    let mut prev_qc: Option<[f64; 2]> = None;
    let mut last_cmd = 0u8;

    let flush_cur = |cur: &mut Vec<[f64; 2]>, closed: bool, out: &mut Vec<NativeStroke>| {
        if cur.len() >= 2 {
            let pts = cur.iter().map(|&p| apply_mat(p, ctm)).collect();
            out.push(NativeStroke {
                pts,
                closed,
                role: ROLE_STRUCTURE,
            });
        }
        cur.clear();
    };

    let mut sc = PathScanner {
        raw: d,
        b: d.as_bytes(),
        pos: 0,
    };

    let mut cmd = match sc.next_cmd() {
        Some(c) => c,
        None => return out,
    };

    loop {
        match cmd {
            b'Z' | b'z' => {
                if !cur.is_empty() {
                    if (cx - sx).hypot(cy - sy) > 1e-9 {
                        cur.push([sx, sy]);
                    }
                    flush_cur(&mut cur, true, &mut out);
                }
                cx = sx;
                cy = sy;
                prev_c2 = None;
                prev_qc = None;
                last_cmd = cmd;
            }
            b'M' | b'm' => {
                let rel = cmd == b'm';
                let mut first = true;
                while sc.has_num() {
                    let (Some(x), Some(y)) = (sc.next_num(), sc.next_num()) else { break };
                    let (nx, ny) = if rel { (cx + x, cy + y) } else { (x, y) };
                    if first {
                        flush_cur(&mut cur, false, &mut out);
                        cx = nx;
                        cy = ny;
                        sx = nx;
                        sy = ny;
                        cur.push([cx, cy]);
                        first = false;
                    } else {
                        if cur.is_empty() {
                            cur.push([cx, cy]);
                        }
                        cx = nx;
                        cy = ny;
                        cur.push([cx, cy]);
                    }
                }
                prev_c2 = None;
                prev_qc = None;
                last_cmd = cmd;
            }
            b'L' | b'l' => {
                let rel = cmd == b'l';
                while sc.has_num() {
                    let (Some(x), Some(y)) = (sc.next_num(), sc.next_num()) else { break };
                    if cur.is_empty() {
                        cur.push([cx, cy]);
                    }
                    cx = if rel { cx + x } else { x };
                    cy = if rel { cy + y } else { y };
                    cur.push([cx, cy]);
                }
                prev_c2 = None;
                prev_qc = None;
                last_cmd = cmd;
            }
            b'H' | b'h' => {
                let rel = cmd == b'h';
                while sc.has_num() {
                    let Some(x) = sc.next_num() else { break };
                    if cur.is_empty() {
                        cur.push([cx, cy]);
                    }
                    cx = if rel { cx + x } else { x };
                    cur.push([cx, cy]);
                }
                prev_c2 = None;
                prev_qc = None;
                last_cmd = cmd;
            }
            b'V' | b'v' => {
                let rel = cmd == b'v';
                while sc.has_num() {
                    let Some(y) = sc.next_num() else { break };
                    if cur.is_empty() {
                        cur.push([cx, cy]);
                    }
                    cy = if rel { cy + y } else { y };
                    cur.push([cx, cy]);
                }
                prev_c2 = None;
                prev_qc = None;
                last_cmd = cmd;
            }
            b'C' | b'c' => {
                let rel = cmd == b'c';
                while sc.has_num() {
                    let (Some(x1), Some(y1), Some(x2), Some(y2), Some(x), Some(y)) = (
                        sc.next_num(),
                        sc.next_num(),
                        sc.next_num(),
                        sc.next_num(),
                        sc.next_num(),
                        sc.next_num(),
                    ) else {
                        break;
                    };
                    if cur.is_empty() {
                        cur.push([cx, cy]);
                    }
                    let c1 = if rel { [cx + x1, cy + y1] } else { [x1, y1] };
                    let c2 = if rel { [cx + x2, cy + y2] } else { [x2, y2] };
                    let end = if rel { [cx + x, cy + y] } else { [x, y] };
                    cur.extend(svg_bezier_flatten([cx, cy], c1, Some(c2), end, samples));
                    cx = end[0];
                    cy = end[1];
                    prev_c2 = Some(c2);
                    prev_qc = None;
                }
                last_cmd = cmd;
            }
            b'S' | b's' => {
                let rel = cmd == b's';
                while sc.has_num() {
                    let (Some(x2), Some(y2), Some(x), Some(y)) =
                        (sc.next_num(), sc.next_num(), sc.next_num(), sc.next_num())
                    else {
                        break;
                    };
                    if cur.is_empty() {
                        cur.push([cx, cy]);
                    }
                    let c1 = match (last_cmd, prev_c2) {
                        (b'C' | b'c' | b'S' | b's', Some(p2)) => [2.0 * cx - p2[0], 2.0 * cy - p2[1]],
                        _ => [cx, cy],
                    };
                    let c2 = if rel { [cx + x2, cy + y2] } else { [x2, y2] };
                    let end = if rel { [cx + x, cy + y] } else { [x, y] };
                    cur.extend(svg_bezier_flatten([cx, cy], c1, Some(c2), end, samples));
                    cx = end[0];
                    cy = end[1];
                    prev_c2 = Some(c2);
                    prev_qc = None;
                    last_cmd = cmd;
                }
                last_cmd = cmd;
            }
            b'Q' | b'q' => {
                let rel = cmd == b'q';
                while sc.has_num() {
                    let (Some(x1), Some(y1), Some(x), Some(y)) =
                        (sc.next_num(), sc.next_num(), sc.next_num(), sc.next_num())
                    else {
                        break;
                    };
                    if cur.is_empty() {
                        cur.push([cx, cy]);
                    }
                    let c1 = if rel { [cx + x1, cy + y1] } else { [x1, y1] };
                    let end = if rel { [cx + x, cy + y] } else { [x, y] };
                    cur.extend(svg_bezier_flatten([cx, cy], c1, None, end, samples));
                    cx = end[0];
                    cy = end[1];
                    prev_qc = Some(c1);
                    prev_c2 = None;
                }
                last_cmd = cmd;
            }
            b'T' | b't' => {
                let rel = cmd == b't';
                while sc.has_num() {
                    let (Some(x), Some(y)) = (sc.next_num(), sc.next_num()) else { break };
                    if cur.is_empty() {
                        cur.push([cx, cy]);
                    }
                    let c1 = match (last_cmd, prev_qc) {
                        (b'Q' | b'q' | b'T' | b't', Some(pq)) => [2.0 * cx - pq[0], 2.0 * cy - pq[1]],
                        _ => [cx, cy],
                    };
                    let end = if rel { [cx + x, cy + y] } else { [x, y] };
                    cur.extend(svg_bezier_flatten([cx, cy], c1, None, end, samples));
                    cx = end[0];
                    cy = end[1];
                    prev_qc = Some(c1);
                    prev_c2 = None;
                    last_cmd = cmd;
                }
                last_cmd = cmd;
            }
            b'A' | b'a' => {
                let rel = cmd == b'a';
                while sc.has_num() {
                    let (
                        Some(rx),
                        Some(ry),
                        Some(phi),
                        Some(large_arc),
                        Some(sweep),
                        Some(x),
                        Some(y),
                    ) = (
                        sc.next_num(),
                        sc.next_num(),
                        sc.next_num(),
                        sc.next_flag(),
                        sc.next_flag(),
                        sc.next_num(),
                        sc.next_num(),
                    )
                    else {
                        break;
                    };
                    if cur.is_empty() {
                        cur.push([cx, cy]);
                    }
                    let (nx, ny) = if rel { (cx + x, cy + y) } else { (x, y) };
                    cur.extend(svg_arc_flatten(cx, cy, rx, ry, phi, large_arc, sweep, nx, ny));
                    cx = nx;
                    cy = ny;
                    prev_c2 = None;
                    prev_qc = None;
                }
                last_cmd = cmd;
            }
            _ => {}
        }

        if sc.peek_is_cmd() {
            cmd = match sc.next_cmd() {
                Some(c) => c,
                None => break,
            };
        } else {
            break;
        }
    }

    flush_cur(&mut cur, false, &mut out);
    out
}

fn emit_rect(attrs: &HashMap<&str, String>, ctm: Mat6, vp_w: f64, vp_h: f64, out: &mut Vec<NativeStroke>) {
    let x = attrs.get("x").and_then(|s| parse_len(s, vp_w)).unwrap_or(0.0);
    let y = attrs.get("y").and_then(|s| parse_len(s, vp_h)).unwrap_or(0.0);
    let w = attrs.get("width").and_then(|s| parse_len(s, vp_w)).unwrap_or(0.0);
    let h = attrs.get("height").and_then(|s| parse_len(s, vp_h)).unwrap_or(0.0);
    if w <= 0.0 || h <= 0.0 {
        return;
    }
    let rx_raw = attrs.get("rx").and_then(|s| parse_len(s, vp_w));
    let ry_raw = attrs.get("ry").and_then(|s| parse_len(s, vp_h));
    let (mut rx, mut ry) = match (rx_raw, ry_raw) {
        (Some(a), Some(b)) => (a, b),
        (Some(a), None) => (a, a),
        (None, Some(b)) => (b, b),
        (None, None) => (0.0, 0.0),
    };
    rx = rx.clamp(0.0, w * 0.5);
    ry = ry.clamp(0.0, h * 0.5);
    if rx < 1e-6 || ry < 1e-6 {
        let pts = vec![
            apply_mat([x, y], ctm),
            apply_mat([x + w, y], ctm),
            apply_mat([x + w, y + h], ctm),
            apply_mat([x, y + h], ctm),
        ];
        out.push(NativeStroke {
            pts,
            closed: true,
            role: ROLE_STRUCTURE,
        });
        return;
    }
    let mut pts = Vec::new();
    pts.push(apply_mat([x + rx, y], ctm));
    pts.push(apply_mat([x + w - rx, y], ctm));
    for p in svg_arc_flatten(x + w - rx, y, rx, ry, 0.0, false, true, x + w, y + ry) {
        pts.push(apply_mat(p, ctm));
    }
    pts.push(apply_mat([x + w, y + h - ry], ctm));
    for p in svg_arc_flatten(x + w, y + h - ry, rx, ry, 0.0, false, true, x + w - rx, y + h) {
        pts.push(apply_mat(p, ctm));
    }
    pts.push(apply_mat([x + rx, y + h], ctm));
    for p in svg_arc_flatten(x + rx, y + h, rx, ry, 0.0, false, true, x, y + h - ry) {
        pts.push(apply_mat(p, ctm));
    }
    pts.push(apply_mat([x, y + ry], ctm));
    for p in svg_arc_flatten(x, y + ry, rx, ry, 0.0, false, true, x + rx, y) {
        pts.push(apply_mat(p, ctm));
    }
    if pts.len() >= 3 {
        pts.pop();
        out.push(NativeStroke {
            pts,
            closed: true,
            role: ROLE_STRUCTURE,
        });
    }
}

fn emit_circle(attrs: &HashMap<&str, String>, ctm: Mat6, vp_w: f64, vp_h: f64, out: &mut Vec<NativeStroke>) {
    let cx = attrs.get("cx").and_then(|s| parse_len(s, vp_w)).unwrap_or(0.0);
    let cy = attrs.get("cy").and_then(|s| parse_len(s, vp_h)).unwrap_or(0.0);
    let vp_diag = (vp_w * vp_w + vp_h * vp_h).sqrt() * std::f64::consts::FRAC_1_SQRT_2;
    let r = attrs.get("r").and_then(|s| parse_len(s, vp_diag)).unwrap_or(0.0);
    if r <= 1e-9 {
        return;
    }
    let n = 64usize;
    let mut pts = Vec::with_capacity(n);
    for i in 0..n {
        let ang = 2.0 * PI * (i as f64) / (n as f64);
        let (sa, ca) = ang.sin_cos();
        pts.push(apply_mat([cx + r * ca, cy + r * sa], ctm));
    }
    out.push(NativeStroke {
        pts,
        closed: true,
        role: ROLE_STRUCTURE,
    });
}

fn emit_ellipse(attrs: &HashMap<&str, String>, ctm: Mat6, vp_w: f64, vp_h: f64, out: &mut Vec<NativeStroke>) {
    let cx = attrs.get("cx").and_then(|s| parse_len(s, vp_w)).unwrap_or(0.0);
    let cy = attrs.get("cy").and_then(|s| parse_len(s, vp_h)).unwrap_or(0.0);
    let rx = attrs.get("rx").and_then(|s| parse_len(s, vp_w)).unwrap_or(0.0);
    let ry = attrs.get("ry").and_then(|s| parse_len(s, vp_h)).unwrap_or(0.0);
    if rx <= 1e-9 || ry <= 1e-9 {
        return;
    }
    let n = 64usize;
    let mut pts = Vec::with_capacity(n);
    for i in 0..n {
        let ang = 2.0 * PI * (i as f64) / (n as f64);
        let (sa, ca) = ang.sin_cos();
        pts.push(apply_mat([cx + rx * ca, cy + ry * sa], ctm));
    }
    out.push(NativeStroke {
        pts,
        closed: true,
        role: ROLE_STRUCTURE,
    });
}

fn emit_line(attrs: &HashMap<&str, String>, ctm: Mat6, vp_w: f64, vp_h: f64, out: &mut Vec<NativeStroke>) {
    let x1 = attrs.get("x1").and_then(|s| parse_len(s, vp_w)).unwrap_or(0.0);
    let y1 = attrs.get("y1").and_then(|s| parse_len(s, vp_h)).unwrap_or(0.0);
    let x2 = attrs.get("x2").and_then(|s| parse_len(s, vp_w)).unwrap_or(0.0);
    let y2 = attrs.get("y2").and_then(|s| parse_len(s, vp_h)).unwrap_or(0.0);
    out.push(NativeStroke {
        pts: vec![apply_mat([x1, y1], ctm), apply_mat([x2, y2], ctm)],
        closed: false,
        role: ROLE_STRUCTURE,
    });
}

fn emit_poly(attrs: &HashMap<&str, String>, closed: bool, ctm: Mat6, out: &mut Vec<NativeStroke>) {
    let Some(raw) = attrs.get("points") else { return };
    let vals = parse_float_list(raw);
    if vals.len() < 4 {
        return;
    }
    let mut pts = Vec::with_capacity(vals.len() / 2);
    for pair in vals.chunks_exact(2) {
        pts.push(apply_mat([pair[0], pair[1]], ctm));
    }
    if pts.len() >= 2 {
        out.push(NativeStroke {
            pts,
            closed,
            role: ROLE_STRUCTURE,
        });
    }
}

/// 解析 `<tag attr="val" ...>` 属性表（从 tag 名之后到 `>` 或 `/>`）。
fn parse_tag_attrs(body: &str) -> Option<(&str, HashMap<&str, String>, bool)> {
    let s = body.trim();
    if s.is_empty() {
        return None;
    }
    let self_close = s.ends_with('/');
    let s = if self_close { s[..s.len() - 1].trim_end() } else { s };
    let mut name_end = 0usize;
    let bytes = s.as_bytes();
    while name_end < bytes.len() && !bytes[name_end].is_ascii_whitespace() {
        name_end += 1;
    }
    let tag_full = &s[..name_end];
    let tag = tag_full.rsplit(':').next().unwrap_or(tag_full);
    let mut attrs = HashMap::new();
    let mut i = name_end;
    while i < bytes.len() {
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        let k_start = i;
        while i < bytes.len() && bytes[i] != b'=' && !bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let key = &s[k_start..i];
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || bytes[i] != b'=' {
            continue;
        }
        i += 1;
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        let quote = bytes[i];
        let val = if quote == b'"' || quote == b'\'' {
            i += 1;
            let v_start = i;
            while i < bytes.len() && bytes[i] != quote {
                i += 1;
            }
            let v = &s[v_start..i];
            if i < bytes.len() {
                i += 1;
            }
            decode_entities(v)
        } else {
            let v_start = i;
            while i < bytes.len() && !bytes[i].is_ascii_whitespace() {
                i += 1;
            }
            decode_entities(&s[v_start..i])
        };
        attrs.insert(key, val);
    }
    Some((tag, attrs, self_close))
}

fn compute_svg_viewport_mat_with_override(
    attrs: &HashMap<&str, String>,
    override_w: Option<f64>,
    override_h: Option<f64>,
) -> (Mat6, f64, f64) {
    let w_px = override_w.or_else(|| attrs.get("width").and_then(|s| parse_len(s, 0.0)));
    let h_px = override_h.or_else(|| attrs.get("height").and_then(|s| parse_len(s, 0.0)));
    let vb = attrs.get("viewBox").or_else(|| attrs.get("viewbox")).map(|s| parse_float_list(s));

    if let Some(ref v) = vb {
        if v.len() >= 4 && v[2] > 0.0 && v[3] > 0.0 {
            let (vx, vy, vw, vh) = (v[0], v[1], v[2], v[3]);
            let target_w = match (w_px, h_px) {
                (Some(w), _) => w,
                (None, Some(h)) => h * (vw / vh),
                (None, None) => vw,
            };
            let target_h = match (w_px, h_px) {
                (_, Some(h)) => h,
                (Some(w), None) => w * (vh / vw),
                (None, None) => vh,
            };

            let par = attrs
                .get("preserveAspectRatio")
                .map(|s| s.trim())
                .unwrap_or("xMidYMid meet");
            if par.eq_ignore_ascii_case("none") {
                let sx = target_w / vw;
                let sy = target_h / vh;
                return ([sx, 0.0, 0.0, sy, -sx * vx, -sy * vy], vw, vh);
            }
            let mut align = "xMidYMid";
            let mut meet_slice = "meet";
            for tok in par.split_whitespace() {
                if tok.eq_ignore_ascii_case("meet") || tok.eq_ignore_ascii_case("slice") {
                    meet_slice = tok;
                } else if !tok.eq_ignore_ascii_case("defer") {
                    align = tok;
                }
            }
            let sx0 = target_w / vw;
            let sy0 = target_h / vh;
            let s = if meet_slice.eq_ignore_ascii_case("slice") {
                sx0.max(sy0)
            } else {
                sx0.min(sy0)
            };
            let extra_x = target_w - vw * s;
            let extra_y = target_h - vh * s;
            let ox = if align.starts_with("xMin") {
                0.0
            } else if align.starts_with("xMax") {
                extra_x
            } else {
                extra_x * 0.5
            };
            let oy = if align.ends_with("YMin") {
                0.0
            } else if align.ends_with("YMax") {
                extra_y
            } else {
                extra_y * 0.5
            };
            return ([s, 0.0, 0.0, s, ox - s * vx, oy - s * vy], vw, vh);
        }
    }

    (IDENTITY_MAT, w_px.unwrap_or(0.0), h_px.unwrap_or(0.0))
}

#[inline]
fn compute_svg_viewport_mat(attrs: &HashMap<&str, String>) -> (Mat6, f64, f64) {
    compute_svg_viewport_mat_with_override(attrs, None, None)
}

#[inline]
fn is_skip_container(tag: &str) -> bool {
    matches!(
        tag,
        "defs" | "clipPath" | "mask" | "pattern" | "symbol" | "marker"
    )
}

#[derive(Clone, Copy)]
struct StackFrame<'a> {
    tag: &'a str,
    mat: Mat6,
    hidden: bool,
    skipped_container: bool,
    vp_w: f64,
    vp_h: f64,
}

fn find_tag_end(text: &str, mut pos: usize) -> Option<usize> {
    let b = text.as_bytes();
    let mut quote = 0u8;
    while pos < b.len() {
        let ch = b[pos];
        if quote != 0 {
            if ch == quote {
                quote = 0;
            }
        } else if ch == b'"' || ch == b'\'' {
            quote = ch;
        } else if ch == b'>' {
            return Some(pos);
        }
        pos += 1;
    }
    None
}

/// 匹配并提取 `<defs>` 等内某子元素到其闭标签的完整 XML 切片（用于 `<use>` 展开）。
fn collect_xml_subtree_end(text: &str, open_tag: &str, after_open_pos: usize, self_close: bool) -> Option<usize> {
    if self_close {
        return Some(after_open_pos);
    }
    let mut depth = 1usize;
    let mut pos = after_open_pos;
    let b = text.as_bytes();
    while pos < b.len() {
        let Some(rel_lt) = text[pos..].find('<') else { return None };
        pos += rel_lt;
        if text[pos..].starts_with("<!--") {
            let end_c = text[pos..].find("-->")?;
            pos += end_c + 3;
            continue;
        }
        if text[pos..].starts_with("<![CDATA[") {
            let end_c = text[pos..].find("]]>")?;
            pos += end_c + 3;
            continue;
        }
        let gt = find_tag_end(text, pos + 1)?;
        let inner = text[pos + 1..gt].trim();
        if let Some(close_name) = inner.strip_prefix('/') {
            let name = close_name.trim().rsplit(':').next().unwrap_or(close_name.trim());
            if name == open_tag {
                depth -= 1;
                if depth == 0 {
                    return Some(gt + 1);
                }
            }
        } else if !inner.starts_with('?') && !inner.starts_with('!') && !inner.ends_with('/') {
            let name = inner.split_whitespace().next().unwrap_or("");
            let short = name.rsplit(':').next().unwrap_or(name);
            if short == open_tag {
                depth += 1;
            }
        }
        pos = gt + 1;
    }
    None
}

/// 预扫描文档内所有带非空 `id` 的元素子树（涵盖正文元素、后置 `<defs>` 与 `<symbol>`）。
fn collect_id_subtrees<'a>(xml: &'a str) -> Option<HashMap<String, &'a str>> {
    let mut defs_by_id: HashMap<String, &'a str> = HashMap::new();
    let mut pos = 0usize;
    let n = xml.len();
    while pos < n {
        let Some(rel_lt) = xml[pos..].find('<') else { break };
        pos += rel_lt;
        if xml[pos..].starts_with("<!--") {
            let end_c = xml[pos..].find("-->")?;
            pos += end_c + 3;
            continue;
        }
        if xml[pos..].starts_with("<![CDATA[") {
            let end_c = xml[pos..].find("]]>")?;
            pos += end_c + 3;
            continue;
        }
        if xml[pos..].starts_with("<?") {
            let end_p = xml[pos..].find("?>")?;
            pos += end_p + 2;
            continue;
        }
        if xml[pos..].starts_with("<!") {
            let gt = find_tag_end(xml, pos + 2)?;
            pos = gt + 1;
            continue;
        }
        let gt = find_tag_end(xml, pos + 1)?;
        let raw_inner = &xml[pos + 1..gt];
        let trimmed = raw_inner.trim();
        if trimmed.starts_with('/') {
            pos = gt + 1;
            continue;
        }
        let (tag, attrs, self_close) = parse_tag_attrs(raw_inner)?;
        if let Some(id_val) = attrs.get("id") {
            if !id_val.is_empty() && tag != "svg" && tag != "defs" {
                if let Some(end_sub) = collect_xml_subtree_end(xml, tag, gt + 1, self_close) {
                    defs_by_id.insert(id_val.clone(), &xml[pos..end_sub]);
                }
            }
        }
        pos = gt + 1;
    }
    Some(defs_by_id)
}

fn render_svg_fragment<'a>(
    xml: &'a str,
    init_mat: Mat6,
    init_vp_w: f64,
    init_vp_h: f64,
    defs_by_id: &HashMap<String, &'a str>,
    out: &mut Vec<NativeStroke>,
    use_depth: usize,
    use_root_size: Option<(Option<f64>, Option<f64>)>,
    visiting: &mut HashSet<String>,
) -> Option<()> {
    let mut stack: Vec<StackFrame<'a>> = vec![StackFrame {
        tag: "",
        mat: init_mat,
        hidden: false,
        skipped_container: false,
        vp_w: init_vp_w,
        vp_h: init_vp_h,
    }];
    let mut skip_depth = 0usize;
    let mut hidden_depth = 0usize;
    let mut is_first_el = true;

    let mut pos = 0usize;
    let n = xml.len();
    while pos < n {
        let Some(rel_lt) = xml[pos..].find('<') else { break };
        pos += rel_lt;
        if xml[pos..].starts_with("<!--") {
            let end_c = xml[pos..].find("-->")?;
            pos += end_c + 3;
            continue;
        }
        if xml[pos..].starts_with("<![CDATA[") {
            let end_c = xml[pos..].find("]]>")?;
            pos += end_c + 3;
            continue;
        }
        if xml[pos..].starts_with("<?") {
            let end_p = xml[pos..].find("?>")?;
            pos += end_p + 2;
            continue;
        }
        if xml[pos..].starts_with("<!") {
            let gt = find_tag_end(xml, pos + 2)?;
            pos = gt + 1;
            continue;
        }

        let gt = find_tag_end(xml, pos + 1)?;
        let raw_inner = &xml[pos + 1..gt];
        let trimmed = raw_inner.trim();

        if let Some(close_name) = trimmed.strip_prefix('/') {
            let cname = close_name.trim();
            let short = cname.rsplit(':').next().unwrap_or(cname);
            if stack.len() > 1 && stack.last().unwrap().tag == short {
                let top = stack.pop().unwrap();
                if top.skipped_container {
                    skip_depth = skip_depth.saturating_sub(1);
                }
                if top.hidden {
                    hidden_depth = hidden_depth.saturating_sub(1);
                }
            }
            pos = gt + 1;
            continue;
        }

        let (tag, attrs, self_close) = parse_tag_attrs(raw_inner)?;

        // 遇到非空 CSS <style> 规则（含 `{`）时回退 svgelements
        if tag.eq_ignore_ascii_case("style") {
            if !self_close {
                let end_style = collect_xml_subtree_end(xml, tag, gt + 1, false)?;
                let body = &xml[gt + 1..end_style];
                if body.contains('{') {
                    return None;
                }
                pos = end_style;
                continue;
            }
            pos = gt + 1;
            continue;
        }

        let is_use_symbol = use_root_size.is_some() && is_first_el && tag == "symbol";
        is_first_el = false;

        let parent = *stack.last().unwrap();
        let mut local_mat = parent.mat;
        let mut vp_w = parent.vp_w;
        let mut vp_h = parent.vp_h;

        if tag == "svg" {
            let (vp_mat, new_w, new_h) = compute_svg_viewport_mat(&attrs);
            let ox = attrs.get("x").and_then(|s| parse_len(s, parent.vp_w)).unwrap_or(0.0);
            let oy = attrs.get("y").and_then(|s| parse_len(s, parent.vp_h)).unwrap_or(0.0);
            if ox != 0.0 || oy != 0.0 {
                local_mat = mat_compose(local_mat, [1.0, 0.0, 0.0, 1.0, ox, oy]);
            }
            if let Some(tr_str) = attrs.get("transform") {
                local_mat = mat_compose(local_mat, parse_transform(tr_str));
            }
            local_mat = mat_compose(local_mat, vp_mat);
            if new_w > 0.0 {
                vp_w = new_w;
            }
            if new_h > 0.0 {
                vp_h = new_h;
            }
        } else if is_use_symbol {
            let (uw, uh) = use_root_size.unwrap();
            let (vp_mat, new_w, new_h) = compute_svg_viewport_mat_with_override(&attrs, uw, uh);
            if let Some(tr_str) = attrs.get("transform") {
                local_mat = mat_compose(local_mat, parse_transform(tr_str));
            }
            local_mat = mat_compose(local_mat, vp_mat);
            if new_w > 0.0 {
                vp_w = new_w;
            }
            if new_h > 0.0 {
                vp_h = new_h;
            }
        } else if let Some(tr_str) = attrs.get("transform") {
            local_mat = mat_compose(local_mat, parse_transform(tr_str));
        }

        let is_skip = if is_use_symbol { false } else { is_skip_container(tag) };
        let is_hid = is_hidden_attrs(&attrs);

        if skip_depth == 0 && hidden_depth == 0 && !is_skip && !is_hid {
            if out.len() >= MAX_SVG_STROKES {
                return None;
            }
            match tag {
                "path" => {
                    if let Some(d_str) = attrs.get("d") {
                        out.extend(parse_path_d(d_str, local_mat, 32));
                    }
                }
                "rect" => emit_rect(&attrs, local_mat, vp_w, vp_h, out),
                "circle" => emit_circle(&attrs, local_mat, vp_w, vp_h, out),
                "ellipse" => emit_ellipse(&attrs, local_mat, vp_w, vp_h, out),
                "line" => emit_line(&attrs, local_mat, vp_w, vp_h, out),
                "polyline" => emit_poly(&attrs, false, local_mat, out),
                "polygon" => emit_poly(&attrs, true, local_mat, out),
                "use" => {
                    if use_depth < MAX_USE_DEPTH {
                        let href = attrs
                            .get("href")
                            .or_else(|| attrs.get("xlink:href"))
                            .map(|s| s.trim());
                        if let Some(h) = href {
                            if !h.is_empty() {
                                let Some(target_id) = h.strip_prefix('#') else {
                                    return None;
                                };
                                let Some(&frag) = defs_by_id.get(target_id) else {
                                    return None;
                                };
                                let ux = attrs.get("x").and_then(|s| parse_len(s, vp_w)).unwrap_or(0.0);
                                let uy = attrs.get("y").and_then(|s| parse_len(s, vp_h)).unwrap_or(0.0);
                                let uw = attrs.get("width").and_then(|s| parse_len(s, vp_w));
                                let uh = attrs.get("height").and_then(|s| parse_len(s, vp_h));
                                let use_mat = if ux != 0.0 || uy != 0.0 {
                                    mat_compose(local_mat, [1.0, 0.0, 0.0, 1.0, ux, uy])
                                } else {
                                    local_mat
                                };
                                if visiting.contains(target_id) {
                                    pos = gt + 1;
                                    continue;
                                }
                                visiting.insert(target_id.to_string());
                                let r = render_svg_fragment(
                                    frag,
                                    use_mat,
                                    vp_w,
                                    vp_h,
                                    defs_by_id,
                                    out,
                                    use_depth + 1,
                                    Some((uw, uh)),
                                    visiting,
                                );
                                visiting.remove(target_id);
                                r?;
                            }
                        }
                    }
                }
                _ => {}
            }
        }

        if !self_close {
            if is_skip {
                skip_depth += 1;
            }
            if is_hid {
                hidden_depth += 1;
            }
            stack.push(StackFrame {
                tag,
                mat: local_mat,
                hidden: is_hid,
                skipped_container: is_skip,
                vp_w,
                vp_h,
            });
        }
        pos = gt + 1;
    }

    Some(())
}

/// 解析 SVG 字节流，返回与 `svg_import.parse_svg_geometry` 相同用户坐标系的 `VecStrokeOut`。
pub fn parse_svg_bytes(raw_bytes: &[u8], _tolerance: f64) -> Option<VecStrokeOut> {
    let text_owned = String::from_utf8_lossy(raw_bytes);
    let text = text_owned.strip_prefix('\u{feff}').unwrap_or(&text_owned);
    if !text.contains("<svg") && !text.contains(":svg") {
        return None;
    }

    let defs_by_id = if text.contains("<use") || text.contains(":use") {
        collect_id_subtrees(text)?
    } else {
        HashMap::new()
    };
    let mut out: Vec<NativeStroke> = Vec::new();
    let mut visiting: HashSet<String> = HashSet::new();
    render_svg_fragment(
        text,
        IDENTITY_MAT,
        0.0,
        0.0,
        &defs_by_id,
        &mut out,
        0,
        None,
        &mut visiting,
    )?;

    let meta = format!("{{\"warnings\":{}}}", json_str_array(&[]));
    Some(VecStrokeOut::from_strokes(&out, meta))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_svg_parse_path_shapes_and_defs_use() {
        let svg = br##"<?xml version="1.0" encoding="utf-8"?>
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="100mm" height="100mm" viewBox="0 0 100 100">
  <defs>
    <g id="sym1"><path d="M 0 0 L 10 0"/></g>
  </defs>
  <path d="M 0 50 Q 25 0 50 50 T 100 50"/>
  <rect x="10" y="10" width="20" height="15"/>
  <circle cx="50" cy="50" r="10"/>
  <use xlink:href="#sym1" x="5" y="5"/>
  <g display="none"><line x1="0" y1="0" x2="99" y2="99"/></g>
</svg>"##;
        let out = parse_svg_bytes(svg, 0.1).unwrap();
        // path(1) + rect(1) + circle(1) + use(1) = 4, display=none 被跳过
        assert_eq!(out.stroke_lens.len(), 4);
    }

    #[test]
    fn test_svg_compact_arc_flags_and_style_fallback() {
        let svg = br#"<svg xmlns="http://www.w3.org/2000/svg" width="50mm" height="50mm"><path d="M10 10A10 10 0 0120 20"/></svg>"#;
        let out = parse_svg_bytes(svg, 0.1).unwrap();
        assert_eq!(out.stroke_lens.len(), 1);
        assert!(out.stroke_lens[0] >= 12);

        let css_svg = br#"<svg xmlns="http://www.w3.org/2000/svg"><style>.a{fill:none}</style><rect class="a" width="10" height="10"/></svg>"#;
        assert!(parse_svg_bytes(css_svg, 0.1).is_none());
    }

    #[test]
    fn test_svg_use_body_late_defs_symbol_and_missing_fallback() {
        let body_use = br##"<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">
            <rect id="r1" x="0" y="0" width="20" height="20"/>
            <use href="#r1" x="40" y="0"/>
        </svg>"##;
        assert_eq!(parse_svg_bytes(body_use, 0.1).unwrap().stroke_lens.len(), 2);

        let late_defs = br##"<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">
            <use href="#late" x="10" y="10"/>
            <defs><rect id="late" x="0" y="0" width="20" height="20"/></defs>
        </svg>"##;
        assert_eq!(parse_svg_bytes(late_defs, 0.1).unwrap().stroke_lens.len(), 1);

        let sym_svg = br##"<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">
            <defs><symbol id="sym" viewBox="0 0 10 10"><rect x="0" y="0" width="10" height="10"/></symbol></defs>
            <use href="#sym" x="10" y="10" width="50" height="50"/>
        </svg>"##;
        let sym_out = parse_svg_bytes(sym_svg, 0.1).unwrap();
        assert_eq!(sym_out.stroke_lens.len(), 1);
        // 缩放倍数 50/10 = 5，50mm/100 * 100px = ... 矩形宽应为 50 * (96/25.4) px 左右
        let w = sym_out.points_xy.iter().step_by(2).copied().fold(f64::INFINITY, f64::min);
        let mx = sym_out.points_xy.iter().step_by(2).copied().fold(f64::NEG_INFINITY, f64::max);
        assert!(mx - w > 150.0);

        let missing_ref = br##"<svg xmlns="http://www.w3.org/2000/svg"><use href="#nope"/></svg>"##;
        assert!(parse_svg_bytes(missing_ref, 0.1).is_none());
    }
}
