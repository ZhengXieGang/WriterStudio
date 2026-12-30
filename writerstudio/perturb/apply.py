"""把扰动参数应用到任意文档对象（统一入口）。

不同来源的对象，扰动参数存放位置不同：

    * ``text``         → ``TextSpec.perturb``（排版时逐字扰动）
    * ``markdown``     → ``source.data["perturb"]``
    * ``equation``     → ``source.data["perturb"]``（重建时施加）
    * ``latex``        → ``source.data["perturb"]``
    * ``svg``          → ``source.data["perturb"]``（另有独立的线条抖动参数）
    * 静态/自由矢量对象 → ``source.data["base_strokes"]`` + ``data["perturb"]``

统一只对外暴露 :func:`apply_perturb` 与 :func:`resolve_perturb`：前者写入参数
并立即重算笔画，后者只读取当前参数（用于面板回填）。这样「矢量线条也能被随机
扰动、并设置扰动强度」就和文本走同一条路径。
"""

from __future__ import annotations

from typing import Any, Optional

from ..core.document import DocumentObject
from ..core.strokes import ROLE_GLYPH, Stroke
from .engine import perturb_strokes
from .params import PerturbParams

# 这些来源的扰动直接由各自的构建器（按 source 重建）负责
_CONTENT_KINDS = {"markdown", "equation", "latex", "svg", "tikz", "pdf", "dxf"}
_TEXT_KIND = "text"
# 原始笔画缓存的键名（仅静态/矢量对象使用）
BASE_STROKES_KEY = "base_strokes"


