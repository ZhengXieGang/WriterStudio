//! `.wsproj` 顶层 JSON 快速切分器：原地剥离并紧凑化 `history_pool` 对象池。
//!
//! 典型项目文件 85%–92% 体积位于顶层 `history_pool` 数组中；将其直出为紧凑
//! UTF-8 JSON 字符串片段并替换为 `null`，可避免在 Python 侧构建数百万临时对象后再重新序列化。

/// 切分结果。
pub struct ProjectSplitOut {
    /// 已将顶层 `history_pool` 值替换为 `null` 的精简 JSON 字节流。
    pub trimmed_json: Vec<u8>,
    /// 所有池对象紧凑 JSON 串串联后的字节缓冲区。
    pub pool_blob: Vec<u8>,
    /// 每个池对象在 `pool_blob` 中的起始与结束偏移，长度恒等于 `条目数 + 1`。
    pub pool_offsets: Vec<usize>,
    /// 每个池对象的标记字节：`bit0 = 1` 表示内部字符串包含 `\u` 转义（交由 Python 做一次规范化）。
    pub pool_flags: Vec<u8>,
}

/// 跳过 JSON 空白字符（RFC 8259：`0x20`/`0x09`/`0x0A`/`0x0D`）。
#[inline]
pub(crate) fn skip_ws(buf: &[u8], mut i: usize) -> usize {
    while i < buf.len() {
        match buf[i] {
            b' ' | b'\t' | b'\r' | b'\n' => i += 1,
            _ => break,
        }
    }
    i
}

/// 扫描并验证一个 JSON 字符串（`buf[start] == b'"'`），
/// 返回结束引号之后的下标及是否需由 Python 做一次紧凑归一化（含 `\u` 或 `\/` 转义）。
#[inline]
pub(crate) fn scan_string(buf: &[u8], start: usize) -> Option<(usize, bool)> {
    if start >= buf.len() || buf[start] != b'"' {
        return None;
    }
    let mut i = start + 1;
    let mut needs_py_norm = false;
    while i < buf.len() {
        let b = buf[i];
        if b == b'"' {
            return Some((i + 1, needs_py_norm));
        }
        if b == b'\\' {
            i += 1;
            if i >= buf.len() {
                return None;
            }
            let esc = buf[i];
            match esc {
                b'"' | b'\\' | b'b' | b'f' | b'n' | b'r' | b't' => {
                    i += 1;
                }
                b'/' => {
                    needs_py_norm = true;
                    i += 1;
                }
                b'u' => {
                    needs_py_norm = true;
                    // 校验 4 位十六进制，避免半截转义越界
                    if i + 4 >= buf.len() {
                        return None;
                    }
                    for k in 1..=4 {
                        if !buf[i + k].is_ascii_hexdigit() {
                            return None;
                        }
                    }
                    i += 5;
                }
                _ => return None,
            }
        } else if b < 0x20 {
            return None;
        } else {
            i += 1;
        }
    }
    None
}

/// 严格按 RFC 8259 跳过数字字面量（禁止前导零），返回结束下标。
#[inline]
fn skip_number(buf: &[u8], start: usize) -> Option<usize> {
    let mut i = start;
    if i < buf.len() && buf[i] == b'-' {
        i += 1;
    }
    if i >= buf.len() {
        return None;
    }
    if buf[i] == b'0' {
        i += 1;
        // RFC 8259 禁止 `0` 后直接跟数字（如 `01`）
        if i < buf.len() && buf[i].is_ascii_digit() {
            return None;
        }
    } else if matches!(buf[i], b'1'..=b'9') {
        i += 1;
        while i < buf.len() && buf[i].is_ascii_digit() {
            i += 1;
        }
    } else {
        return None;
    }
    if i < buf.len() && buf[i] == b'.' {
        i += 1;
        let frac_start = i;
        while i < buf.len() && buf[i].is_ascii_digit() {
            i += 1;
        }
        if i == frac_start {
            return None;
        }
    }
    if i < buf.len() && (buf[i] == b'e' || buf[i] == b'E') {
        i += 1;
        if i < buf.len() && (buf[i] == b'+' || buf[i] == b'-') {
            i += 1;
        }
        let exp_start = i;
        while i < buf.len() && buf[i].is_ascii_digit() {
            i += 1;
        }
        if i == exp_start {
            return None;
        }
    }
    Some(i)
}

