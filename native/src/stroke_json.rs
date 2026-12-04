//! 单线笔画 JSON 字库快速解析器（`chinese-hershey-font` / `STRK-*.json`）。
//!
//! 一次扫描直接生成扁平 CSR 索引与双精度坐标数组，并同步统计 95%/5% 分位度量，
//! 免去 Python 侧逐条 `JSONDecoder.raw_decode` 与数百万次 `array.append` 的开销。

use crate::project_json::{scan_string, skip_value, skip_ws};

/// 解析结果，与 Python `_PackedStrokeGlyphs` 布局逐字段对齐。
pub struct StrokeJsonOut {
    pub codepoints: Vec<u32>,
    pub glyph_start: Vec<i32>,
    pub stroke_start: Vec<i32>,
    pub pts: Vec<f64>,
    pub ascent: f64,
    pub descent: f64,
}

/// 与 `fonts/model.py::_pct` 完全一致的分位数计算。
#[inline]
fn percentile(vals: &mut [f64], q: f64) -> f64 {
    if vals.is_empty() {
        return 0.0;
    }
    vals.sort_by(f64::total_cmp);
    let idx = ((vals.len() as f64) * q) as usize;
    vals[idx.min(vals.len() - 1)]
}

/// 解析码点键：`"U+4E00"` / `"u+4e00"` 或单个 UTF-8 字符；含转义则返回 `Err(())` 走 Python 回退。
#[inline]
fn parse_codepoint_key(raw: &[u8]) -> Result<Option<u32>, ()> {
    if raw.contains(&b'\\') {
        return Err(());
    }
    let s = std::str::from_utf8(raw).map_err(|_| ())?;
    if s.len() >= 2 && (s.as_bytes()[0] == b'U' || s.as_bytes()[0] == b'u') && s.as_bytes()[1] == b'+' {
        let hex = &s[2..];
        if let Ok(cp) = u32::from_str_radix(hex, 16) {
            if char::from_u32(cp).is_some() {
                return Ok(Some(cp));
            }
        }
        return Ok(None);
    }
    let mut chars = s.chars();
    if let (Some(ch), None) = (chars.next(), chars.next()) {
        return Ok(Some(ch as u32));
    }
    Ok(None)
}

/// 从字节流读取一个 JSON 浮点数，返回 `(值, 结束下标)`。
#[inline]
fn parse_f64(buf: &[u8], start: usize) -> Option<(f64, usize)> {
    let mut i = skip_ws(buf, start);
    let num_start = i;
    while i < buf.len() {
        match buf[i] {
            b'-' | b'+' | b'.' | b'e' | b'E' | b'0'..=b'9' => i += 1,
            _ => break,
        }
    }
    if i == num_start {
        return None;
    }
    let s = std::str::from_utf8(&buf[num_start..i]).ok()?;
    let val = s.parse::<f64>().ok()?;
    if !val.is_finite() {
        return None;
    }
    Some((val, i))
}

