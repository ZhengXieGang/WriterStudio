//! 高速 PDF 内容流解释器（零拷贝字节分词 + XObject 递归 + 归一化 + 矢量优化）。

use std::collections::HashMap;

use crate::vec_common::{
    apply_mat, optimize_pdf_strokes_native, pdf_cubic_bezier_flatten, pdf_mat_mul, BBox, Mat6,
    NativeStroke, VecStrokeOut, IDENTITY_MAT, ROLE_STRUCTURE,
};

const MAX_XOBJ_DEPTH: usize = 16;
const PT_TO_MM: f64 = 25.4 / 72.0;

struct XObjDef<'a> {
    matrix: Mat6,
    stream: &'a [u8],
    has_own_map: bool,
    map: HashMap<&'a [u8], usize>,
}

struct XObjTable<'a> {
    root_map: HashMap<&'a [u8], usize>,
    defs: Vec<XObjDef<'a>>,
}

struct BlobReader<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> BlobReader<'a> {
    fn new(buf: &'a [u8]) -> Self {
        Self { buf, pos: 0 }
    }

    fn read_u8(&mut self) -> Option<u8> {
        let v = *self.buf.get(self.pos)?;
        self.pos += 1;
        Some(v)
    }

    fn read_u32(&mut self) -> Option<u32> {
        let end = self.pos.checked_add(4)?;
        let slice = self.buf.get(self.pos..end)?;
        self.pos = end;
        Some(u32::from_le_bytes(slice.try_into().ok()?))
    }

    fn read_f64(&mut self) -> Option<f64> {
        let end = self.pos.checked_add(8)?;
        let slice = self.buf.get(self.pos..end)?;
        self.pos = end;
        Some(f64::from_le_bytes(slice.try_into().ok()?))
    }

    fn read_bytes(&mut self, len: usize) -> Option<&'a [u8]> {
        let end = self.pos.checked_add(len)?;
        let slice = self.buf.get(self.pos..end)?;
        self.pos = end;
        Some(slice)
    }

    fn read_map(&mut self) -> Option<HashMap<&'a [u8], usize>> {
        let count = self.read_u32()? as usize;
        let mut map = HashMap::with_capacity(count);
        for _ in 0..count {
            let nlen = self.read_u32()? as usize;
            let name = self.read_bytes(nlen)?;
            let idx = self.read_u32()? as usize;
            map.insert(name, idx);
        }
        Some(map)
    }
}

fn parse_xobj_blob<'a>(blob: &'a [u8]) -> Option<XObjTable<'a>> {
    if blob.is_empty() {
        return Some(XObjTable {
            root_map: HashMap::new(),
            defs: Vec::new(),
        });
    }
    let mut r = BlobReader::new(blob);
    let root_map = r.read_map()?;
    let n_xobjs = r.read_u32()? as usize;
    let mut defs = Vec::with_capacity(n_xobjs);
    for _ in 0..n_xobjs {
        let mut mat = [0.0f64; 6];
        for v in &mut mat {
            *v = r.read_f64()?;
        }
        let slen = r.read_u32()? as usize;
        let stream = r.read_bytes(slen)?;
        let has_own = r.read_u8()? != 0;
        let map = if has_own {
            r.read_map()?
        } else {
            HashMap::new()
        };
        defs.push(XObjDef {
            matrix: mat,
            stream,
            has_own_map: has_own,
            map,
        });
    }
    Some(XObjTable { root_map, defs })
}

#[inline]
fn is_pdf_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\r' | b'\n' | 0x00 | 0x0c)
}

#[inline]
fn is_pdf_delim(b: u8) -> bool {
    matches!(
        b,
        b' ' | b'\t'
            | b'\r'
            | b'\n'
            | 0x00
            | 0x0c
            | b'/'
            | b'<'
            | b'>'
            | b'['
            | b']'
            | b'('
            | b')'
            | b'%'
            | b'{'
            | b'}'
    )
}