/// 跳过任意合法 JSON 值（非递归显式栈避免深层嵌套爆栈）。
pub(crate) fn skip_value(buf: &[u8], start: usize) -> Option<usize> {
    let mut i = skip_ws(buf, start);
    if i >= buf.len() {
        return None;
    }
    match buf[i] {
        b'"' => return scan_string(buf, i).map(|(end, _)| end),
        b'{' | b'[' => {}
        b't' => {
            if buf.get(i..i + 4) == Some(b"true") {
                return Some(i + 4);
            }
            return None;
        }
        b'f' => {
            if buf.get(i..i + 5) == Some(b"false") {
                return Some(i + 5);
            }
            return None;
        }
        b'n' => {
            if buf.get(i..i + 4) == Some(b"null") {
                return Some(i + 4);
            }
            return None;
        }
        b'-' | b'0'..=b'9' => return skip_number(buf, i),
        _ => return None,
    }

    // 记录未闭合的容器预期结束符（b'}'` 或 `b']'`）
    let mut stack: Vec<u8> = Vec::with_capacity(16);
    stack.push(if buf[i] == b'{' { b'}' } else { b']' });
    i += 1;
    while let Some(&expect_close) = stack.last() {
        i = skip_ws(buf, i);
        if i >= buf.len() {
            return None;
        }
        let b = buf[i];
        if b == expect_close {
            stack.pop();
            i += 1;
            continue;
        }
        if b == b'"' {
            let (end, _) = scan_string(buf, i)?;
            i = end;
        } else if b == b'{' {
            stack.push(b'}');
            i += 1;
        } else if b == b'[' {
            stack.push(b']');
            i += 1;
        } else {
            i += 1;
        }
    }
    Some(i)
}

/// 严格语法校验状态机的栈帧类型（用于紧凑拷贝单个 `{...}` JSON 对象）。
enum FrameState {
    /// 对象期待首键或 `}`。
    ObjStartOrKey,
    /// 对象必须读取字符串键（刚遇到 `,` 之后，不允许直接 `}`）。
    ObjNeedKey,
    /// 对象等待 `:`。
    ObjExpectColon,
    /// 对象刚写完一个键值，期待 `,` 或 `}`。
    ObjAfterVal,
    /// 数组期待首元素或 `]`。
    ArrStartOrVal,
    /// 数组必须读取下一个值（刚遇到 `,` 之后，不允许直接 `]`）。
    ArrNeedVal,
    /// 数组刚写完一个元素，期待 `,` 或 `]`。
    ArrAfterVal,
}