# ---------------------------------------------------------------------------
# 笔画 ↔ 可序列化数据
# ---------------------------------------------------------------------------
def _strokes_to_data(strokes: list[Stroke]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for s in strokes:
        d: dict[str, Any] = {
            "pts": [[float(x), float(y)] for x, y in s.points],
            "closed": bool(s.closed),
        }
        if s.role and s.role != "glyph":
            d["role"] = str(s.role)
        if s.group is not None:
            d["group"] = int(s.group)
        if s.widths is not None and len(s.widths) == len(s.points):
            d["widths"] = [float(w) for w in s.widths]
        out.append(d)
    return out


def _strokes_from_data(data: list) -> list[Stroke]:
    out: list[Stroke] = []
    for d in data or []:
        try:
            pts = [(float(p[0]), float(p[1])) for p in d.get("pts", [])]
        except (TypeError, ValueError, AttributeError):
            continue
        raw_ws = d.get("widths")
        if raw_ws is None:
            raw_ws = d.get("widths_mm")
        ws = None
        if isinstance(raw_ws, list) and len(raw_ws) == len(pts):
            try:
                ws = [float(w) for w in raw_ws]
            except (TypeError, ValueError):
                ws = None
        role = str(d.get("role", "glyph") or "glyph")
        raw_group = d.get("group")
        try:
            group = int(raw_group) if raw_group is not None else None
        except (TypeError, ValueError):
            group = None
        out.append(Stroke(pts, bool(d.get("closed", False)), role=role, group=group, widths=ws))
    return out


# ---------------------------------------------------------------------------
# 支持性判断
# ---------------------------------------------------------------------------
def supports_perturb(obj: DocumentObject) -> bool:
    """该对象是否支持扰动（参考层不是对象，不在此列）。"""
    return obj.source.kind in (_CONTENT_KINDS | {_TEXT_KIND, "static", "freehand"})


def resolve_perturb(obj: DocumentObject) -> Optional[PerturbParams]:
    """读取对象当前的扰动参数；不支持则返回 None。"""
    kind = obj.source.kind
    if kind == _TEXT_KIND:
        from ..fonts.builder import TextSpec
        try:
            return TextSpec.from_data(obj.source.data).perturb
        except Exception:
            return None
    if kind in _CONTENT_KINDS or kind in ("static", "freehand"):
        return PerturbParams.from_data(obj.source.data.get("perturb"))
    return None


def object_reference_size(obj: DocumentObject) -> float:
    """对象几何特征尺寸(mm)（包围盒较短边，用于兼容外部尺寸估算）。"""
    box = obj.local_bbox()
    if box.is_empty:
        return 10.0
    return max(1.0, min(box.width, box.height) or max(box.width, box.height))


def object_perturb_size_hint(obj: DocumentObject) -> float:
    """返回换算扰动预设所用的字号/尺度提示(mm)。

    * 纯文本 / Markdown / 公式：取真实正文字号，绝不拿整张表格或整页的
      包围盒短边充当字号（否则 80mm 高表格会把 4mm 表格字笔画抖散）。
    * LaTeX / TikZ / PDF：取内容参考字号（6mm），避免大画幅把字符/笔画
      扰动放大到失真。
    * 纯矢量图形（SVG / DXF / static / freehand）：取稳定参考尺度 10mm；
      图形线条起伏本身是物理绝对毫米量，不随画幅盲目放大。
    """
    kind = obj.source.kind
    data = obj.source.data or {}
    if kind == _TEXT_KIND:
        try:
            from ..fonts.builder import TextSpec
            return max(1.0, float(TextSpec.from_data(data).size))
        except Exception:
            return 10.0
    if kind == "markdown":
        try:
            st = data.get("style") or {}
            return max(1.0, float(st.get("size", 4.0) or 4.0))
        except Exception:
            return 4.0
    if kind == "equation":
        try:
            return max(1.0, float(data.get("size", 5.0) or 5.0))
        except Exception:
            return 5.0
    if kind in ("latex", "tikz", "pdf"):
        return 6.0
    return 10.0


def _has_glyph_strokes(obj: DocumentObject) -> bool:
    """检查对象是否包含字形笔画（优先读未抽稀渲染缓存，避免旧存档丢失 role）。"""
    cached = obj.meta.get("render_cache") if isinstance(obj.meta, dict) else None
    if isinstance(cached, dict) and isinstance(cached.get("strokes"), list):
        return any(s.role == ROLE_GLYPH for s in cached["strokes"])
    return any(s.role == ROLE_GLYPH for s in obj.local_strokes)


def perturb_mode_for_object(obj: DocumentObject) -> str:
    """判断对象适用的扰动面板展示模式：``'text'`` / ``'vector'`` / ``'strokes'`` / ``'all'``。

    * ``text``：纯文本对象（走 ``perturb_layout``，无图形结构线，隐藏「线条手绘」分组）。
    * ``vector``：纯矢量图形（无字形笔画，隐藏字符/行/基线分组并将线条置顶，
      由顶部预设直接控制）。
    * ``strokes``：含文字的笔画级混合对象（公式、LaTeX、含重排文字的 PDF/TikZ；
      当前走 ``perturb_strokes``，不读取字符/行级参数，故隐藏无效的字符/行/基线分组，
      但保留「线条手绘」独立档位以便文字笔画与图形线条分开调）。
    * ``all``：完整混合排版对象（Markdown 正文与表格；文字走 ``perturb_layout``，
      表格线走 ``perturb_strokes``，全部参数生效并带独立线条档位）。
    """
    kind = obj.source.kind
    if kind == _TEXT_KIND:
        return "text"
    if kind == "markdown":
        return "all"
    if kind in ("svg", "dxf", "static", "freehand"):
        return "vector"
    if kind in ("equation", "latex"):
        return "strokes"
    if kind == "pdf":
        if (obj.source.data or {}).get("text_mode") == "none":
            return "vector"
        return "strokes" if _has_glyph_strokes(obj) else "vector"
    if kind == "tikz":
        return "strokes" if _has_glyph_strokes(obj) else "vector"
    return "all"


# ---------------------------------------------------------------------------
# 应用
# ---------------------------------------------------------------------------
def apply_perturb(obj: DocumentObject, params: PerturbParams, manager=None) -> bool:
    """把扰动参数写入对象并立即重算笔画；返回是否成功。

    * 文本走排版扰动（三级扰动，逐字处理）。
    * 富内容（Markdown/公式/LaTeX/SVG）写回 source 后按源重建。
    * 静态/矢量对象：首次调用把当前笔画存为「原始笔画」，之后每次都基于原始
      笔画重算，因此可反复调强度、换种子而**不累积失真**。
    """
    kind = obj.source.kind
    if kind == _TEXT_KIND:
        from ..fonts.builder import set_perturb
        return set_perturb(obj, params, manager)

    if kind in _CONTENT_KINDS:
        from ..content.builder import regenerate_content_object
        old = obj.source.data.get("perturb")
        obj.source.data["perturb"] = params.to_data()
        try:
            regenerate_content_object(obj, manager)
        except Exception:
            # 重建失败：回滚参数，保持「参数 ↔ 笔画」一致
            if old is None:
                obj.source.data.pop("perturb", None)
            else:
                obj.source.data["perturb"] = old
            return False
        return True

    if kind in ("static", "freehand"):
        data = obj.source.data
        if BASE_STROKES_KEY not in data:
            data[BASE_STROKES_KEY] = _strokes_to_data(obj.local_strokes)
        base = _strokes_from_data(data[BASE_STROKES_KEY])
        data["perturb"] = params.to_data()
        obj.local_strokes = (perturb_strokes(base, params)
                             if params.is_active() else [s.clone() for s in base])
        return True

    return False


def reseed_one(obj: DocumentObject, manager=None) -> bool:
    """就地为对象换一个随机种子（保留其它扰动参数）并立即重算笔画。

    ``resolve_perturb`` 返回的是参数副本，必须经 :func:`apply_perturb`
    写回 source 才会生效（否则只是改了副本，对象毫无变化）。
    """
    p = resolve_perturb(obj)
    if p is None:
        return False
    p.seed = (p.seed * 1103515245 + 12345) % (2 ** 31)
    return apply_perturb(obj, p, manager)
