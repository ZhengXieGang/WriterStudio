//! 空间网格加速的贪心最近邻笔序优化（与 `path_optimizer.py` 语义严格一致）。

use std::collections::HashMap;

#[derive(Clone, Copy)]
struct GridItem {
    x: f64,
    y: f64,
    idx: u32,
    rev: u8,
}

#[inline]
fn dist2(ax: f64, ay: f64, bx: f64, by: f64) -> f64 {
    let dx = ax - bx;
    let dy = ay - by;
    dx * dx + dy * dy
}

#[inline]
fn key_for(x: f64, y: f64, inv_cell: f64) -> (i64, i64) {
    ((x * inv_cell).floor() as i64, (y * inv_cell).floor() as i64)
}

#[inline]
fn is_better(
    d2: f64,
    item: GridItem,
    best_d2: f64,
    best_item: Option<GridItem>,
) -> bool {
    if d2 < best_d2 {
        return true;
    }
    if d2 == best_d2 {
        if let Some(b) = best_item {
            return (item.idx, item.rev) < (b.idx, b.rev);
        }
        return true;
    }
    false
}

fn choose_cell_size(starts: &[f64], ends: &[f64], allow_reverse: bool) -> f64 {
    let n_strokes = starts.len() / 2;
    if n_strokes == 0 {
        return 1.0;
    }
    let mut min_x = f64::INFINITY;
    let mut max_x = f64::NEG_INFINITY;
    let mut min_y = f64::INFINITY;
    let mut max_y = f64::NEG_INFINITY;
    let mut pt_count = 0usize;

    for pair in starts.chunks_exact(2) {
        min_x = min_x.min(pair[0]);
        max_x = max_x.max(pair[0]);
        min_y = min_y.min(pair[1]);
        max_y = max_y.max(pair[1]);
        pt_count += 1;
    }
    if allow_reverse {
        for pair in ends.chunks_exact(2) {
            min_x = min_x.min(pair[0]);
            max_x = max_x.max(pair[0]);
            min_y = min_y.min(pair[1]);
            max_y = max_y.max(pair[1]);
            pt_count += 1;
        }
    }

    let n = pt_count.max(1) as f64;
    let w = max_x - min_x;
    let h = max_y - min_y;
    let cell = ((w * h).max(0.0) / n).sqrt() * 1.5;
    let cell2 = (w + h) / (2.0 * n.sqrt() + 1.0);
    cell.max(cell2).max(1e-6)
}