#[inline]
fn skip_ws_and_comments(buf: &[u8], mut pos: usize) -> usize {
    let n = buf.len();
    while pos < n {
        let b = buf[pos];
        if is_pdf_ws(b) {
            pos += 1;
        } else if b == b'%' {
            pos += 1;
            while pos < n && buf[pos] != b'\n' && buf[pos] != b'\r' {
                pos += 1;
            }
        } else {
            break;
        }
    }
    pos
}

fn skip_literal_string(buf: &[u8], mut pos: usize) -> usize {
    let n = buf.len();
    let mut depth = 1usize;
    pos += 1;
    while pos < n && depth > 0 {
        let ch = buf[pos];
        if ch == b'\\' {
            pos = (pos + 2).min(n);
            continue;
        }
        if ch == b'(' {
            depth += 1;
        } else if ch == b')' {
            depth -= 1;
        }
        pos += 1;
    }
    pos
}

fn skip_dict_or_hex(buf: &[u8], mut pos: usize) -> usize {
    let n = buf.len();
    if pos + 1 < n && buf[pos + 1] == b'<' {
        // 字典 `<< ... >>` 嵌套配对
        let mut depth = 1usize;
        pos += 2;
        while pos < n && depth > 0 {
            let b = buf[pos];
            if b == b'(' {
                pos = skip_literal_string(buf, pos);
                continue;
            }
            if pos + 1 < n && b == b'<' && buf[pos + 1] == b'<' {
                depth += 1;
                pos += 2;
                continue;
            }
            if pos + 1 < n && b == b'>' && buf[pos + 1] == b'>' {
                depth -= 1;
                pos += 2;
                continue;
            }
            pos += 1;
        }
        return pos;
    }
    pos += 1;
    while pos < n && buf[pos] != b'>' {
        pos += 1;
    }
    if pos < n {
        pos + 1
    } else {
        n
    }
}

fn skip_array(buf: &[u8], mut pos: usize) -> usize {
    let n = buf.len();
    let mut depth = 1usize;
    pos += 1;
    while pos < n && depth > 0 {
        let b = buf[pos];
        if b == b'(' {
            pos = skip_literal_string(buf, pos);
            continue;
        }
        if b == b'<' {
            pos = skip_dict_or_hex(buf, pos);
            continue;
        }
        if b == b'[' {
            depth += 1;
        } else if b == b']' {
            depth -= 1;
        }
        pos += 1;
    }
    pos
}

/// 跳过 PDF 内联图像块 `BI ... ID <binary> EI`，防止二进制像素字节被误解析为绘图/文本操作符。
fn skip_inline_image(buf: &[u8], mut pos: usize) -> usize {
    let n = buf.len();
    // 阶段 1：跳过内联图像字典键值对直到 `ID`
    while pos < n {
        pos = skip_ws_and_comments(buf, pos);
        if pos >= n {
            return n;
        }
        let b = buf[pos];
        if b == b'(' {
            pos = skip_literal_string(buf, pos);
            continue;
        }
        if b == b'<' {
            pos = skip_dict_or_hex(buf, pos);
            continue;
        }
        if b == b'[' {
            pos = skip_array(buf, pos);
            continue;
        }
        if b == b'/' {
            pos += 1;
            while pos < n && !is_pdf_delim(buf[pos]) {
                pos += 1;
            }
            continue;
        }
        if b == b']' || b == b'>' || b == b')' || b == b'{' || b == b'}' {
            pos += 1;
            continue;
        }
        let start = pos;
        while pos < n && !is_pdf_delim(buf[pos]) {
            pos += 1;
        }
        if &buf[start..pos] == b"ID" {
            // 按 PDF 规范跳过紧随 `ID` 后的单个空白字节（或 `\r\n`）
            if pos < n {
                if buf[pos] == b'\r' && pos + 1 < n && buf[pos + 1] == b'\n' {
                    pos += 2;
                } else if is_pdf_ws(buf[pos]) {
                    pos += 1;
                }
            }
            break;
        }
    }
    if pos >= n {
        return n;
    }
    // 阶段 2：跳过二进制像素负载直到空白后的独立 `EI` 操作符
    while pos + 2 <= n {
        if buf[pos] == b'E'
            && buf[pos + 1] == b'I'
            && pos > 0
            && is_pdf_ws(buf[pos - 1])
            && (pos + 2 == n || is_pdf_delim(buf[pos + 2]))
        {
            return pos + 2;
        }
        pos += 1;
    }
    n
}