/// 严格按 RFC 8259 校验并紧凑拷贝一个顶层为 `{ ... }` 的 JSON 对象到 `out`。
///
/// 遇任意语法错误（非法 token、尾随逗号、前导零、括号错配等）立即回滚 `out`
/// 并返回 `None`，由 Python `json.loads` 报告标准 `JSONDecodeError`。
fn compact_object(buf: &[u8], start: usize, out: &mut Vec<u8>) -> Option<(usize, bool)> {
    if start >= buf.len() || buf[start] != b'{' {
        return None;
    }
    let out_start = out.len();
    out.push(b'{');
    let mut i = start + 1;
    let mut needs_py_norm = false;
    let mut stack: Vec<FrameState> = Vec::with_capacity(16);
    stack.push(FrameState::ObjStartOrKey);

    while let Some(state) = stack.last_mut() {
        i = skip_ws(buf, i);
        if i >= buf.len() {
            out.truncate(out_start);
            return None;
        }
        match state {
            FrameState::ObjStartOrKey => {
                if buf[i] == b'}' {
                    out.push(b'}');
                    i += 1;
                    stack.pop();
                } else if buf[i] == b'"' {
                    let Some((end, norm)) = scan_string(buf, i) else {
                        out.truncate(out_start);
                        return None;
                    };
                    needs_py_norm |= norm;
                    out.extend_from_slice(&buf[i..end]);
                    i = end;
                    *state = FrameState::ObjExpectColon;
                } else {
                    out.truncate(out_start);
                    return None;
                }
            }
            FrameState::ObjNeedKey => {
                if buf[i] == b'"' {
                    let Some((end, norm)) = scan_string(buf, i) else {
                        out.truncate(out_start);
                        return None;
                    };
                    needs_py_norm |= norm;
                    out.extend_from_slice(&buf[i..end]);
                    i = end;
                    *state = FrameState::ObjExpectColon;
                } else {
                    out.truncate(out_start);
                    return None;
                }
            }
            FrameState::ObjExpectColon => {
                if buf[i] != b':' {
                    out.truncate(out_start);
                    return None;
                }
                out.push(b':');
                i = skip_ws(buf, i + 1);
                if i >= buf.len() {
                    out.truncate(out_start);
                    return None;
                }
                *state = FrameState::ObjAfterVal;
                match buf[i] {
                    b'{' => {
                        out.push(b'{');
                        i += 1;
                        stack.push(FrameState::ObjStartOrKey);
                    }
                    b'[' => {
                        out.push(b'[');
                        i += 1;
                        stack.push(FrameState::ArrStartOrVal);
                    }
                    b'"' => {
                        let Some((end, norm)) = scan_string(buf, i) else {
                            out.truncate(out_start);
                            return None;
                        };
                        needs_py_norm |= norm;
                        out.extend_from_slice(&buf[i..end]);
                        i = end;
                    }
                    b't' if buf.get(i..i + 4) == Some(b"true") => {
                        out.extend_from_slice(b"true");
                        i += 4;
                    }
                    b'f' if buf.get(i..i + 5) == Some(b"false") => {
                        out.extend_from_slice(b"false");
                        i += 5;
                    }
                    b'n' if buf.get(i..i + 4) == Some(b"null") => {
                        out.extend_from_slice(b"null");
                        i += 4;
                    }
                    b'-' | b'0'..=b'9' => {
                        let Some(end) = skip_number(buf, i) else {
                            out.truncate(out_start);
                            return None;
                        };
                        out.extend_from_slice(&buf[i..end]);
                        i = end;
                    }
                    _ => {
                        out.truncate(out_start);
                        return None;
                    }
                }
            }
            FrameState::ObjAfterVal => {
                if buf[i] == b',' {
                    out.push(b',');
                    i += 1;
                    *state = FrameState::ObjNeedKey;
                } else if buf[i] == b'}' {
                    out.push(b'}');
                    i += 1;
                    stack.pop();
                } else {
                    out.truncate(out_start);
                    return None;
                }
            }
            FrameState::ArrStartOrVal => {
                if buf[i] == b']' {
                    out.push(b']');
                    i += 1;
                    stack.pop();
                } else {
                    *state = FrameState::ArrAfterVal;
                    match buf[i] {
                        b'{' => {
                            out.push(b'{');
                            i += 1;
                            stack.push(FrameState::ObjStartOrKey);
                        }
                        b'[' => {
                            out.push(b'[');
                            i += 1;
                            stack.push(FrameState::ArrStartOrVal);
                        }
                        b'"' => {
                            let Some((end, norm)) = scan_string(buf, i) else {
                                out.truncate(out_start);
                                return None;
                            };
                            needs_py_norm |= norm;
                            out.extend_from_slice(&buf[i..end]);
                            i = end;
                        }
                        b't' if buf.get(i..i + 4) == Some(b"true") => {
                            out.extend_from_slice(b"true");
                            i += 4;
                        }
                        b'f' if buf.get(i..i + 5) == Some(b"false") => {
                            out.extend_from_slice(b"false");
                            i += 5;
                        }
                        b'n' if buf.get(i..i + 4) == Some(b"null") => {
                            out.extend_from_slice(b"null");
                            i += 4;
                        }
                        b'-' | b'0'..=b'9' => {
                            let Some(end) = skip_number(buf, i) else {
                                out.truncate(out_start);
                                return None;
                            };
                            out.extend_from_slice(&buf[i..end]);
                            i = end;
                        }
                        _ => {
                            out.truncate(out_start);
                            return None;
                        }
                    }
                }
            }
            FrameState::ArrNeedVal => {
                *state = FrameState::ArrAfterVal;
                match buf[i] {
                    b'{' => {
                        out.push(b'{');
                        i += 1;
                        stack.push(FrameState::ObjStartOrKey);
                    }
                    b'[' => {
                        out.push(b'[');
                        i += 1;
                        stack.push(FrameState::ArrStartOrVal);
                    }
                    b'"' => {
                        let Some((end, norm)) = scan_string(buf, i) else {
                            out.truncate(out_start);
                            return None;
                        };
                        needs_py_norm |= norm;
                        out.extend_from_slice(&buf[i..end]);
                        i = end;
                    }
                    b't' if buf.get(i..i + 4) == Some(b"true") => {
                        out.extend_from_slice(b"true");
                        i += 4;
                    }
                    b'f' if buf.get(i..i + 5) == Some(b"false") => {
                        out.extend_from_slice(b"false");
                        i += 5;
                    }
                    b'n' if buf.get(i..i + 4) == Some(b"null") => {
                        out.extend_from_slice(b"null");
                        i += 4;
                    }
                    b'-' | b'0'..=b'9' => {
                        let Some(end) = skip_number(buf, i) else {
                            out.truncate(out_start);
                            return None;
                        };
                        out.extend_from_slice(&buf[i..end]);
                        i = end;
                    }
                    _ => {
                        out.truncate(out_start);
                        return None;
                    }
                }
            }
            FrameState::ArrAfterVal => {
                if buf[i] == b',' {
                    out.push(b',');
                    i += 1;
                    *state = FrameState::ArrNeedVal;
                } else if buf[i] == b']' {
                    out.push(b']');
                    i += 1;
                    stack.pop();
                } else {
                    out.truncate(out_start);
                    return None;
                }
            }
        }
    }
    Some((i, needs_py_norm))
}