/// 执行贪心最近邻笔序规划。
///
/// `starts` 与 `ends` 长度为 `2 * n`；输出 `out_indices` 与 `out_reversed` 长度为 `n`。
pub fn optimize_order_grid(
    starts: &[f64],
    ends: &[f64],
    start_pt: [f64; 2],
    allow_reverse: bool,
    out_indices: &mut [u32],
    out_reversed: &mut [u8],
) -> Result<(), &'static str> {
    if starts.len() != ends.len() || starts.len() % 2 != 0 {
        return Err("starts/ends 长度非法");
    }
    let n = starts.len() / 2;
    if out_indices.len() != n || out_reversed.len() != n {
        return Err("输出缓冲区长度不足");
    }
    if n == 0 {
        return Ok(());
    }

    if !start_pt[0].is_finite() || !start_pt[1].is_finite() {
        return Err("起始点坐标非有限");
    }
    if starts.iter().any(|v| !v.is_finite()) || ends.iter().any(|v| !v.is_finite()) {
        return Err("端点数组包含非有限坐标");
    }
    let cell = choose_cell_size(starts, ends, allow_reverse);
    let inv_cell = 1.0 / cell;

    let mut buckets: HashMap<(i64, i64), Vec<GridItem>> = HashMap::with_capacity(n);
    let mut kmin = (i64::MAX, i64::MAX);
    let mut kmax = (i64::MIN, i64::MIN);
    let mut count = 0usize;

    let mut add_item = |x: f64, y: f64, idx: u32, rev: u8| {
        let key = key_for(x, y, inv_cell);
        kmin = (kmin.0.min(key.0), kmin.1.min(key.1));
        kmax = (kmax.0.max(key.0), kmax.1.max(key.1));
        buckets
            .entry(key)
            .or_default()
            .push(GridItem { x, y, idx, rev });
        count += 1;
    };

    for i in 0..n {
        let sx = starts[2 * i];
        let sy = starts[2 * i + 1];
        add_item(sx, sy, i as u32, 0);
        if allow_reverse {
            let ex = ends[2 * i];
            let ey = ends[2 * i + 1];
            add_item(ex, ey, i as u32, 1);
        }
    }

    let mut used = vec![false; n];
    let mut cur = start_pt;
    let mut out_pos = 0usize;

    let remove_item = |buckets: &mut HashMap<(i64, i64), Vec<GridItem>>,
                       count: &mut usize,
                       x: f64,
                       y: f64,
                       idx: u32,
                       rev: u8| {
        let key = key_for(x, y, inv_cell);
        let mut empty = false;
        if let Some(b) = buckets.get_mut(&key) {
            if let Some(pos) = b.iter().position(|it| it.idx == idx && it.rev == rev) {
                b.remove(pos);
                *count -= 1;
            }
            empty = b.is_empty();
        }
        if empty {
            buckets.remove(&key);
        }
    };

    while out_pos < n && count > 0 {
        let (cx, cy) = key_for(cur[0], cur[1], inv_cell);
        let k_lim = (cx.saturating_sub(kmin.0))
            .max(kmax.0.saturating_sub(cx))
            .max(cy.saturating_sub(kmin.1))
            .max(kmax.1.saturating_sub(cy));
        let mut best_item: Option<GridItem> = None;
        let mut best_d2 = f64::INFINITY;
        let mut k: i64 = 0;

        while k <= k_lim + 1 {
            if k == 0 {
                if let Some(b) = buckets.get(&(cx, cy)) {
                    for &item in b {
                        let d2 = dist2(cur[0], cur[1], item.x, item.y);
                        if is_better(d2, item, best_d2, best_item) {
                            best_d2 = d2;
                            best_item = Some(item);
                        }
                    }
                }
            } else {
                for dx in -k..=k {
                    for ky in [cy - k, cy + k] {
                        if let Some(b) = buckets.get(&(cx + dx, ky)) {
                            for &item in b {
                                let d2 = dist2(cur[0], cur[1], item.x, item.y);
                                if is_better(d2, item, best_d2, best_item) {
                                    best_d2 = d2;
                                    best_item = Some(item);
                                }
                            }
                        }
                    }
                }
                for dy in (-k + 1)..k {
                    for kx in [cx - k, cx + k] {
                        if let Some(b) = buckets.get(&(kx, cy + dy)) {
                            for &item in b {
                                let d2 = dist2(cur[0], cur[1], item.x, item.y);
                                if is_better(d2, item, best_d2, best_item) {
                                    best_d2 = d2;
                                    best_item = Some(item);
                                }
                            }
                        }
                    }
                }
            }

            let bound = (k as f64) * cell;
            if best_d2 <= bound * bound {
                break;
            }
            k += 1;
            if k > 64 {
                for b in buckets.values() {
                    for &item in b {
                        let d2 = dist2(cur[0], cur[1], item.x, item.y);
                        if is_better(d2, item, best_d2, best_item) {
                            best_d2 = d2;
                            best_item = Some(item);
                        }
                    }
                }
                break;
            }
        }

        let Some(chosen) = best_item else {
            break;
        };
        let i = chosen.idx as usize;
        if used[i] {
            continue;
        }
        used[i] = true;

        let sx = starts[2 * i];
        let sy = starts[2 * i + 1];
        let ex = ends[2 * i];
        let ey = ends[2 * i + 1];
        remove_item(&mut buckets, &mut count, sx, sy, chosen.idx, 0);
        if allow_reverse {
            remove_item(&mut buckets, &mut count, ex, ey, chosen.idx, 1);
        }

        out_indices[out_pos] = chosen.idx;
        out_reversed[out_pos] = chosen.rev;
        out_pos += 1;
        cur = if chosen.rev == 1 { [sx, sy] } else { [ex, ey] };
    }

    Ok(())
}

/// 相接笔画合并输出（仅处理开放笔画，保持与 Python `_merge_touching` 完全一致）。
pub struct MergeTouchingOut {
    pub chain_offsets: Vec<u32>,
    pub member_indices: Vec<u32>,
    pub member_reversed: Vec<u8>,
}