#[derive(Clone, Copy)]
enum Operand<'a> {
    Num(f64),
    Name(&'a [u8]),
    Other,
}

#[inline]
fn parse_pdf_number(word: &[u8]) -> Option<f64> {
    if word.is_empty() {
        return None;
    }
    let s = std::str::from_utf8(word).ok()?;
    let v = s.parse::<f64>().ok()?;
    if v.is_finite() {
        Some(v)
    } else {
        None
    }
}

#[inline]
fn is_axis_aligned_rect(pts: &[[f64; 2]]) -> bool {
    let mut count = pts.len();
    if count >= 2 {
        let f = pts[0];
        let l = pts[count - 1];
        if (f[0] - l[0]).hypot(f[1] - l[1]) < 1e-3 {
            count -= 1;
        }
    }
    if count != 4 {
        return false;
    }
    for i in 0..4 {
        let a = pts[i];
        let b = pts[(i + 1) & 3];
        if (b[0] - a[0]).abs() >= 1e-3 && (b[1] - a[1]).abs() >= 1e-3 {
            return false;
        }
    }
    true
}

struct Subpath {
    pts: Vec<[f64; 2]>,
    closed: bool,
    is_rect: bool,
}

const MAX_PDF_STROKES: usize = 200_000;

#[inline]
fn finite_or_zero(v: f64) -> f64 {
    if v.is_finite() { v } else { 0.0 }
}

