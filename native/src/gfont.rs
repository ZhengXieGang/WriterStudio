//! `.gfont` 头部 XTEA+CBC 解密与盒形字几何分类。

const KW: [u32; 4] = [0x01090809, 0x00080206, 0x01090902, 0x00080208];
const DELTA: u32 = 0x9E37_79B9;

#[inline]
fn xtea_dec_block(b8: &[u8]) -> [u8; 8] {
    let mut v0 = u32::from_be_bytes([b8[0], b8[1], b8[2], b8[3]]);
    let mut v1 = u32::from_be_bytes([b8[4], b8[5], b8[6], b8[7]]);
    let mut s = DELTA.wrapping_shl(4);
    for _ in 0..16 {
        let t0 = v0
            .wrapping_shl(4)
            .wrapping_add(KW[2])
            ^ v0.wrapping_add(s)
            ^ v0.wrapping_shr(5).wrapping_add(KW[3]);
        v1 = v1.wrapping_sub(t0);
        let t1 = v1
            .wrapping_shl(4)
            .wrapping_add(KW[0])
            ^ v1.wrapping_add(s)
            ^ v1.wrapping_shr(5).wrapping_add(KW[1]);
        v0 = v0.wrapping_sub(t1);
        s = s.wrapping_sub(DELTA);
    }
    let out0 = v0.to_be_bytes();
    let out1 = v1.to_be_bytes();
    [
        out0[0], out0[1], out0[2], out0[3], out1[0], out1[1], out1[2], out1[3],
    ]
}

/// 解密 `.gfont` v5+ 的加密元数据块（与 Python `_decrypt_header` 逐字节一致）。
pub fn decrypt_header(enc: &[u8]) -> Vec<u8> {
    let n8 = (enc.len() / 8) * 8;
    if n8 < 8 {
        return enc[..n8].to_vec();
    }
    let data = &enc[..n8];
    let mut e = xtea_dec_block(&data[0..8]);
    let pad = (e[0] & 7) as usize;
    let plain_len_isize = n8 as isize - 1 - pad as isize - 2 - 7;
    if plain_len_isize <= 0 {
        return Vec::new();
    }
    let mut remaining = plain_len_isize as usize;

    let mut prev = [0u8; 8];
    let mut off = 8usize;
    let mut idx = pad + 1;
    let mut out = Vec::with_capacity(remaining);

    macro_rules! block_step {
        () => {
            if off + 8 > n8 {
                break;
            }
            prev.copy_from_slice(&data[off - 8..off]);
            let mut mixed = [0u8; 8];
            for i in 0..8 {
                mixed[i] = e[i] ^ data[off + i];
            }
            e = xtea_dec_block(&mixed);
            off += 8;
            idx = 0;
        };
    }

    // 阶段 1：跳过 2 字节头部填充
    let mut cnt = 1usize;
    while cnt <= 2 {
        if idx < 8 {
            idx += 1;
            cnt += 1;
        } else {
            block_step!();
        }
    }

    // 阶段 2：输出明文
    while remaining > 0 {
        if idx < 8 {
            out.push(e[idx] ^ prev[idx]);
            idx += 1;
            remaining -= 1;
        } else {
            block_step!();
        }
    }

    out
}

/// 批量判定候选汉字的盒形类别：
/// - `0`: 非盒形字
/// - `1`: 空框（「口/囗」，全贴边且框心无墨迹）
/// - `2`: 带内容字框（「回/田/国」）
pub fn classify_frames(
    pts: &[f32],
    stroke_start: &[i32],
    glyph_start: &[i32],
    cand_glyphs: &[i32],
    out_flags: &mut [u8],
) {
    let n_pts = pts.len() / 2;
    for (&gi, dst) in cand_glyphs.iter().zip(out_flags.iter_mut()) {
        *dst = 0;
        if gi < 0 || (gi as usize + 1) >= glyph_start.len() {
            continue;
        }
        let s0 = glyph_start[gi as usize] as usize;
        let s1 = glyph_start[gi as usize + 1] as usize;
        if s0 >= s1 || s1 >= stroke_start.len() {
            continue;
        }

        let mut min_x = f64::INFINITY;
        let mut min_y = f64::INFINITY;
        let mut max_x = f64::NEG_INFINITY;
        let mut max_y = f64::NEG_INFINITY;
        let mut total_pts = 0usize;

        for st_idx in s0..s1 {
            let a = (stroke_start[st_idx] as usize).min(n_pts);
            let b = (stroke_start[st_idx + 1] as usize).min(n_pts);
            for p_idx in a..b {
                let x = pts[p_idx * 2] as f64;
                let y = pts[p_idx * 2 + 1] as f64;
                min_x = min_x.min(x);
                min_y = min_y.min(y);
                max_x = max_x.max(x);
                max_y = max_y.max(y);
                total_pts += 1;
            }
        }

        let ink_w = max_x - min_x;
        let ink_h = max_y - min_y;
        if total_pts < 4 || ink_w <= 0.0 || ink_h <= 0.0 {
            continue;
        }

        let tol = 0.16 * ink_w.min(ink_h);
        let edge_run = |vertical: bool, edge: f64, need: f64| -> bool {
            for st_idx in s0..s1 {
                let a = (stroke_start[st_idx] as usize).min(n_pts);
                let b = (stroke_start[st_idx + 1] as usize).min(n_pts);
                let mut f_min = f64::INFINITY;
                let mut f_max = f64::NEG_INFINITY;
                let mut hit_cnt = 0usize;
                for p_idx in a..b {
                    let x = pts[p_idx * 2] as f64;
                    let y = pts[p_idx * 2 + 1] as f64;
                    let (fixed, free) = if vertical { (x, y) } else { (y, x) };
                    if (fixed - edge).abs() <= tol {
                        f_min = f_min.min(free);
                        f_max = f_max.max(free);
                        hit_cnt += 1;
                    }
                }
                if hit_cnt >= 2 && (f_max - f_min) >= need {
                    return true;
                }
            }
            false
        };

        let is_frame = edge_run(true, min_x, 0.5 * ink_h)
            && edge_run(true, max_x, 0.5 * ink_h)
            && edge_run(false, min_y, 0.5 * ink_w)
            && edge_run(false, max_y, 0.5 * ink_w);
        if !is_frame {
            continue;
        }

        // 检查是否全贴边且框心无墨迹
        let ix0 = min_x + 0.30 * ink_w;
        let ix1 = min_x + 0.70 * ink_w;
        let iy0 = min_y + 0.30 * ink_h;
        let iy1 = min_y + 0.70 * ink_h;
        let mut all_perim = true;
        let mut has_interior = false;

        for st_idx in s0..s1 {
            let a = (stroke_start[st_idx] as usize).min(n_pts);
            let b = (stroke_start[st_idx + 1] as usize).min(n_pts);
            for p_idx in a..b {
                let x = pts[p_idx * 2] as f64;
                let y = pts[p_idx * 2 + 1] as f64;
                let d = (x - min_x)
                    .min(max_x - x)
                    .min(y - min_y)
                    .min(max_y - y);
                if d > tol {
                    all_perim = false;
                }
                if x >= ix0 && x <= ix1 && y >= iy0 && y <= iy1 {
                    has_interior = true;
                }
            }
        }

        *dst = if all_perim && !has_interior { 1 } else { 2 };
    }
}
