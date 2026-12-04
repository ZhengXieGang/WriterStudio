//! 笔画几何网格与空间分块索引。

/// 单条笔画在点数组中的切片范围。
#[derive(Clone, Copy, Debug)]
pub struct StrokeSpan {
    pub start: u32,
    pub len: u32,
    pub closed: bool,
}

/// 局部空间分块：预存精确本地坐标 AABB，用于视口粗裁剪与命中过滤。
#[derive(Clone, Copy, Debug)]
pub struct Chunk {
    pub stroke_start: usize,
    pub stroke_end: usize,
    pub min_x: f32,
    pub min_y: f32,
    pub max_x: f32,
    pub max_y: f32,
    pub point_count: usize,
}

/// 不可变笔画网格：一次构建、多次实时光栅化与命中查询。
pub struct StrokeMesh {
    pub points: Vec<[f32; 2]>,
    pub strokes: Vec<StrokeSpan>,
    pub chunks: Vec<Chunk>,
    pub bbox: Option<[f32; 4]>,
    pub total_points: usize,
}

const CHUNK_MAX_STROKES: usize = 64;
const CHUNK_MAX_POINTS: usize = 512;

impl StrokeMesh {
    /// 从平铺顶点坐标 `[x0, y0, x1, y1, ...]`、每条笔画点数与闭合标记构建网格。
    pub fn from_raw(
        points_xy: &[f32],
        stroke_lens: &[u32],
        stroke_closed: &[u8],
    ) -> Result<Self, &'static str> {
        if points_xy.len() % 2 != 0 {
            return Err("points_xy 长度必须为偶数");
        }
        if stroke_lens.len() != stroke_closed.len() {
            return Err("stroke_lens 与 stroke_closed 长度不一致");
        }

        let total_pts_in = points_xy.len() / 2;
        let expected_pts: usize = stroke_lens.iter().map(|&n| n as usize).sum();
        if expected_pts != total_pts_in {
            return Err("stroke_lens 总和与顶点数量不匹配");
        }

        let mut points = Vec::with_capacity(total_pts_in);
        for pair in points_xy.chunks_exact(2) {
            points.push([pair[0], pair[1]]);
        }

        let mut strokes = Vec::with_capacity(stroke_lens.len());
        let mut cursor: usize = 0;
        let mut g_min_x = f32::INFINITY;
        let mut g_min_y = f32::INFINITY;
        let mut g_max_x = f32::NEG_INFINITY;
        let mut g_max_y = f32::NEG_INFINITY;
        let mut any_valid = false;

        for (&len_u32, &closed_u8) in stroke_lens.iter().zip(stroke_closed.iter()) {
            let len = len_u32 as usize;
            strokes.push(StrokeSpan {
                start: cursor as u32,
                len: len_u32,
                closed: closed_u8 != 0,
            });
            for &[x, y] in &points[cursor..cursor + len] {
                if x.is_finite() && y.is_finite() {
                    if x < g_min_x {
                        g_min_x = x;
                    }
                    if y < g_min_y {
                        g_min_y = y;
                    }
                    if x > g_max_x {
                        g_max_x = x;
                    }
                    if y > g_max_y {
                        g_max_y = y;
                    }
                    any_valid = true;
                }
            }
            cursor += len;
        }

        let bbox = if any_valid {
            Some([g_min_x, g_min_y, g_max_x, g_max_y])
        } else {
            None
        };

        // 按最大笔画数与最大点数切分 Chunk
        let mut chunks = Vec::new();
        let mut c_start = 0usize;
        let mut c_pts = 0usize;
        let mut c_min_x = f32::INFINITY;
        let mut c_min_y = f32::INFINITY;
        let mut c_max_x = f32::NEG_INFINITY;
        let mut c_max_y = f32::NEG_INFINITY;
        let mut c_valid = false;