/// 剥离 `.wsproj` JSON 顶层 `history_pool` 数组并生成紧凑池对象切片。
///
/// 若未找到 `history_pool`、重复出现、或格式非标准（含损坏池等），返回 `None` 交由 Python 原路径兜底。
pub fn split_project_json(input: &[u8]) -> Option<ProjectSplitOut> {
    let mut i = skip_ws(input, 0);
    if i >= input.len() || input[i] != b'{' {
        return None;
    }
    i = skip_ws(input, i + 1);
    if i >= input.len() {
        return None;
    }
    // 空对象不含 history_pool
    if input[i] == b'}' {
        return None;
    }

    let mut found_span: Option<(usize, usize)> = None;
    let mut pool_blob: Vec<u8> = Vec::new();
    let mut pool_offsets: Vec<usize> = vec![0];
    let mut pool_flags: Vec<u8> = Vec::new();

    loop {
        i = skip_ws(input, i);
        if i >= input.len() || input[i] != b'"' {
            return None;
        }
        let key_start = i;
        let (key_end, key_has_u) = scan_string(input, key_start)?;
        let key_inner = &input[key_start + 1..key_end - 1];
        let is_history_pool =
            !key_has_u && key_inner == b"history_pool" && !key_inner.contains(&b'\\');

        i = skip_ws(input, key_end);
        if i >= input.len() || input[i] != b':' {
            return None;
        }
        i = skip_ws(input, i + 1);
        if i >= input.len() {
            return None;
        }

        if is_history_pool {
            if found_span.is_some() || input[i] != b'[' {
                return None;
            }
            let arr_start = i;
            i = skip_ws(input, i + 1);
            if i >= input.len() {
                return None;
            }
            if input[i] == b']' {
                i += 1;
            } else {
                loop {
                    i = skip_ws(input, i);
                    if i >= input.len() {
                        return None;
                    }
                    if input[i] == b'{' {
                        let (obj_end, u_flag) = compact_object(input, i, &mut pool_blob)?;
                        pool_offsets.push(pool_blob.len());
                        pool_flags.push(if u_flag { 1 } else { 0 });
                        i = obj_end;
                    } else {
                        // 非对象元素与 Python `if isinstance(o, dict)` 一致直接跳过
                        i = skip_value(input, i)?;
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
            found_span = Some((arr_start, i));
        } else {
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

    // 顶层 JSON 末尾只允许存在空白
    if skip_ws(input, i) != input.len() {
        return None;
    }

    let (arr_start, arr_end) = found_span?;
    let mut trimmed_json = Vec::with_capacity(input.len() - (arr_end - arr_start) + 4);
    trimmed_json.extend_from_slice(&input[..arr_start]);
    trimmed_json.extend_from_slice(b"null");
    trimmed_json.extend_from_slice(&input[arr_end..]);

    Some(ProjectSplitOut {
        trimmed_json,
        pool_blob,
        pool_offsets,
        pool_flags,
    })
}
