"""把文本构建为文档对象（连接字体系统、扰动引擎与文档模型）。

对象本地坐标以排版起点 (0,0) 为基准，页面位置由对象的 ``transform`` 决定，
从而「内容编辑」（改文字/字体/扰动）与「自由编辑」（移动/缩放）互不干扰。

渲染管道：``TextSpec`` → 排版(``layout_text``) → 手写扰动(``perturb_layout``) → 笔画。
``TextSpec.perturb`` 为空或未启用时，直接使用排版笔画（即 P2 的纯净输出）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from ..core.document import DocumentObject, SourceSpec
from ..core.geometry import AffineTransform
from ..core.strokes import Stroke
from ..perturb.engine import PerturbResult, perturb_layout
from ..perturb.params import PerturbParams
from .layout import (ALIGN_CENTER, ALIGN_LEFT, ALIGN_RIGHT, DEFAULT_FONT_SEED,
                     DIR_H, TextLayout, TextStyle, frame_box, layout_text)
from .manager import FontManager
from .model import FontFamily

SOURCE_KIND_TEXT = "text"
#: source.data 中持久保存用户/AI 显式设置的自定义对象名（防二次编辑被默认名冲毁）
CUSTOM_NAME_KEY = "custom_name"


def is_pua_char(ch: str) -> bool:
    """判断字符是否位于 Unicode 私有使用区（PUA：BMP / 补充 A / 补充 B）。"""
    if not ch:
        return False
    cp = ord(ch)
    return (
        (0xE000 <= cp <= 0xF8FF)
        or (0xF0000 <= cp <= 0xFFFFD)
        or (0x100000 <= cp <= 0x10FFFD)
    )


def sanitize_display_name(text: str) -> str:
    """过滤对象显示名中的 PUA 私有区字符与控制字符，避免 UI 列表出现豆腐块乱码。

    仅用于对象列表/摘要等界面展示，绝不修改 ``TextSpec.text`` 原始内容。
    """
    if not text:
        return ""
    cleaned = "".join(
        ch for ch in text
        if not is_pua_char(ch) and (ord(ch) >= 0x20 or ch in "\t")
    )
    return " ".join(cleaned.split())


@dataclass
class TextSpec:
    """文本对象的源参数（可序列化，供撤销/存档/重新生成）。"""

    text: str = ""
    font_names: list[str] = field(default_factory=list)  # 回退链（按优先级）
    size: float = 10.0
    line_spacing: float = 1.4
    char_spacing: float = 0.0
    align: str = ALIGN_LEFT
    perturb: PerturbParams = field(default_factory=PerturbParams)
    # -- 多字体高级选项 --
    font_weights: dict[str, float] = field(default_factory=dict)  # 字体名 → 权重
    random_fonts: bool = False          # 同可绘字体间按权重随机
    fallback_font: str = ""             # 兜底字体（链中全缺该字时使用）
    font_seed: int = DEFAULT_FONT_SEED  # 字体随机分配种子（可重摇）
    # -- 书写方向与词距 --
    direction: str = DIR_H              # h=横向 / v-rl=竖排右→左 / v-lr=竖排左→右
    word_space: float = 100.0           # 空格宽度百分比（100=字体步距）
    word_space_random: float = 0.0      # 空格宽度随机幅度（±%）
    # 文本框宽度(mm)：>0 时按宽度自动换行；0 = 不限宽。画布上的文本框
    # 右缘手柄与属性面板都会改这个值。
    frame_width: float = 0.0
    # 绝对固定行距(mm)：>0 时直接按该固定基线间距排版，覆盖 line_spacing
    fixed_line_height: float = 0.0
    # 文本框高度上限(mm)：>0 时超出高度截断并记录溢出位置
    frame_height: float = 0.0
    # 文本框串联接力链 ID 与序号（同 ID 节点按 flow_index 顺序接力排版）
    flow_id: str = ""
    flow_index: int = 0
    # 逐字符字体覆盖：字符 → {"font": 字体名, "scale": 可选缩放}。
    # 为指定字符设置另一套字体（如个别符号用符号字体），排版时最优先。
    char_overrides: dict[str, dict] = field(default_factory=dict)

    def to_style(self) -> TextStyle:
        return TextStyle(size=self.size, line_spacing=self.line_spacing,
                         char_spacing=self.char_spacing, align=self.align,
                         random_fonts=self.random_fonts,
                         font_weights=dict(self.font_weights),
                         direction=self.direction,
                         word_space=self.word_space,
                         word_space_random=self.word_space_random,
                         frame_width=self.frame_width,
                         fixed_line_height=self.fixed_line_height,
                         frame_height=self.frame_height,
                         char_overrides={k: dict(v)
                                         for k, v in self.char_overrides.items()})

    def clone(self) -> TextSpec:
        # 关键字构造：字段众多且含列表/字典，位置传参一旦与 dataclass
        # 字段顺序错位就会静默串位
        return TextSpec(
            text=self.text,
            font_names=list(self.font_names),
            size=self.size,
            line_spacing=self.line_spacing,
            char_spacing=self.char_spacing,
            align=self.align,
            perturb=self.perturb.clone(),
            font_weights=dict(self.font_weights),
            random_fonts=self.random_fonts,
            fallback_font=self.fallback_font,
            font_seed=self.font_seed,
            direction=self.direction,
            word_space=self.word_space,
            word_space_random=self.word_space_random,
            frame_width=self.frame_width,
            fixed_line_height=self.fixed_line_height,
            frame_height=self.frame_height,
            flow_id=self.flow_id,
            flow_index=self.flow_index,
            char_overrides={k: dict(v) for k, v in self.char_overrides.items()},
        )

    def to_data(self) -> dict[str, Any]:
        return {
            "text": self.text, "font_names": list(self.font_names),
            "size": self.size, "line_spacing": self.line_spacing,
            "char_spacing": self.char_spacing, "align": self.align,
            "perturb": self.perturb.to_data(),
            "font_weights": dict(self.font_weights),
            "random_fonts": bool(self.random_fonts),
            "fallback_font": self.fallback_font,
            "font_seed": int(self.font_seed),
            "direction": self.direction,
            "word_space": float(self.word_space),
            "word_space_random": float(self.word_space_random),
            "frame_width": float(self.frame_width),
            "fixed_line_height": float(self.fixed_line_height),
            "frame_height": float(self.frame_height),
            "flow_id": str(self.flow_id),
            "flow_index": int(self.flow_index),
            "char_overrides": {k: dict(v)
                               for k, v in self.char_overrides.items()},
        }

    @classmethod
    def from_data(cls, data: dict[str, Any]) -> TextSpec:
        raw_weights = data.get("font_weights") or {}
        weights = {}
        if isinstance(raw_weights, dict):
            for k, v in raw_weights.items():
                try:
                    weights[str(k)] = float(v)
                except (TypeError, ValueError):
                    continue
        raw_overrides = data.get("char_overrides") or {}
        overrides: dict[str, dict] = {}
        if isinstance(raw_overrides, dict):
            for k, v in raw_overrides.items():
                if isinstance(v, dict) and v.get("font"):
                    overrides[str(k)] = dict(v)
        return cls(
            text=data.get("text", ""),
            font_names=list(data.get("font_names", [])),
            size=float(data.get("size", 10.0)),
            line_spacing=float(data.get("line_spacing", 1.4)),
            char_spacing=float(data.get("char_spacing", 0.0)),
            align=data.get("align", ALIGN_LEFT),
            perturb=PerturbParams.from_data(data.get("perturb")),
            font_weights=weights,
            random_fonts=bool(data.get("random_fonts", False)),
            fallback_font=str(data.get("fallback_font", "") or ""),
            font_seed=int(data.get("font_seed", DEFAULT_FONT_SEED)),
            direction=str(data.get("direction", DIR_H) or DIR_H),
            word_space=float(data.get("word_space", 100.0)),
            word_space_random=float(data.get("word_space_random", 0.0)),
            frame_width=float(data.get("frame_width", 0.0) or 0.0),
            fixed_line_height=float(data.get("fixed_line_height", 0.0) or 0.0),
            frame_height=float(data.get("frame_height", 0.0) or 0.0),
            flow_id=str(data.get("flow_id", "") or ""),
            flow_index=int(data.get("flow_index", 0) or 0),
            char_overrides=overrides,
        )


def resolve_fonts(spec: TextSpec, manager: FontManager) -> list[FontFamily]:
    """按回退链顺序解析字体；忽略加载失败的项。

    兜底字体（``fallback_font``）若不在链中，会追加到末尾作为最后候选——
    这样「链内互相兜底 + 兜底字体保底」两者同时生效。
    逐字符覆盖（``char_overrides``）用到的字体若不在链中，也追加到
    最末尾：``_pick_font`` 对覆盖字符按名字直取，追加不影响其他字符
    的正常回退顺序。
    """
    names = list(spec.font_names)
    if spec.fallback_font and spec.fallback_font not in names:
        names.append(spec.fallback_font)
    for ov in spec.char_overrides.values():
        n = (ov or {}).get("font")
        if n and n not in names:
            names.append(n)
    fonts: list[FontFamily] = []
    for name in names:
        fam = manager.get(name)
        if fam is not None:
            fonts.append(fam)
    return fonts


def render_text(spec: TextSpec, fonts: Sequence[FontFamily]) -> TextLayout:
    """仅排版（不含扰动）——用于预览与度量。"""
    return layout_text(spec.text, fonts, spec.to_style(), origin=(0.0, 0.0),
                       seed=spec.font_seed)


def render_text_slice(spec: TextSpec, fonts: Sequence[FontFamily],
                      text_override: Optional[str] = None
                      ) -> tuple[list[Stroke], TextLayout, Optional[PerturbResult]]:
    """按指定文本切片（默认 spec.text）排版 + 扰动，返回 (笔画, 排版结果, 扰动结果)。"""
    text = spec.text if text_override is None else text_override
    lay = layout_text(text, fonts, spec.to_style(), origin=(0.0, 0.0),
                      seed=spec.font_seed)
    if spec.perturb.is_active():
        pr = perturb_layout(lay, spec.perturb)
        return pr.strokes, lay, pr
    return lay.strokes(), lay, None


def render_text_strokes(spec: TextSpec, fonts: Sequence[FontFamily]
                        ) -> tuple[list[Stroke], TextLayout, Optional[PerturbResult]]:
    """排版 + 扰动，返回 (笔画, 排版结果, 扰动结果)。"""
    return render_text_slice(spec, fonts)


def _apply_render(obj: DocumentObject, spec: TextSpec,
                  fonts: Sequence[FontFamily],
                  text_override: Optional[str] = None) -> TextLayout:
    strokes, lay, pr = render_text_slice(spec, fonts, text_override=text_override)
    # 手工删除/改动的笔画记录在 source.data 的编辑层里，重排版后需重新施加，
    # 否则一改扰动参数被删的笔画又冒出来（详见 content/stroke_edits.py）
    from ..content.stroke_edits import apply_edits
    obj.local_strokes = apply_edits(strokes, obj.source.data)
    obj.meta["layout"] = lay
    obj.meta["perturb"] = pr
    obj.meta["overflow_index"] = lay.overflow_index
    obj.meta["overflow_text"] = lay.overflow_text
    obj.meta["has_overflow"] = (lay.overflow_index is not None)
    # 文本框几何持久化进 source.data（参与序列化）：meta 不入库，重开文档
    # 时若重新生成失败（缺字体等），画布的文本框/调整框仍能恢复原大小，
    # 不会塌到「无排版结果」的兜底框。与 items.py 保持一致不传 fonts_by_name。
    f = frame_box(lay)
    if f is not None:
        obj.source.data["layout_box"] = [float(v) for v in f]
    else:
        obj.source.data.pop("layout_box", None)
    return lay


def make_text_object(spec: TextSpec, manager: FontManager,
                     name: Optional[str] = None) -> DocumentObject:
    """用字体管理器构建文本对象（源内容已记录，可重复重新生成）。"""
    fonts = resolve_fonts(spec, manager)
    custom_name = sanitize_display_name(name) if isinstance(name, str) else ""
    data = spec.to_data()
    if custom_name:
        data[CUSTOM_NAME_KEY] = custom_name
    obj = DocumentObject(
        name=custom_name or _default_name(spec),
        source=SourceSpec(SOURCE_KIND_TEXT, data),
    )
    _apply_render(obj, spec, fonts)
    return obj


def regenerate_text_object(obj: DocumentObject, manager: FontManager) -> bool:
    """按对象当前的源内容重新生成笔画，保留其 transform。返回是否成功。"""
    if obj.source.kind != SOURCE_KIND_TEXT:
        return False
    spec = TextSpec.from_data(obj.source.data)
    fonts = resolve_fonts(spec, manager)
    _apply_render(obj, spec, fonts)
    return True


def clean_object_name(name: str, fallback: str = "") -> str:
    """清洗对象显示名（去除 PUA 与控制字符）；空或仅剩「文本：」前缀时返回占位名。"""
    disp = sanitize_display_name(name or "")
    if disp in ("", "文本：", "文本:", "Text:", "Text："):
        if fallback:
            return fallback
        from ..i18n import tr
        return tr("文本")
    return disp


def text_layout_box(obj: DocumentObject) -> Optional[tuple[float, float, float, float]]:
    """取得文本对象本地排版框 ``(x0, y_top, x1, y_bottom)``（单一真相源）。

    优先取 ``meta["layout"]``；重开文档后回退到 ``source.data["layout_box"]``。
    对于旧版存档中自由居中/右对齐横排文本硬编码 ``x0 = 0`` 的脏数据，按真实笔画
    包围盒左缘校准，确保选框与对齐/框宽切换位置补偿使用完全一致的几何。
    """
    if obj.source.kind != SOURCE_KIND_TEXT:
        return None
    lay = obj.meta.get("layout")
    f = frame_box(lay) if lay is not None else None
    from_cache = f is None
    if from_cache:
        f = obj.source.data.get("layout_box")
    if f is None:
        return None
    try:
        x0, y_top, x1, y_bottom = (float(v) for v in f)
    except (TypeError, ValueError):
        return None
    if from_cache:
        spec = TextSpec.from_data(obj.source.data)
        if (spec.direction == DIR_H and spec.frame_width <= 0
                and spec.align in (ALIGN_CENTER, ALIGN_RIGHT)):
            bbox = obj.local_bbox()
            if not bbox.is_empty and bbox.x0 < x0 - 0.5:
                x0 = min(x0, float(bbox.x0))
                if spec.align == ALIGN_RIGHT:
                    x1 = max(float(bbox.x1), 0.0)
                else:
                    x1 = max(x1, float(bbox.x1))
    if x1 > x0 and y_top > y_bottom:
        return (x0, y_top, x1, y_bottom)
    return None


def _text_box_x0(obj: DocumentObject) -> Optional[float]:
    """取得文本对象在本地坐标下的文本框左缘 x0（用于对齐/框宽切换时补偿位置）。"""
    if obj.source.kind != SOURCE_KIND_TEXT:
        return None
    spec = TextSpec.from_data(obj.source.data)
    if spec.direction != DIR_H or spec.frame_width > 0:
        return 0.0
    box = text_layout_box(obj)
    if box is not None:
        return float(box[0])
    bbox = obj.local_bbox()
    if not bbox.is_empty:
        return float(bbox.x0)
    return 0.0


def update_text_object(obj: DocumentObject, spec: TextSpec,
                       manager: FontManager,
                       name: Optional[str] = None,
                       *,
                       preserve_position: bool = False) -> None:
    """更新源内容并重新生成（源与笔画同时刷新）。

    文字内容没变（只改字体/字号/字距等）时保留手工笔画编辑层——否则用户
    删掉的笔画会在改字号后又冒出来。文字本身变了则丢弃编辑层（下标已错位，
    沿用会删错笔画）。

    名称规则：
    * 显式传入非空 ``name`` 时，更新并持久化为自定义对象名；
    * 显式传入空串 ``""`` 时，清除自定义对象名并恢复按正文自动生成；
    * 省略 ``name``（``None``）时，若先前已设自定义名则保留不冲毁，否则按新
      正文自动刷新默认名。

    当 ``preserve_position=True`` 且横排对齐方式发生变化或 ``frame_width`` 在
    ``0 ↔ >0`` 之间切换时，会按本地左缘差值补偿 ``obj.transform``，避免视觉
    横移漂移；仅改文字/字号/字距等不触发补偿，以保留原对齐锚点语义。
    """
    from ..content.stroke_edits import KEY as _EDITS_KEY
    old_data = obj.source.data
    old_align = str(old_data.get("align", ALIGN_LEFT) or ALIGN_LEFT)
    old_dir = str(old_data.get("direction", DIR_H) or DIR_H)
    old_fw = float(old_data.get("frame_width", 0.0) or 0.0)
    should_compensate = (
        preserve_position
        and old_dir == DIR_H
        and spec.direction == DIR_H
        and (old_align != spec.align or (old_fw > 0.0) != (spec.frame_width > 0.0))
    )
    old_x0 = _text_box_x0(obj) if should_compensate else None
    # 仅在字形拓扑未变化（同文本、同字体链、同随机种子/权重/单字覆盖）时保留笔画级手工编辑
    _topo_same = (
        old_data.get("text", "") == spec.text
        and list(old_data.get("font_names", ()) or ()) == list(spec.font_names)
        and old_data.get("font_seed", 0) == spec.font_seed
        and bool(old_data.get("random_fonts", False)) == bool(spec.random_fonts)
        and dict(old_data.get("font_weights", {}) or {}) == dict(spec.font_weights)
        and dict(old_data.get("char_overrides", {}) or {}) == dict(spec.char_overrides)
    )
    keep_edits = old_data.get(_EDITS_KEY) if _topo_same else None
    if name is not None:
        custom_name = sanitize_display_name(name) if isinstance(name, str) else ""
    else:
        raw_prev = old_data.get(CUSTOM_NAME_KEY)
        custom_name = sanitize_display_name(raw_prev) if isinstance(raw_prev, str) else ""
    obj.source = SourceSpec(SOURCE_KIND_TEXT, spec.to_data())
    if keep_edits:
        obj.source.data[_EDITS_KEY] = keep_edits
    if custom_name:
        obj.source.data[CUSTOM_NAME_KEY] = custom_name
        obj.name = custom_name
    else:
        obj.name = _default_name(spec)
    fonts = resolve_fonts(spec, manager)
    _apply_render(obj, spec, fonts)
    if should_compensate and old_x0 is not None:
        new_x0 = _text_box_x0(obj)
        if new_x0 is not None and abs(old_x0 - new_x0) > 1e-6:
            obj.transform = obj.transform @ AffineTransform.translate(old_x0 - new_x0, 0.0)


def set_perturb(obj: DocumentObject, params: PerturbParams,
                manager: FontManager) -> bool:
    """仅更新扰动参数并重新渲染（保留文字/字体/transform）。"""
    if obj.source.kind != SOURCE_KIND_TEXT:
        return False
    spec = TextSpec.from_data(obj.source.data)
    spec.perturb = params.clone()
    obj.source.data["perturb"] = spec.perturb.to_data()
    fonts = resolve_fonts(spec, manager)
    _apply_render(obj, spec, fonts)
    return True


def _default_name(spec: TextSpec) -> str:
    """从文本内容提取对象默认显示名，自动过滤 PUA 私有区字符以防乱码。"""
    from ..i18n import tr, trf
    raw = spec.text.strip()
    if not raw:
        return tr("文本")
    first = ""
    for line in raw.splitlines():
        cand = sanitize_display_name(line)
        if cand:
            first = cand
            break
    if first:
        if len(first) > 12:
            first = first[:12] + "…"
        return trf("文本：{v0}", v0=first)
    # 全段文本均为 PUA 变体字符（清洗后无可见常规字符），回退到带字数的可读占位名
    char_count = sum(1 for ch in raw if not ch.isspace())
    return trf("文本（{v0} 字）", v0=char_count) if char_count > 0 else tr("文本")