#[allow(clippy::too_many_arguments)]
fn interpret_stream<'a>(
    xobjs: &XObjTable<'a>,
    res_map: &HashMap<&'a [u8], usize>,
    stream: &'a [u8],
    init_ctm: Mat6,
    tolerance_pt: f64,
    depth: usize,
    out: &mut Vec<NativeStroke>,
    has_text: &mut bool,
    visiting: &mut Vec<usize>,
) {
    let mut stack: Vec<(Mat6, bool)> = Vec::new();
    let mut ctm = init_ctm;
    let mut fill_is_white = false;
    let mut subpaths: Vec<Subpath> = Vec::new();
    let mut cur_pts: Vec<[f64; 2]> = Vec::new();
    let mut cur_closed = false;
    let mut cur_is_rect = false;
    let mut in_text = false;
    let mut operands: Vec<Operand<'a>> = Vec::with_capacity(16);

    let finish_cur = |cur_pts: &mut Vec<[f64; 2]>,
                      cur_closed: &mut bool,
                      cur_is_rect: &mut bool,
                      subpaths: &mut Vec<Subpath>| {
        if cur_pts.len() >= 2 {
            subpaths.push(Subpath {
                pts: std::mem::take(cur_pts),
                closed: *cur_closed,
                is_rect: *cur_is_rect,
            });
        } else {
            cur_pts.clear();
        }
        *cur_closed = false;
        *cur_is_rect = false;
    };

    let emit_path = |do_stroke: bool,
                     do_fill: bool,
                     close_first: bool,
                     fill_is_white: bool,
                     ctm: Mat6,
                     subpaths: &mut Vec<Subpath>,
                     cur_pts: &mut Vec<[f64; 2]>,
                     cur_closed: &mut bool,
                     cur_is_rect: &mut bool,
                     out: &mut Vec<NativeStroke>| {
        finish_cur(cur_pts, cur_closed, cur_is_rect, subpaths);
        if close_first {
            if let Some(last) = subpaths.last_mut() {
                last.closed = true;
            }
        }
        for sp in subpaths.drain(..) {
            if fill_is_white
                && do_fill
                && !do_stroke
                && (sp.is_rect || (sp.closed && is_axis_aligned_rect(&sp.pts)))
            {
                continue;
            }
            if sp.pts.len() >= 2 {
                let wpts: Vec<[f64; 2]> = sp.pts.into_iter().map(|p| apply_mat(p, ctm)).collect();
                out.push(NativeStroke {
                    pts: wpts,
                    closed: sp.closed,
                    role: ROLE_STRUCTURE,
                });
            }
        }
    };

    let n = stream.len();
    let mut pos = 0usize;
    while pos < n {
        pos = skip_ws_and_comments(stream, pos);
        if pos >= n {
            break;
        }
        let b = stream[pos];
        if b == b'(' {
            pos = skip_literal_string(stream, pos);
            operands.push(Operand::Other);
            continue;
        }
        if b == b'<' {
            pos = skip_dict_or_hex(stream, pos);
            operands.push(Operand::Other);
            continue;
        }
        if b == b'[' {
            pos = skip_array(stream, pos);
            operands.push(Operand::Other);
            continue;
        }
        if b == b'/' {
            let start = pos;
            pos += 1;
            while pos < n && !is_pdf_delim(stream[pos]) {
                pos += 1;
            }
            operands.push(Operand::Name(&stream[start..pos]));
            continue;
        }
        if b == b']' || b == b'>' || b == b')' || b == b'{' || b == b'}' {
            pos += 1;
            continue;
        }

        let start = pos;
        while pos < n && !is_pdf_delim(stream[pos]) {
            pos += 1;
        }
        let word = &stream[start..pos];
        if let Some(num) = parse_pdf_number(word) {
            operands.push(Operand::Num(num));
            continue;
        }

        // 操作符分发
        if word == b"BI" {
            pos = skip_inline_image(stream, pos);
            operands.clear();
            continue;
        }
        if word == b"BT" {
            in_text = true;
            operands.clear();
            continue;
        }
        if word == b"ET" {
            in_text = false;
            operands.clear();
            continue;
        }
        if in_text && matches!(word, b"Tj" | b"TJ" | b"'" | b"\"") {
            *has_text = true;
            operands.clear();
            continue;
        }

        let num_at = |ops: &[Operand<'a>], rev_idx: usize| -> Option<f64> {
            let idx = ops.len().checked_sub(rev_idx)?;
            match ops[idx] {
                Operand::Num(v) => Some(v),
                _ => None,
            }
        };

        match word {
            b"q" => stack.push((ctm, fill_is_white)),
            b"Q" => {
                if let Some((prev_ctm, prev_white)) = stack.pop() {
                    ctm = prev_ctm;
                    fill_is_white = prev_white;
                }
            }
            b"cm" => {
                if let (Some(a), Some(b_), Some(c), Some(d), Some(e), Some(f)) = (
                    num_at(&operands, 6),
                    num_at(&operands, 5),
                    num_at(&operands, 4),
                    num_at(&operands, 3),
                    num_at(&operands, 2),
                    num_at(&operands, 1),
                ) {
                    ctm = pdf_mat_mul(ctm, [a, b_, c, d, e, f]);
                }
            }
            b"rg" => {
                if let (Some(r), Some(g), Some(bl)) = (
                    num_at(&operands, 3),
                    num_at(&operands, 2),
                    num_at(&operands, 1),
                ) {
                    fill_is_white = r >= 0.99 && g >= 0.99 && bl >= 0.99;
                }
            }
            b"g" => {
                if let Some(gray) = num_at(&operands, 1) {
                    fill_is_white = gray >= 0.99;
                }
            }
            b"k" => {
                if let (Some(c_), Some(m_), Some(y_), Some(k_)) = (
                    num_at(&operands, 4),
                    num_at(&operands, 3),
                    num_at(&operands, 2),
                    num_at(&operands, 1),
                ) {
                    fill_is_white = c_ <= 0.01 && m_ <= 0.01 && y_ <= 0.01 && k_ <= 0.01;
                }
            }
            b"m" => {
                if let (Some(x), Some(y)) = (num_at(&operands, 2), num_at(&operands, 1)) {
                    finish_cur(&mut cur_pts, &mut cur_closed, &mut cur_is_rect, &mut subpaths);
                    cur_pts.push([x, y]);
                }
            }
            b"l" => {
                if let (Some(x), Some(y)) = (num_at(&operands, 2), num_at(&operands, 1)) {
                    cur_pts.push([x, y]);
                }
            }
            b"c" => {
                if !cur_pts.is_empty() {
                    if let (Some(x1), Some(y1), Some(x2), Some(y2), Some(x3), Some(y3)) = (
                        num_at(&operands, 6),
                        num_at(&operands, 5),
                        num_at(&operands, 4),
                        num_at(&operands, 3),
                        num_at(&operands, 2),
                        num_at(&operands, 1),
                    ) {
                        let p0 = *cur_pts.last().unwrap();
                        cur_pts.extend(pdf_cubic_bezier_flatten(
                            p0,
                            [x1, y1],
                            [x2, y2],
                            [x3, y3],
                            tolerance_pt,
                        ));
                    }
                }
            }
            b"v" => {
                if !cur_pts.is_empty() {
                    if let (Some(x2), Some(y2), Some(x3), Some(y3)) = (
                        num_at(&operands, 4),
                        num_at(&operands, 3),
                        num_at(&operands, 2),
                        num_at(&operands, 1),
                    ) {
                        let p0 = *cur_pts.last().unwrap();
                        cur_pts.extend(pdf_cubic_bezier_flatten(
                            p0,
                            p0,
                            [x2, y2],
                            [x3, y3],
                            tolerance_pt,
                        ));
                    }
                }
            }
            b"y" => {
                if !cur_pts.is_empty() {
                    if let (Some(x1), Some(y1), Some(x3), Some(y3)) = (
                        num_at(&operands, 4),
                        num_at(&operands, 3),
                        num_at(&operands, 2),
                        num_at(&operands, 1),
                    ) {
                        let p0 = *cur_pts.last().unwrap();
                        cur_pts.extend(pdf_cubic_bezier_flatten(
                            p0,
                            [x1, y1],
                            [x3, y3],
                            [x3, y3],
                            tolerance_pt,
                        ));
                    }
                }
            }
            b"re" => {
                if let (Some(rx), Some(ry), Some(rw), Some(rh)) = (
                    num_at(&operands, 4),
                    num_at(&operands, 3),
                    num_at(&operands, 2),
                    num_at(&operands, 1),
                ) {
                    finish_cur(&mut cur_pts, &mut cur_closed, &mut cur_is_rect, &mut subpaths);
                    subpaths.push(Subpath {
                        pts: vec![
                            [rx, ry],
                            [rx + rw, ry],
                            [rx + rw, ry + rh],
                            [rx, ry + rh],
                        ],
                        closed: true,
                        is_rect: true,
                    });
                }
            }
            b"h" => {
                if !cur_pts.is_empty() {
                    cur_closed = true;
                    finish_cur(&mut cur_pts, &mut cur_closed, &mut cur_is_rect, &mut subpaths);
                }
            }
            b"S" => emit_path(
                true, false, false, fill_is_white, ctm, &mut subpaths, &mut cur_pts,
                &mut cur_closed, &mut cur_is_rect, out,
            ),
            b"s" => emit_path(
                true, false, true, fill_is_white, ctm, &mut subpaths, &mut cur_pts,
                &mut cur_closed, &mut cur_is_rect, out,
            ),
            b"f" | b"F" | b"f*" => emit_path(
                false, true, true, fill_is_white, ctm, &mut subpaths, &mut cur_pts,
                &mut cur_closed, &mut cur_is_rect, out,
            ),
            b"B" | b"B*" => emit_path(
                true, true, false, fill_is_white, ctm, &mut subpaths, &mut cur_pts,
                &mut cur_closed, &mut cur_is_rect, out,
            ),
            b"b" | b"b*" => emit_path(
                true, true, true, fill_is_white, ctm, &mut subpaths, &mut cur_pts,
                &mut cur_closed, &mut cur_is_rect, out,
            ),
            b"n" => {
                subpaths.clear();
                cur_pts.clear();
                cur_closed = false;
                cur_is_rect = false;
            }
            b"Do" => {
                if depth < MAX_XOBJ_DEPTH && out.len() < MAX_PDF_STROKES {
                    if let Some(Operand::Name(xname)) = operands.last().copied() {
                        if let Some(&xidx) = res_map.get(xname) {
                            if !visiting.contains(&xidx) {
                                if let Some(def) = xobjs.defs.get(xidx) {
                                    let sub_ctm = pdf_mat_mul(ctm, def.matrix);
                                    let sub_map = if def.has_own_map { &def.map } else { res_map };
                                    visiting.push(xidx);
                                    interpret_stream(
                                        xobjs,
                                        sub_map,
                                        def.stream,
                                        sub_ctm,
                                        tolerance_pt,
                                        depth + 1,
                                        out,
                                        has_text,
                                        visiting,
                                    );
                                    visiting.pop();
                                }
                            }
                        }
                    }
                }
            }
            _ => {}
        }
        operands.clear();
    }
}