/// 解析单线笔画字库 JSON 字节流。任意结构不匹配时返回 `None` 交由 Python 回退。
pub fn parse_stroke_json_bytes(input: &[u8]) -> Option<StrokeJsonOut> {
    let mut i = skip_ws(input, 0);
    if i >= input.len() || input[i] != b'{' {
        return None;
    }
    i = skip_ws(input, i + 1);
    if i >= input.len() {
        return None;
    }
    if input[i] == b'}' {
        return None;
    }

    let approx_glyphs = (input.len() / 256).max(64);
    let mut codepoints: Vec<u32> = Vec::with_capacity(approx_glyphs);
    let mut glyph_start: Vec<i32> = Vec::with_capacity(approx_glyphs + 1);
    let mut stroke_start: Vec<i32> = Vec::with_capacity(approx_glyphs * 4);
    let mut pts: Vec<f64> = Vec::with_capacity(input.len() / 8);
    glyph_start.push(0);
    stroke_start.push(0);

    let mut tops: Vec<f64> = Vec::with_capacity(approx_glyphs);
    let mut bottoms: Vec<f64> = Vec::with_capacity(approx_glyphs);

    loop {
        i = skip_ws(input, i);
        if i >= input.len() || input[i] != b'"' {
            return None;
        }
        let key_start = i;
        let (key_end, _) = scan_string(input, key_start)?;
        let key_raw = &input[key_start + 1..key_end - 1];
        let cp_opt = parse_codepoint_key(key_raw).ok()?;

        i = skip_ws(input, key_end);
        if i >= input.len() || input[i] != b':' {
            return None;
        }
        i = skip_ws(input, i + 1);
        if i >= input.len() {
            return None;
        }

        if let Some(cp) = cp_opt {
            if input[i] != b'[' {
                return None;
            }
            i = skip_ws(input, i + 1);
            if i >= input.len() {
                return None;
            }
            let mut ymin = f64::INFINITY;
            let mut ymax = f64::NEG_INFINITY;
            let mut has_y = false;

            if input[i] == b']' {
                i += 1;
            } else {
                loop {
                    i = skip_ws(input, i);
                    if i >= input.len() || input[i] != b'[' {
                        return None;
                    }
                    i = skip_ws(input, i + 1);
                    if i >= input.len() {
                        return None;
                    }
                    if input[i] == b']' {
                        // 空笔画直接跳过（与 Python `if not s: continue` 一致）
                        i += 1;
                    } else {
                        loop {
                            i = skip_ws(input, i);
                            if i >= input.len() || input[i] != b'[' {
                                return None;
                            }
                            let (x, after_x) = parse_f64(input, i + 1)?;
                            i = skip_ws(input, after_x);
                            if i >= input.len() || input[i] != b',' {
                                return None;
                            }
                            let (y, after_y) = parse_f64(input, i + 1)?;
                            i = skip_ws(input, after_y);
                            if i >= input.len() {
                                return None;
                            }
                            if input[i] == b',' {
                                // 兼容点数组末尾多余维度（如 [x, y, pressure]）
                                i += 1;
                                loop {
                                    i = skip_value(input, i)?;
                                    i = skip_ws(input, i);
                                    if i >= input.len() {
                                        return None;
                                    }
                                    if input[i] == b',' {
                                        i += 1;
                                    } else if input[i] == b']' {
                                        i += 1;
                                        break;
                                    } else {
                                        return None;
                                    }
                                }
                            } else if input[i] == b']' {
                                i += 1;
                            } else {
                                return None;
                            }

                            pts.push(x);
                            pts.push(y);
                            if y < ymin {
                                ymin = y;
                            }
                            if y > ymax {
                                ymax = y;
                            }
                            has_y = true;

                            i = skip_ws(input, i);
                            if i >= input.len() {
                                return None;
                            }
                            if input[i] == b',' {
                                i += 1;
                            } else if input[i] == b']' {
                                i += 1;
                                break;
                            } else {
                                return None;
                            }
                        }
                        let st_end = i32::try_from(pts.len() / 2).ok()?;
                        stroke_start.push(st_end);
                    }

                    i = skip_ws(input, i);
                    if i >= input.len() {
                        return None;
                    }
                    if input[i] == b',' {
                        i += 1;
                    } else if input[i] == b']' {
                        i += 1;
                        break;
                    } else {
                        return None;
                    }
                }
            }

            let gl_end = i32::try_from(stroke_start.len() - 1).ok()?;
            codepoints.push(cp);
            glyph_start.push(gl_end);
            if has_y {
                tops.push(1.0 - ymin);
                bottoms.push(1.0 - ymax);
            }
        } else {
            // 非法码点键的值直接跳过（与 Python `if ch is None: continue` 一致）
            i = skip_value(input, i)?;
        }

        i = skip_ws(input, i);
        if i >= input.len() {
            return None;
        }
        if input[i] == b',' {
            i += 1;
        } else if input[i] == b'}' {
            i += 1;
            break;
        } else {
            return None;
        }
    }

    if skip_ws(input, i) != input.len() || codepoints.is_empty() {
        return None;
    }

    let asc = percentile(&mut tops, 0.95);
    let desc = percentile(&mut bottoms, 0.05);
    let ascent = if asc > 0.0 { asc } else { 0.8 };
    let descent = if desc < 0.0 { desc } else { -0.2 };

    Some(StrokeJsonOut {
        codepoints,
        glyph_start,
        stroke_start,
        pts,
        ascent,
        descent,
    })
}