        for (idx, span) in strokes.iter().enumerate() {
            let s = span.start as usize;
            let l = span.len as usize;
            let mut s_min_x = f32::INFINITY;
            let mut s_min_y = f32::INFINITY;
            let mut s_max_x = f32::NEG_INFINITY;
            let mut s_max_y = f32::NEG_INFINITY;
            let mut s_valid = false;
            for &[x, y] in &points[s..s + l] {
                if x.is_finite() && y.is_finite() {
                    s_min_x = s_min_x.min(x);
                    s_min_y = s_min_y.min(y);
                    s_max_x = s_max_x.max(x);
                    s_max_y = s_max_y.max(y);
                    s_valid = true;
                }
            }

            if idx > c_start
                && ((idx - c_start) >= CHUNK_MAX_STROKES || c_pts + l > CHUNK_MAX_POINTS)
            {
                if c_valid {
                    chunks.push(Chunk {
                        stroke_start: c_start,
                        stroke_end: idx,
                        min_x: c_min_x,
                        min_y: c_min_y,
                        max_x: c_max_x,
                        max_y: c_max_y,
                        point_count: c_pts,
                    });
                }
                c_start = idx;
                c_pts = 0;
                c_min_x = f32::INFINITY;
                c_min_y = f32::INFINITY;
                c_max_x = f32::NEG_INFINITY;
                c_max_y = f32::NEG_INFINITY;
                c_valid = false;
            }

            if s_valid {
                c_min_x = c_min_x.min(s_min_x);
                c_min_y = c_min_y.min(s_min_y);
                c_max_x = c_max_x.max(s_max_x);
                c_max_y = c_max_y.max(s_max_y);
                c_valid = true;
            }
            c_pts += l;
        }

        if c_start < strokes.len() && c_valid {
            chunks.push(Chunk {
                stroke_start: c_start,
                stroke_end: strokes.len(),
                min_x: c_min_x,
                min_y: c_min_y,
                max_x: c_max_x,
                max_y: c_max_y,
                point_count: c_pts,
            });
        }

        Ok(Self {
            points,
            strokes,
            chunks,
            bbox,
            total_points: total_pts_in,
        })
    }

    /// 精确本地坐标命中测试：点到任意笔画折线（含闭合边）的距离是否 `<= radius`。
    pub fn hit_test(&self, x: f32, y: f32, radius: f32) -> bool {
        if !x.is_finite() || !y.is_finite() || !radius.is_finite() || radius < 0.0 {
            return false;
        }
        let Some([gx0, gy0, gx1, gy1]) = self.bbox else {
            return false;
        };
        if x < gx0 - radius || x > gx1 + radius || y < gy0 - radius || y > gy1 + radius {
            return false;
        }

        let r2 = (radius as f64) * (radius as f64);
        let px = x as f64;
        let py = y as f64;

        for chunk in &self.chunks {
            if x < chunk.min_x - radius
                || x > chunk.max_x + radius
                || y < chunk.min_y - radius
                || y > chunk.max_y + radius
            {
                continue;
            }
            for span in &self.strokes[chunk.stroke_start..chunk.stroke_end] {
                let len = span.len as usize;
                if len == 0 {
                    continue;
                }
                let pts = &self.points[span.start as usize..span.start as usize + len];
                if len == 1 {
                    let dx = px - pts[0][0] as f64;
                    let dy = py - pts[0][1] as f64;
                    if dx * dx + dy * dy <= r2 {
                        return true;
                    }
                    continue;
                }
                for seg in pts.windows(2) {
                    if point_seg_dist2(px, py, seg[0], seg[1]) <= r2 {
                        return true;
                    }
                }
                if span.closed && len >= 2 {
                    if point_seg_dist2(px, py, pts[len - 1], pts[0]) <= r2 {
                        return true;
                    }
                }
            }
        }
        false
    }
}

#[inline]
fn point_seg_dist2(px: f64, py: f64, a: [f32; 2], b: [f32; 2]) -> f64 {
    let ax = a[0] as f64;
    let ay = a[1] as f64;
    let bx = b[0] as f64;
    let by = b[1] as f64;
    let dx = bx - ax;
    let dy = by - ay;
    let len2 = dx * dx + dy * dy;
    if len2 <= 1e-18 {
        let ex = px - ax;
        let ey = py - ay;
        return ex * ex + ey * ey;
    }
    let t = ((px - ax) * dx + (py - ay) * dy) / len2;
    let tc = t.clamp(0.0, 1.0);
    let qx = ax + tc * dx;
    let qy = ay + tc * dy;
    let ex = px - qx;
    let ey = py - qy;
    ex * ex + ey * ey
}