#[inline]
fn rotate_pt(p: [f64; 2], rot: i32) -> [f64; 2] {
    match rot {
        90 => [p[1], -p[0]],
        180 => [-p[0], -p[1]],
        270 => [-p[1], p[0]],
        _ => p,
    }
}

/// 端到端解释 PDF 内容流、旋转、对齐缩放并执行矢量合理化，返回 `VecStrokeOut`。
#[allow(clippy::too_many_arguments)]
pub fn interpret_pdf_stream_native(
    stream: &[u8],
    xobj_blob: &[u8],
    rotate_deg: i32,
    tolerance_pt: f64,
    target_width_mm: f64,
    has_extra_bbox: bool,
    extra_bbox4: [f64; 4],
    do_optimize: bool,
    opt_tol_mm: f64,
    opt_simplify_eps_mm: f64,
) -> Option<VecStrokeOut> {
    let xobjs = parse_xobj_blob(xobj_blob)?;
    let mut raw_pt: Vec<NativeStroke> = Vec::new();
    let mut has_text = false;
    let mut visiting: Vec<usize> = Vec::new();
    interpret_stream(
        &xobjs,
        &xobjs.root_map,
        stream,
        IDENTITY_MAT,
        tolerance_pt.max(0.05),
        0,
        &mut raw_pt,
        &mut has_text,
        &mut visiting,
    );

    let rot = rotate_deg.rem_euclid(360);
    if matches!(rot, 90 | 180 | 270) {
        for s in &mut raw_pt {
            for pt in &mut s.pts {
                *pt = rotate_pt(*pt, rot);
            }
        }
    }

    if raw_pt.is_empty() && !has_extra_bbox {
        let meta = format!(
            "{{\"has_text\":{},\"raw_stroke_count\":0,\"width\":0.0,\"height\":0.0,\"scale\":{},\"box_pt\":[0.0,0.0,0.0,0.0]}}",
            if has_text { "true" } else { "false" },
            PT_TO_MM
        );
        return Some(VecStrokeOut::from_strokes(&[], meta));
    }

    let mut box_pt = BBox::from_strokes(&raw_pt);
    if has_extra_bbox {
        box_pt.expand(extra_bbox4[0], extra_bbox4[1]);
        box_pt.expand(extra_bbox4[2], extra_bbox4[3]);
    }
    let scale = if target_width_mm > 0.0 && box_pt.width() > 1e-9 {
        target_width_mm / box_pt.width()
    } else {
        PT_TO_MM
    };

    let mut gfx: Vec<NativeStroke> = raw_pt
        .into_iter()
        .map(|s| NativeStroke {
            pts: s
                .pts
                .into_iter()
                .map(|[x, y]| [(x - box_pt.x0) * scale, (y - box_pt.y0) * scale])
                .collect(),
            closed: s.closed,
            role: ROLE_STRUCTURE,
        })
        .collect();

    let raw_stroke_count = gfx.len();
    if do_optimize && !gfx.is_empty() {
        gfx = optimize_pdf_strokes_native(&gfx, opt_tol_mm, opt_simplify_eps_mm);
    }

    let nb = BBox::from_strokes(&gfx);
    let meta = format!(
        "{{\"has_text\":{},\"raw_stroke_count\":{},\"width\":{:.9},\"height\":{:.9},\"scale\":{:.15},\"box_pt\":[{:.9},{:.9},{:.9},{:.9}]}}",
        if has_text { "true" } else { "false" },
        raw_stroke_count,
        finite_or_zero(nb.width()),
        finite_or_zero(nb.height()),
        finite_or_zero(scale),
        finite_or_zero(box_pt.x0),
        finite_or_zero(box_pt.y0),
        finite_or_zero(box_pt.x1),
        finite_or_zero(box_pt.y1),
    );
    Some(VecStrokeOut::from_strokes(&gfx, meta))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_pdf_stream_white_rect_filter_and_xobj() {
        let stream = br#"
1 g 0 0 200 100 re f
1 g 0 0 m 200 0 l 200 100 l 0 100 l h f
0 0 0 RG 1 w 10 10 m 60 10 l 60 35 l 10 35 l h S
q 2 0 0 2 5 5 cm /Fm0 Do Q
"#;
        // 打包一个 XObject /Fm0：画一条 (0,0)-(5,0) 直线
        let fm_stream = b"0 0 m 5 0 l S";
        let mut blob = Vec::new();
        blob.extend_from_slice(&1u32.to_le_bytes()); // root_map len
        blob.extend_from_slice(&4u32.to_le_bytes());
        blob.extend_from_slice(b"/Fm0");
        blob.extend_from_slice(&0u32.to_le_bytes());
        blob.extend_from_slice(&1u32.to_le_bytes()); // n_xobjs
        for v in [1.0f64, 0.0, 0.0, 1.0, 0.0, 0.0] {
            blob.extend_from_slice(&v.to_le_bytes());
        }
        blob.extend_from_slice(&(fm_stream.len() as u32).to_le_bytes());
        blob.extend_from_slice(fm_stream);
        blob.push(0u8); // 继承根表

        let out = interpret_pdf_stream_native(
            stream, &blob, 0, 0.1, 0.0, false, [0.0; 4], true, 0.02, 0.03,
        )
        .unwrap();
        // 2 个白底均应跳过，保留 1 个矩形 + 1 条 XObject 线
        assert_eq!(out.stroke_lens.len(), 2);
        let meta = std::str::from_utf8(&out.meta_json).unwrap();
        assert!(meta.contains("\"raw_stroke_count\":2"));
    }

    #[test]
    fn test_pdf_stream_skips_inline_image() {
        let stream = br#"
10 10 m 20 10 l S
q 10 0 0 10 30 30 cm
BI /W 4 /H 4 /BPC 8 /CS /G ID
0 0 m 99 99 l S BT (fake) Tj ET
EI Q
"#;
        let out = interpret_pdf_stream_native(
            stream, b"", 0, 0.1, 0.0, false, [0.0; 4], false, 0.02, 0.03,
        )
        .unwrap();
        assert_eq!(out.stroke_lens.len(), 1);
        let meta = std::str::from_utf8(&out.meta_json).unwrap();
        assert!(meta.contains("\"has_text\":false"));
    }
}
