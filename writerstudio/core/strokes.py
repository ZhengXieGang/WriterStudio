"""笔画数据模型。

一条 :class:`Stroke` = 一次落笔到抬笔之间的连续轨迹（折线，单位 mm）。
文档中各对象先以「本地笔画」存在，再通过对象的仿射变换映射到页面坐标。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .geometry import BBox, Vec2

# 按毫米换算的最大安全笔速(仅用于估算，P5 机器模块会替换)
DEFAULT_FEED_MM_MIN = 1500.0

#: ``Stroke.role`` 取值：字体字形笔画（线条起伏/弯折不作用于文字）。
ROLE_GLYPH = "glyph"
#: ``Stroke.role`` 取值：结构线/几何笔画——端点和长度本身是图形信息
#: （排版器画的表格网格、分隔线、引述竖线，以及导入的矢量图形：SVG、
#: TikZ、LaTeX 编译产物）。扰动时不做整笔旋转/位移与端点修饰，只叠
#: 线条起伏：前者会把相接的线从接缝处撕开、把精确的图形画歪（见
#: ``perturb.engine``）。
ROLE_STRUCTURE = "structure"


@dataclass
class Stroke:
    """一条连续笔迹（折线）。`closed=True` 表示首尾闭合。

    ``role`` 标记笔画来源，供扰动引擎区分效果作用面：
    ``"glyph"`` = 字体字形笔画（线条起伏/弯折不作用于文字）；
    ``"structure"`` = 结构线/几何笔画（表格网格/分隔线/导入的矢量图形：
    不做整笔刚性变换与端点修饰，只加线条起伏）；
    ``""`` = 未标注（默认，按手写笔画对待，如自由手绘/矢量图）。

    ``group`` 标记笔画所属的**书写分组**（如某个字符/某个对象），
    用于笔序规划时「写完一组再写下一组」，避免全局贪心把书写顺序打乱。
    ``-1`` = 未分组。
    """

    points: list[Vec2] = field(default_factory=list)
    closed: bool = False
    role: str = ""
    group: int = -1

    widths: Optional[list[float]] = None

    def __post_init__(self) -> None:
        # 允许传入元组/列表混合，统一成 list[tuple]
        self.points = [(float(x), float(y)) for x, y in self.points]
        if self.widths is not None:
            ws = [float(w) for w in self.widths]
            self.widths = ws if len(ws) == len(self.points) else None

    @classmethod
    def from_fast(cls, points: list[Vec2], closed: bool = False,
                  role: str = "", group: int = -1,
                  widths: Optional[list[float]] = None) -> Stroke:
        """零校验快速构造（调用方已保证 points 为 list[tuple[float, float]]）。"""
        obj = object.__new__(cls)
        obj.points = points
        obj.closed = closed
        obj.role = role
        obj.group = group
        obj.widths = widths
        return obj

    def __len__(self) -> int:
        return len(self.points)

    @property
    def is_empty(self) -> bool:
        return len(self.points) == 0

    def start(self) -> Vec2:
        return self.points[0]

    def end(self) -> Vec2:
        return self.points[-1]

    def bbox(self) -> BBox:
        return BBox.from_points(self.points)

    def length(self) -> float:
        """折线总长度(mm)。"""
        total = 0.0
        for (x0, y0), (x1, y1) in zip(self.points, self.points[1:]):
            total += math.hypot(x1 - x0, y1 - y0)
        if self.closed and len(self.points) >= 2:
            (x0, y0), (x1, y1) = self.points[-1], self.points[0]
            total += math.hypot(x1 - x0, y1 - y0)
        return total

    def transformed(self, transform) -> Stroke:
        """返回应用仿射变换后的新笔画（依赖 duck typing，避免循环导入）。"""
        new_widths = None
        if self.widths is not None:
            # 笔宽随仿射线性缩放因子（面积开方）同步缩放，避免缩放字号后笔锋比例失真
            det = abs(transform.a * transform.d - transform.b * transform.c)
            scale = math.sqrt(det) if det > 1e-12 else 1.0
            new_widths = [w * scale for w in self.widths]
        return Stroke(transform.apply_many(self.points), self.closed,
                      self.role, self.group, new_widths)

    def reversed(self) -> Stroke:
        """返回方向翻转后的新笔画（同步翻转 points 与 widths）。"""
        new_widths = list(reversed(self.widths)) if self.widths is not None else None
        return Stroke(list(reversed(self.points)), self.closed,
                      self.role, self.group, new_widths)

    def clone(self) -> Stroke:
        new_widths = list(self.widths) if self.widths is not None else None
        return Stroke(list(self.points), self.closed, self.role, self.group,
                      new_widths)


def strokes_bbox(strokes: Iterable[Stroke]) -> BBox:
    box = BBox()
    for s in strokes:
        for p in s.points:
            box.expand(p)
    return box


def total_length(strokes: Iterable[Stroke]) -> float:
    return sum(s.length() for s in strokes)