/// 按小容差把首尾相接的开放笔画合并为连续链（输入应全部为开放笔画）。
pub fn merge_touching_grid(
    starts: &[f64],
    ends: &[f64],
    tolerance: f64,
) -> Result<MergeTouchingOut, &'static str> {
    if starts.len() != ends.len() || starts.len() % 2 != 0 {
        return Err("starts/ends 长度非法");
    }
    let n = starts.len() / 2;
    if n == 0 || !tolerance.is_finite() || tolerance <= 0.0
        || starts.iter().any(|v| !v.is_finite())
        || ends.iter().any(|v| !v.is_finite())
    {
        return Ok(MergeTouchingOut {
            chain_offsets: (0..=n).map(|i| i as u32).collect(),
            member_indices: (0..n).map(|i| i as u32).collect(),
            member_reversed: vec![0u8; n],
        });
    }

    let cell = choose_cell_size(starts, ends, true);
    let inv_cell = 1.0 / cell;
    let mut buckets: HashMap<(i64, i64), Vec<GridItem>> = HashMap::with_capacity(n);

    for i in 0..n {
        let sx = starts[2 * i];
        let sy = starts[2 * i + 1];
        let ex = ends[2 * i];
        let ey = ends[2 * i + 1];
        buckets
            .entry(key_for(sx, sy, inv_cell))
            .or_default()
            .push(GridItem {
                x: sx,
                y: sy,
                idx: i as u32,
                rev: 0,
            });
        buckets
            .entry(key_for(ex, ey, inv_cell))
            .or_default()
            .push(GridItem {
                x: ex,
                y: ey,
                idx: i as u32,
                rev: 1,
            });
    }

    let mut used = vec![false; n];
    let remove_item = |buckets: &mut HashMap<(i64, i64), Vec<GridItem>>,
                       x: f64,
                       y: f64,
                       idx: u32,
                       rev: u8| {
        let key = key_for(x, y, inv_cell);
        let mut empty = false;
        if let Some(b) = buckets.get_mut(&key) {
            if let Some(pos) = b.iter().position(|it| it.idx == idx && it.rev == rev) {
                b.remove(pos);
            }
            empty = b.is_empty();
        }
        if empty {
            buckets.remove(&key);
        }
    };

    let mut chain_offsets = Vec::with_capacity(n + 1);
    chain_offsets.push(0u32);
    let mut member_indices = Vec::with_capacity(n);
    let mut member_reversed = Vec::with_capacity(n);

    let tol2 = tolerance * tolerance;
    let r = (tolerance * inv_cell).floor() as i64 + 1;
    let full_scan_threshold = 9 * buckets.len().max(1);

    for i in 0..n {
        if used[i] {
            continue;
        }
        used[i] = true;
        remove_item(&mut buckets, starts[2 * i], starts[2 * i + 1], i as u32, 0);
        remove_item(&mut buckets, ends[2 * i], ends[2 * i + 1], i as u32, 1);

        member_indices.push(i as u32);
        member_reversed.push(0);
        let mut tail = [ends[2 * i], ends[2 * i + 1]];

        loop {
            let mut best: Option<(u32, u8)> = None;
            let side = (2 * r + 1) as usize;
            if side.saturating_mul(side) > full_scan_threshold {
                for b in buckets.values() {
                    for &item in b {
                        if dist2(tail[0], tail[1], item.x, item.y) <= tol2 {
                            let cand = (item.idx, item.rev);
                            if best.map_or(true, |b| cand < b) {
                                best = Some(cand);
                            }
                        }
                    }
                }
            } else {
                let (cx, cy) = key_for(tail[0], tail[1], inv_cell);
                for gx in (cx - r)..=(cx + r) {
                    for gy in (cy - r)..=(cy + r) {
                        if let Some(b) = buckets.get(&(gx, gy)) {
                            for &item in b {
                                if dist2(tail[0], tail[1], item.x, item.y) <= tol2 {
                                    let cand = (item.idx, item.rev);
                                    if best.map_or(true, |b| cand < b) {
                                        best = Some(cand);
                                    }
                                }
                            }
                        }
                    }
                }
            }

            let Some((j, is_end)) = best else {
                break;
            };
            let ju = j as usize;
            used[ju] = true;
            let jsx = starts[2 * ju];
            let jsy = starts[2 * ju + 1];
            let jex = ends[2 * ju];
            let jey = ends[2 * ju + 1];
            remove_item(&mut buckets, jsx, jsy, j, 0);
            remove_item(&mut buckets, jex, jey, j, 1);

            member_indices.push(j);
            member_reversed.push(is_end);
            tail = if is_end != 0 { [jsx, jsy] } else { [jex, jey] };
        }

        chain_offsets.push(member_indices.len() as u32);
    }

    Ok(MergeTouchingOut {
        chain_offsets,
        member_indices,
        member_reversed,
    })
}
