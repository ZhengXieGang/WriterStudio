"""AI 排版工具层：MCP 工具的具体实现。

设计要点：

* **坐标语义**：对 AI 一律是「页面左上原点、x 右、y 下、mm」；本模块负责
  与内部「左下原点、y 向上」互转（:func:`_ai_to_page` / :func:`_bbox_to_ai`）。
  对 AI 而言「定位」永远是**对象包围盒左上角**落到 (x, y)——所见即所得，
  不需要理解排版基线等内部概念。
* **可撤销**：所有修改都通过既有 ``DocumentController`` 命令入撤销栈，
  命令文本带「AI」前缀，用户可在历史面板逐步撤销 AI 的任何操作。
* **失败即说明**：参数错误抛 :class:`ToolError`，错误文案面向 AI（附上
  可用字体清单、缺字列表等纠错线索），服务层原样返回给客户端。
* 本模块不依赖网络：:class:`AiTools` 可直接在进程内调用（单测/端到端
  演示即走此路径），也可被 ``ai.server`` 经 TCP 调用。
"""

from __future__ import annotations

import base64
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..content.builder import (
    make_dxf_object,
    make_equation_object,
    make_markdown_object,
    make_pdf_object,
    make_tikz_object,
)
from ..content.tikz import tikz_available
from ..core.document import (
    DUPLEX_EVEN,
    DUPLEX_NONE,
    DUPLEX_ODD,
    GUIDE_DOUBLE_LINES,
    GUIDE_LINES,
    PageData,
    PageSpec,
    VALID_DUPLEX_MODES,
    default_guide,
    normalized_guide,
)
from ..core.geometry import AffineTransform, BBox
from ..fonts.builder import TextSpec, make_text_object, update_text_object
from ..fonts.layout import ALIGN_CENTER, ALIGN_LEFT, ALIGN_RIGHT
from ..perturb.params import PerturbParams
from ..project import ExternalChangeError, save_project

#: 越界判定容差 (mm)：包围盒超出页面该距离才报 out_of_page
_EPS = 0.5
#: 重叠判定：交叠面积超过该值 (mm²) 才报 overlap
_OVERLAP_AREA = 1.0

#: add_* 的落点锚点：包围盒在页面上的哪一点落到 (x, y)。
# 分数含义 (fx, fy)：fx 沿 x 向右 0→1，fy 沿 y **向下** 0→1。
_ANCHOR_FRACTIONS: dict[str, tuple[float, float]] = {
    "top-left": (0.0, 0.0), "top-center": (0.5, 0.0),
    "top-right": (1.0, 0.0),
    "center-left": (0.0, 0.5), "center": (0.5, 0.5),
    "center-right": (1.0, 0.5),
    "bottom-left": (0.0, 1.0), "bottom-center": (0.5, 1.0),
    "bottom-right": (1.0, 1.0),
    # baseline-left：首行基线左端——往表格格子里写字时「下沿贴线」用它
    "baseline-left": (0.0, -1.0),
}
_ANCHOR_HELP = ("top-left/top-center/top-right、center-left/center/"
                "center-right、bottom-left/bottom-center/bottom-right、"
                "baseline-left（首行基线左端）")


def _bbox_intersection(a: BBox, b: BBox) -> Optional[BBox]:
    """两包围盒的交集；不相交返回 None（BBox 自身无 intersect 方法）。"""
    x0, y0 = max(a.x0, b.x0), max(a.y0, b.y0)
    x1, y1 = min(a.x1, b.x1), min(a.y1, b.y1)
    if x0 >= x1 or y0 >= y1:
        return None
    return BBox(x0, y0, x1, y1)


class ToolError(Exception):
    """工具执行失败；消息面向 AI，应包含可据此修正的线索。"""


@dataclass
class _Pos:
    """AI 语义下的放置位置（页面左上原点，mm）。"""

    x: float
    y: float

    @classmethod
    def parse(cls, args: dict, *, required: bool) -> Optional["_Pos"]:
        x, y = args.get("x"), args.get("y")
        if x is None and y is None:
            if required:
                raise ToolError("缺少位置参数 x/y（mm，页面左上角为原点，y 向下）")
            return None
        if x is None or y is None:
            raise ToolError("x 与 y 必须成对提供（页面左上角为原点，y 向下，单位 mm）")
        return cls(_num(x, "x"), _num(y, "y"))


def _num(v: Any, name: str, *, lo: Optional[float] = None,
         hi: Optional[float] = None) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ToolError(f"参数 {name} 必须是数字，收到：{v!r}")
    if not math.isfinite(f):
        raise ToolError(f"参数 {name} 必须是有限数字")
    if lo is not None and f < lo:
        raise ToolError(f"参数 {name} 不能小于 {lo}")
    if hi is not None and f > hi:
        raise ToolError(f"参数 {name} 不能大于 {hi}")
    return f


def _page_top_left(page: PageSpec, pos: _Pos) -> tuple[float, float]:
    """AI 坐标（左上原点、y 向下）→ 内部页面坐标（左下原点、y 向上）。"""
    return pos.x, page.height - pos.y


def _bbox_to_ai(page: PageSpec, box: BBox) -> dict:
    """内部包围盒 → AI 语义 dict（左上原点、y 向下）。"""
    if box.is_empty:
        return {"x": 0.0, "y": 0.0, "w": 0.0, "h": 0.0}
    return {
        "x": round(box.x0, 3),
        "y": round(page.height - box.y1, 3),
        "w": round(box.width, 3),
        "h": round(box.height, 3),
    }


class AiTools:
    """AI 排版工具集。``window`` 是主窗口（提供文档控制器/字体/机器配置）。"""

    def __init__(self, window) -> None:
        self.win = window

    # ------------------------------------------------------------ 分发
    def call(self, name: str, arguments: Optional[dict]) -> dict:
        if arguments is not None and not isinstance(arguments, dict):
            raise ToolError("arguments 必须是 JSON 对象")
        args = dict(arguments or {})
        handler = getattr(self, "tool_" + name, None)
        if handler is None or not name:
            raise ToolError(
                f"未知工具：{name}。可用工具：{', '.join(self.names())}")
        try:
            result = handler(args)
        except ToolError:
            raise
        except Exception as exc:            # 任何内部异常都转成 AI 可读消息
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc
        return result if isinstance(result, dict) else {"ok": True}

    def names(self) -> list[str]:
        return sorted(k[5:] for k in dir(self) if k.startswith("tool_"))

    # ------------------------------------------------------------ 内部
    @property
    def _doc(self):
        return self.win.controller.doc

    @property
    def _page(self) -> PageSpec:
        return self._doc.page

    def _fonts_by_names(self, names) -> Optional[list[str]]:
        """校验字体名；None 返回默认链。未知字体直接报错并列出可用项。"""
        if names is None:
            return None
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ToolError("font_names 必须是字体名字符串数组")
        if not names:
            return None
        available = {e.name: e for e in self.win.font_manager.visible_entries()}
        bad = [n for n in names if n not in available]
        if bad:
            raise ToolError(
                f"字体不存在：{bad}。可用字体：{sorted(available)}")
        return names

    # ============================================================ 参考图层
    def tool_list_references(self, args: dict) -> dict:
        """列出参考图层（底图）：图片/SVG/PDF 对齐辅助，**永不参与书写与 G-code**。"""
        page = self._page
        refs = []
        for r in self._doc.references:
            item = {
                "id": r.id, "name": r.name, "kind": r.kind, "path": r.path,
                "visible": r.visible, "locked": r.locked,
                "opacity": round(float(r.opacity), 3),
                "bbox": _bbox_to_ai(page, r.world_bbox()),
            }
            if r.kind == "pdf":
                item["page"] = int(getattr(r, "page_index", 0) or 0) + 1
            refs.append(item)
        return {
            "references": refs, "count": len(refs),
            "note": "参考图只用于视觉对齐（表单套打等），不会写进 G-code；"
                    "render_preview 传 include_references=true 可把它们"
                    "按透明度画进预览图，用来核对内容与底图是否对齐。",
        }

    def tool_add_reference_image(self, args: dict) -> dict:
        """添加参考图层（底图）：把图片、SVG 或 PDF 放到页面上用于对齐。

        path: 文件绝对路径（.png/.jpg/.jpeg/.bmp/.tif/.tiff/.webp/.gif/.svg/.pdf）。
        page: PDF 文件时的 1-based 页码（默认 1）。
        x/y + anchor: 落点（默认 anchor=center）；省略 x/y 时按页边距内
        等比适配并居中（与软件界面「添加参考图片」一致）。
        width_mm: 指定显示宽度(mm)，省略按原尺寸；height_mm 同理（只给一个
        时按原比例算另一个）。opacity: 0~1，默认 0.45（淡一点不干扰书写）。
        """
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path 必须是参考图文件的绝对路径")
        p = Path(path).expanduser()
        if not p.exists():
            raise ToolError(f"文件不存在：{p}")
        from ..ui.reference_panel import make_reference_from_file
        kind = args.get("kind") or None
        if kind is not None and kind not in ("image", "svg", "pdf"):
            raise ToolError("kind 只能是 image、svg 或 pdf（省略时按扩展名判断）")
        page_num = 1
        if args.get("page") is not None:
            page_num = int(_num(args["page"], "page", lo=1, hi=10000))
        page_index = page_num - 1
        is_pdf = (kind == "pdf") or (kind is None and p.suffix.lower() == ".pdf")
        if is_pdf:
            try:
                from ..content.pdf_import import pdf_page_count
                total = pdf_page_count(p)
                if page_index >= total:
                    raise ToolError(f"PDF 页码超出范围：{page_num}（共 {total} 页）")
            except ToolError:
                raise
            except Exception as exc:
                raise ToolError(f"读取参考 PDF 失败：{exc}") from exc
        try:
            ref = make_reference_from_file(str(p), kind=kind, page_index=page_index)
        except Exception as exc:
            raise ToolError(f"读取参考图失败：{exc}") from exc
        if args.get("opacity") is not None:
            ref.opacity = max(0.0, min(1.0, _num(args["opacity"], "opacity")))
        self._apply_reference_size(ref, args)
        pos = self._common_pos(args)
        if pos is None:
            from ..core.reference import fit_reference_to_box
            fit_reference_to_box(ref, self._page.margin_bbox(),
                                 align="center", margin=2.0)
        else:
            self._place_reference(ref, pos, self._common_anchor(args))
        self.win.controller.add_reference(ref)
        self._refresh_references(ref)
        page = self._page
        out = {"ok": True, "id": ref.id, "name": ref.name, "kind": ref.kind,
               "bbox": _bbox_to_ai(page, ref.world_bbox()),
               "opacity": round(float(ref.opacity), 3),
               **self._fits_note(ref.world_bbox())}
        if ref.kind == "pdf":
            out["page"] = int(ref.page_index) + 1
        return out

    def tool_update_reference(self, args: dict) -> dict:
        """修改参考图：透明度/可见/锁定、位置与大小（不改文件本身）。

        x/y + anchor 重新落点；width_mm/height_mm 改显示尺寸（只给一个时
        按原比例）；opacity 0~1；visible/locked 布尔。返回新 bbox。
        """
        ref = self._find_reference(args.get("reference_id"))
        changed: dict = {}
        if args.get("opacity") is not None:
            changed["opacity"] = max(0.0, min(1.0,
                                               _num(args["opacity"], "opacity")))
        if args.get("visible") is not None:
            changed["visible"] = bool(args["visible"])
        if args.get("locked") is not None:
            changed["locked"] = bool(args["locked"])
        size_args = {k: v for k, v in args.items()
                     if k in ("width_mm", "height_mm") and v is not None}
        pos = self._common_pos(args)
        if size_args or pos is not None:
            # 先在临时副本/旧值基础上计算目标尺寸和变换，再统一经 edit_reference 入撤销栈
            old_w, old_h = ref.width_mm, ref.height_mm
            old_t = ref.transform
            box_before = ref.world_bbox()
            try:
                self._apply_reference_size(ref, args)
                if pos is not None:
                    self._place_reference(ref, pos, self._common_anchor(args))
                elif size_args:
                    # 只改尺寸：保持左上角不动（缩放手柄的直觉）
                    b = ref.world_bbox()
                    self._translate_reference(
                        ref, box_before.x0 - b.x0, box_before.y1 - b.y1)
                new_w, new_h, new_t = ref.width_mm, ref.height_mm, ref.transform
            finally:
                ref.width_mm, ref.height_mm, ref.transform = old_w, old_h, old_t
            changed["width_mm"] = new_w
            changed["height_mm"] = new_h
            changed["transform"] = new_t
            self.win.controller.edit_reference(ref, "AI：修改参考图", changed)
            self._refresh_references(ref)
            out_changed = dict(changed)
            out_changed.pop("transform", None)
            out_changed.update({
                "width_mm": round(ref.width_mm, 3),
                "height_mm": round(ref.height_mm, 3),
                "was": [round(old_w, 3), round(old_h, 3)],
            })
            return {"ok": True, "id": ref.id, "changed": out_changed,
                    "bbox": _bbox_to_ai(self._page, ref.world_bbox())}
        if changed:
            self.win.controller.edit_reference(ref, "AI：修改参考图", changed)
            self._refresh_references(ref)
        return {"ok": True, "id": ref.id, "changed": changed,
                "bbox": _bbox_to_ai(self._page, ref.world_bbox())}

    def tool_remove_reference(self, args: dict) -> dict:
        """删除参考图（可撤销）。不传 reference_id 时删除全部参考图。"""
        rid = args.get("reference_id")
        if rid:
            ref = self._find_reference(rid)
            self.win.controller.remove_reference(ref)
            self._refresh_references(None)
            return {"ok": True, "removed": 1, "id": ref.id}
        refs = list(self._doc.references)
        if not refs:
            return {"ok": True, "removed": 0}
        self.win.controller.remove_references(refs)
        self._refresh_references(None)
        return {"ok": True, "removed": len(refs)}

    def _find_reference(self, rid):
        rid = str(rid or "")
        for r in self._doc.references:
            if r.id == rid:
                return r
        ids = [r.id for r in self._doc.references]
        raise ToolError(f"参考图不存在：{rid}。当前参考图：{ids or '（无）'}")

    def _refresh_references(self, ref) -> None:
        panel = getattr(self.win, "reference_panel", None)
        if panel is not None:
            panel.refresh()
        self.win.canvas.sync_scene()
        if ref is not None:
            self.win.statusBar().showMessage(f"AI：参考图 {ref.name}", 4000)

    def _apply_reference_size(self, ref, args: dict) -> None:
        """按 args 里的 width_mm/height_mm 改显示尺寸（同时给出则两维都生效，只给一个按原比例）。"""
        w = args.get("width_mm")
        h = args.get("height_mm")
        if w is None and h is None:
            return
        ratio = (ref.height_mm / ref.width_mm) if ref.width_mm > 1e-9 else 1.0
        if w is not None and h is not None:
            ref.width_mm = _num(w, "width_mm", lo=1.0, hi=5000.0)
            ref.height_mm = _num(h, "height_mm", lo=1.0, hi=5000.0)
        elif w is not None:
            ref.width_mm = _num(w, "width_mm", lo=1.0, hi=5000.0)
            ref.height_mm = ref.width_mm * ratio
        else:
            ref.height_mm = _num(h, "height_mm", lo=1.0, hi=5000.0)
            ref.width_mm = (ref.height_mm / ratio) if ratio > 1e-9 else \
                ref.height_mm

    def _place_reference(self, ref, pos: _Pos, anchor: str) -> None:
        box = ref.world_bbox()
        if box.is_empty:
            return
        fx, fy = _ANCHOR_FRACTIONS.get(anchor, (0.5, 0.5))
        tx, ty = _page_top_left(self._page, pos)
        want_x = box.x0 + fx * box.width
        want_y = box.y1 - fy * box.height
        self._translate_reference(ref, tx - want_x, ty - want_y)

    @staticmethod
    def _translate_reference(ref, dx: float, dy: float) -> None:
        t = ref.transform
        ref.transform = AffineTransform(t.a, t.b, t.c, t.d, t.e + dx, t.f + dy)

    def _find(self, object_id: str):
        obj = self._doc.find(str(object_id))
        if obj is None:
            ids = [o.id for o in self._doc.objects]
            raise ToolError(f"对象不存在：{object_id}。当前对象：{ids}")
        return obj

    def _place_and_add(self, obj, pos: Optional[_Pos], label: str,
                       anchor: str = "top-left") -> None:
        """放置新对象并加入文档（与 GUI 相同的入栈/刷新路径）。

        ``anchor`` 决定包围盒的哪一点落到 (x, y)——「往格子里写字」用
        ``bottom-left``/``baseline-left`` 可以直接贴住行格底线，不必先
        add 再 move（少一次调用，也不额外污染撤销历史）。
        """
        if pos is not None:
            page = self._page
            box = obj.local_bbox()
            if not box.is_empty:
                tx, ty = _page_top_left(page, pos)
                ax, ay = self._anchor_local(obj, box, anchor)
                obj.transform = AffineTransform.translate(tx - ax, ty - ay)
        else:
            self.win._place_object(obj)      # 自动错开放置，避免叠在一起
        self.win.controller.add_object(obj)
        self.win.canvas.sync_scene()

    def _anchor_local(self, obj, box: BBox, anchor: str) -> tuple[float, float]:
        """锚点在对象**本地坐标**（左下原点、y 向上）里的位置。"""
        fx, fy = _ANCHOR_FRACTIONS.get(anchor, (0.0, 0.0))
        ax = box.x0 + fx * box.width
        if fy < 0.0:                          # baseline-left：首行基线
            lay = obj.meta.get("layout")
            lines = getattr(lay, "lines", None)
            if lines:
                return box.x0, float(lines[0].baseline_y)
            fy = 1.0                          # 非文本对象退回底边
        ay = box.y1 - fy * box.height
        return ax, ay

    def _common_anchor(self, args: dict) -> str:
        anchor = args.get("anchor") or "top-left"
        if anchor not in _ANCHOR_FRACTIONS:
            raise ToolError(f"anchor 只能是 {_ANCHOR_HELP}，收到：{anchor!r}")
        return str(anchor)

    def _world_bbox(self, obj) -> BBox:
        return obj.world_bbox()

    def _moved_transform(self, obj, dx: float, dy: float) -> AffineTransform:
        t = obj.transform
        return AffineTransform(t.a, t.b, t.c, t.d, t.e + dx, t.f + dy)

    def _missing_of(self, obj) -> list[str]:
        """缺字列表：文本/markdown 记在 meta["layout"].missing 或
        meta["missing"]，TikZ 记在 meta["missing"]。

        Markdown 等对象的缺字此前从未上报（表格表头里的 kΩ 会静默变成
        k），现在渲染层统一汇总到 ``obj.meta["missing"]``。
        """
        lay = obj.meta.get("layout")
        missing = list(getattr(lay, "missing", []) or [])
        for c in (obj.meta.get("missing") or []):
            if c not in missing:
                missing.append(c)
        return missing

    def _obj_summary(self, obj) -> str:
        d = obj.source.data
        k = obj.source.kind
        if k in ("text", "markdown"):
            t = str(d.get("text", "")).strip().replace("\n", " ⏎ ")
            return t[:80]
        if k == "tikz":
            return str(d.get("source", "")).strip()[:80]
        if k == "equation":
            return str(d.get("latex", "")).strip()[:80]
        if k == "svg":
            return str(d.get("path", ""))
        if k == "pdf":
            return f"{d.get('path', '')}#page={int(d.get('page_index', 0) or 0) + 1}"
        if k == "dxf":
            return str(d.get("path", ""))
        return ""

    def _fits_note(self, box: BBox) -> dict:
        page = self._page
        out = (box.x0 < -_EPS or box.y0 < -_EPS
               or box.x1 > page.width + _EPS or box.y1 > page.height + _EPS)
        return {"fits_page": not out}

    # ================================================================ 查询
    def tool_get_page_info(self, args: dict) -> dict:
        p = self._page
        return {
            "width_mm": p.width, "height_mm": p.height,
            "margin_mm": p.margin, "preset_name": p.preset_name,
            "unit": "mm",
            "coords": "原点在页面左上角；x 向右、y 向下",
            "object_count": len(self._doc.objects),
            "page_count": self._doc.page_count,
            "current_page_index": self._doc.current_page_index,
            "page_label": self._doc.page_label(),
            "duplex_rotate_mode": self._doc.duplex_rotate_mode,
            "rotate_180_on_export": self._doc.should_rotate_page_180(),
            "guide": normalized_guide(p.guide) or default_guide(),
            "current_file": self.win.project_path,
        }

    def tool_list_pages(self, args: dict) -> dict:
        doc = self._doc
        pages = []
        for idx, pg in enumerate(doc.pages):
            p = pg.page
            pages.append({
                "index": idx,
                "page_no": idx + 1,
                "name": doc.page_label(idx),
                "width_mm": p.width,
                "height_mm": p.height,
                "margin_mm": p.margin,
                "preset_name": p.preset_name,
                "object_count": len(pg.objects),
                "reference_count": len(pg.references),
                "guide": normalized_guide(p.guide) or default_guide(),
                "rotate_180_on_export": doc.should_rotate_page_180(idx),
            })
        return {
            "page_count": doc.page_count,
            "current_page_index": doc.current_page_index,
            "duplex_rotate_mode": doc.duplex_rotate_mode,
            "pages": pages,
        }

    def tool_add_page(self, args: dict) -> dict:
        doc = self._doc
        cur = self._page
        w = _num(args["width"], "width", lo=20, hi=2000) if args.get("width") is not None else cur.width
        h = _num(args["height"], "height", lo=20, hi=2000) if args.get("height") is not None else cur.height
        m = args.get("margin")
        margin = _num(m, "margin", lo=0, hi=min(w, h) / 2) if m is not None else min(cur.margin, min(w, h) / 2)
        if "guide" in args and args["guide"] is not None:
            if not isinstance(args["guide"], dict):
                raise ToolError("guide 必须是字典（含 style / grid_x / grid_y / line_spacing / line_width / color 等）")
            guide = normalized_guide(args["guide"])
        else:
            guide = dict(cur.guide) if isinstance(cur.guide, dict) else None
        spec = PageSpec(w, h, margin, cur.preset_name if (w == cur.width and h == cur.height) else "", guide=guide)
        name = str(args.get("name") or "").strip()
        index_arg = args.get("index")
        pos = None
        if index_arg is not None:
            pos = int(_num(index_arg, "index", lo=0, hi=doc.page_count))
        switch = bool(args.get("switch", True))
        prev_idx = doc.current_page_index
        pg = self.win.controller.add_page(spec, name=name, index=pos, text="AI：新建页面")
        if not switch and doc.current_page_index != prev_idx:
            # 未切换时恢复到调用前页下标（若插在当前页之前则顺移 +1）
            restore = prev_idx + 1 if (pos is not None and pos <= prev_idx) else prev_idx
            self.win.controller.switch_page(min(restore, doc.page_count - 1))
        self.win._refresh_page_bar()
        self.win.canvas.fit_page()
        new_idx = doc.pages.index(pg) if pg in doc.pages else doc.current_page_index
        return {
            "ok": True,
            "page_index": new_idx,
            "page_no": new_idx + 1,
            "page_count": doc.page_count,
            "current_page_index": doc.current_page_index,
            "name": doc.page_label(new_idx),
            "width_mm": spec.width,
            "height_mm": spec.height,
        }

    def tool_switch_page(self, args: dict) -> dict:
        if args.get("page_index") is None:
            raise ToolError("缺少 page_index 参数（0 起始页下标）")
        doc = self._doc
        idx = int(_num(args.get("page_index"), "page_index", lo=0, hi=max(0, doc.page_count - 1)))
        self.win.controller.switch_page(idx)
        self.win._refresh_page_bar()
        self.win.canvas.fit_page()
        info = self.tool_get_page_info({})
        info["ok"] = True
        return info

    def tool_remove_page(self, args: dict) -> dict:
        doc = self._doc
        if doc.page_count <= 1:
            raise ToolError("文档至少需要保留一页，无法继续删除")
        idx_arg = args.get("page_index")
        idx = doc.current_page_index if idx_arg is None else int(
            _num(idx_arg, "page_index", lo=0, hi=doc.page_count - 1)
        )
        fids = []
        for o in doc.pages[idx].objects:
            if o.source.kind == "text":
                fid = str(o.source.data.get("flow_id", "") or "").strip()
                if fid and fid not in fids:
                    fids.append(fid)
        if fids:
            from ..fonts.flow import prepare_flow_head_removal, reflow_flow_chain
            from ..ui.controller import snapshot_object
            removed_objs = list(doc.pages[idx].objects)
            removed_ids = {id(o) for o in removed_objs}
            surviving = [o for o in self.win._chain_objs_for(*fids) if id(o) not in removed_ids]
            pre = {id(o): snapshot_object(o) for o in surviving}
            stack = self.win.controller.undo_stack
            stack.beginMacro("AI：删除页面")
            try:
                prepare_flow_head_removal(doc, removed_objs)
                self.win.controller.remove_page(idx)
                for fid in fids:
                    reflow_flow_chain(doc, fid, self.win.font_manager)
                entries = [(o, pre[id(o)], snapshot_object(o)) for o in surviving]
                if entries:
                    self.win.controller.replace_objects(entries, "串联重排")
            finally:
                stack.endMacro()
            self.win.canvas.sync_scene()
        else:
            self.win.controller.remove_page(idx)
        self.win._refresh_page_bar()
        self.win.canvas.fit_page()
        return {
            "ok": True,
            "removed_index": idx,
            "page_count": doc.page_count,
            "current_page_index": doc.current_page_index,
        }

    def tool_set_page(self, args: dict) -> dict:
        p = self._page
        old = p.clone()
        w = _num(args["width"], "width", lo=20, hi=2000) if args.get("width") is not None else p.width
        h = _num(args["height"], "height", lo=20, hi=2000) if args.get("height") is not None else p.height
        m = args.get("margin")
        margin = _num(m, "margin", lo=0, hi=min(w, h) / 2) if m is not None else p.margin
        if "guide" in args and args["guide"] is not None:
            if not isinstance(args["guide"], dict):
                raise ToolError("guide 必须是字典（含 style / grid_x / grid_y / line_spacing / line_width / color 等）")
            guide = normalized_guide(args["guide"])
        else:
            guide = dict(p.guide) if isinstance(p.guide, dict) else None
        duplex_arg = args.get("duplex_rotate_mode")
        if duplex_arg is not None:
            duplex_str = str(duplex_arg).strip()
            if duplex_str not in VALID_DUPLEX_MODES:
                raise ToolError(f"duplex_rotate_mode 只能是 {sorted(VALID_DUPLEX_MODES)} 之一，收到：{duplex_arg!r}")
        else:
            duplex_str = None
        size_same = (abs(w - p.width) < 1e-9 and abs(h - p.height) < 1e-9)
        new_preset = p.preset_name if size_same else ""
        new = PageSpec(w, h, margin, new_preset, guide=guide)
        page_changed = (old != new)
        duplex_changed = (duplex_str is not None and duplex_str != self._doc.duplex_rotate_mode)
        marker_q_old = None
        if page_changed and self.win.machine_panel.start_point.pen_marker is not None:
            marker_q_old = self.win._machine_to_page(
                self.win.machine_panel.start_point.pen_marker)
        if page_changed and duplex_changed:
            stack = self.win.controller.undo_stack
            stack.beginMacro("AI：页面设置")
            try:
                self.win.controller.set_page(old, new, "AI：页面设置")
                self.win.controller.set_duplex_rotate_mode(duplex_str)
            finally:
                stack.endMacro()
        elif duplex_changed:
            self.win.controller.set_duplex_rotate_mode(duplex_str)
        elif page_changed:
            self.win.controller.set_page(old, new, "AI：页面设置")
        if marker_q_old is not None:
            self.win.machine_panel.start_point.pen_marker = \
                self.win._page_to_machine(marker_q_old)
        self.win._refresh_page_bar()
        return {
            "ok": True,
            "width_mm": w,
            "height_mm": h,
            "margin_mm": margin,
            "duplex_rotate_mode": self._doc.duplex_rotate_mode,
            "guide": normalized_guide(guide) or default_guide(),
        }

    def tool_list_fonts(self, args: dict) -> dict:
        """列出可用字体；``filter`` 按名称子串过滤，``kind`` 按类型过滤。

        字体多时（用户可能装着上百款）一次性返回大 JSON 很浪费上下文，
        因此支持过滤；不传参数则全量返回（带 total 计数）。
        """
        needle = args.get("filter")
        needle = str(needle).strip().lower() if needle else ""
        kind = args.get("kind")
        kind = str(kind) if kind else ""
        entries = self.win.font_manager.visible_entries()
        total = len(entries)
        fonts = []
        for e in entries:
            if kind and e.kind != kind:
                continue
            if needle and needle not in e.name.lower() \
                    and needle not in (e.display_name or "").lower():
                continue
            try:
                count = e.hint_glyph_count()
            except Exception:
                count = -1
            fonts.append({
                "name": e.name,
                "kind": e.kind,
                "display_name": e.display_name,
                "glyph_count": count if count >= 0 else None,
            })
        out = {"fonts": fonts, "total": total, "matched": len(fonts),
               "kinds": sorted({e.kind for e in entries}),
               "note": "font_names 是按优先级排列的回退链；一款中文字体"
                       " + 一款英文字体即可中英混排"}
        if len(fonts) < total:
            out["hint"] = "结果已过滤；去掉 filter/kind 可看全部字体"
        return out

    def tool_rescan_fonts(self, args: dict) -> dict:
        """热重载字库：重新扫描内置/用户/外部字体目录，清掉旧缓存并同步界面。

        适合外部脚本向用户字库目录新写入或覆盖字体文件（如 ``STRK-*.json``）
        后的自动化工作流，无需人工点击「重新扫描」或重启软件。

        可选参数：
        * ``filter`` / ``kind``：按名称子串或类型过滤返回的 ``fonts`` 列表；
        * ``regenerate``：为 True 时用最新字库重排当前文档中可重生成的对象
          （写入撤销栈，并刷新画布）。
        """
        fm = self.win.font_manager
        before = len(fm.entries())
        before_visible = {e.name for e in fm.visible_entries()}

        # 经由字体面板同一条路径重扫：停后台扫描线程 → 清旧缩略图/字数缓存
        # → FontManager.refresh()（version 自增令渲染缓存失效）→ 刷新面板列表
        panel = getattr(self.win, "font_panel", None)
        if panel is not None and hasattr(panel, "_rescan"):
            panel._rescan()
        else:
            fm.refresh()

        sync_props = getattr(self.win, "_sync_text_props", None)
        if callable(sync_props):
            sync_props()

        entries = fm.visible_entries()
        after_visible = {e.name for e in entries}
        added = sorted(after_visible - before_visible)
        removed = sorted(before_visible - after_visible)

        needle = args.get("filter")
        needle = str(needle).strip().lower() if needle else ""
        kind = args.get("kind")
        kind = str(kind) if kind else ""
        fonts = []
        for e in entries:
            if kind and e.kind != kind:
                continue
            if needle and needle not in e.name.lower() \
                    and needle not in (e.display_name or "").lower():
                continue
            try:
                count = e.hint_glyph_count()
            except Exception:
                count = -1
            fonts.append({
                "name": e.name,
                "kind": e.kind,
                "display_name": e.display_name,
                "glyph_count": count if count >= 0 else None,
            })

        out: dict[str, Any] = {
            "ok": True,
            "before": before,
            "total": len(entries),
            "matched": len(fonts),
            "version": fm.version,
            "added": added,
            "removed": removed,
            "user_font_dir": str(fm.user_dir),
            "fonts": fonts,
        }

        if bool(args.get("regenerate")):
            regenerated = self._regenerate_document_objects()
            out["regenerated"] = regenerated

        sb = getattr(self.win, "statusBar", None)
        if callable(sb):
            sb().showMessage(
                f"AI：字库已重载（共 {len(entries)} 款，版本 {fm.version}）",
                4000,
            )
        return out

    def _regenerate_document_objects(self) -> int:
        """按当前字库重排文档中全部可重生成对象，可撤销。"""
        from ..content.builder import regenerate_content_object
        from ..fonts.builder import regenerate_text_object
        from ..fonts.flow import collect_all_flow_ids, reflow_flow_chain
        from ..ui.controller import restore_object, snapshot_object

        pairs = []
        flow_ids = collect_all_flow_ids(self._doc)
        flow_id_set = set(flow_ids)
        flow_objs = []
        for _, obj in self._doc.iter_all_objects():
            if obj.source.kind == "text" and str(obj.source.data.get("flow_id", "") or "").strip() in flow_id_set:
                flow_objs.append(obj)
        flow_pre = {id(o): snapshot_object(o) for o in flow_objs}
        flow_obj_ids = {id(o) for o in flow_objs}

        for obj in self._doc.objects:
            if id(obj) in flow_obj_ids:
                continue
            kind = obj.source.kind
            if kind not in ("text", "markdown", "equation", "latex", "svg", "tikz", "pdf", "dxf"):
                continue
            old_snap = snapshot_object(obj)
            try:
                if kind == "text":
                    ok = regenerate_text_object(obj, self.win.font_manager)
                else:
                    ok = regenerate_content_object(obj, self.win.font_manager)
            except Exception:
                restore_object(obj, old_snap)
                continue
            if not ok or not obj.local_strokes:
                restore_object(obj, old_snap)
                continue
            new_snap = snapshot_object(obj)
            pairs.append((obj, old_snap, new_snap))

        for fid in flow_ids:
            try:
                reflow_flow_chain(self._doc, fid, self.win.font_manager)
            except Exception:
                continue
        for obj in flow_objs:
            if obj.local_strokes:
                pairs.append((obj, flow_pre[id(obj)], snapshot_object(obj)))
            else:
                restore_object(obj, flow_pre[id(obj)])

        if pairs:
            self.win.controller.replace_objects(pairs, "AI：热重载字库并重排")
            self.win.canvas.sync_scene()
        return len(pairs)

    def tool_measure_text(self, args: dict) -> dict:
        """干跑测量：只算文字排版的尺寸，**不往文档里加东西**。

        在决定「这段文字放得下吗 / 该放哪儿」时用它先量一下，比先 add
        再 remove 省事，也不污染撤销历史（返回值与 add_text 同语义：
        页面左上原点、y 向下、mm）。
        """
        text = args.get("text")
        if not isinstance(text, str) or not text:
            raise ToolError("text 必须是非空字符串")
        font_names = self._fonts_by_names(args.get("font_names"))
        spec = TextSpec(
            text=text,
            font_names=font_names if font_names is not None
            else self.win._default_font_chain(),
            size=_num(args.get("size", 10.0), "size", lo=1.0, hi=100.0),
            line_spacing=_num(args.get("line_spacing", 1.4), "line_spacing",
                              lo=0.5, hi=5.0),
            char_spacing=_num(args.get("char_spacing", 0.0), "char_spacing",
                              lo=-10.0, hi=50.0),
            align=self._parse_align(args.get("align")),
            frame_width=_num(args.get("frame_width", 0.0), "frame_width",
                             lo=0.0, hi=2000.0),
            fixed_line_height=_num(args.get("fixed_line_height", 0.0),
                                   "fixed_line_height", lo=0.0, hi=200.0),
            frame_height=_num(args.get("frame_height", 0.0), "frame_height",
                              lo=0.0, hi=2000.0),
            direction=self._parse_direction(args.get("direction")),
        )
        from ..fonts.builder import render_text, resolve_fonts
        fonts = resolve_fonts(spec, self.win.font_manager)
        if not fonts:
            raise ToolError("字体链里没有任何可用字体，请先用 list_fonts 查看")
        lay = render_text(spec, fonts)
        box = lay.bbox()
        lines = [{"text": ln.text if hasattr(ln, "text") else "",
                  "width_mm": round(ln.width, 3)} for ln in lay.lines]
        ov_idx = getattr(lay, "overflow_index", None)
        ov_txt = getattr(lay, "overflow_text", "") or ""
        out = {
            "ok": True,
            "width_mm": round(box.width, 3),
            "height_mm": round(box.height, 3),
            "line_count": len(lay.lines),
            "lines": lines,
            "has_overflow": ov_idx is not None,
            "overflow_index": ov_idx,
            "overflow_count": len(ov_txt),
            "overflow_text": ov_txt,
            # 内部坐标（左下原点）→ AI 语义（左上原点）：仅给相对量
            "first_baseline_from_top_mm": round(
                (box.y1 - lay.lines[0].baseline_y) if lay.lines else 0.0, 3),
        }
        if lay.missing:
            out["missing"] = list(lay.missing)
            out["warning"] = ("以下字符当前字体链画不出（会被留空）："
                              + "".join(lay.missing))
        return out

    def tool_list_objects(self, args: dict) -> dict:
        page = self._page
        objs = []
        for o in self._doc.objects:
            objs.append({
                "id": o.id, "name": o.name, "kind": o.source.kind,
                "visible": o.visible, "locked": o.locked,
                "bbox": _bbox_to_ai(page, self._world_bbox(o)),
                "summary": self._obj_summary(o),
            })
        return {"objects": objs}

    # ================================================================ 内容
    def _common_pos(self, args) -> Optional[_Pos]:
        return _Pos.parse(args, required=False)

    def tool_add_text(self, args: dict) -> dict:
        text = args.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ToolError("text 必须是非空字符串")
        font_names = self._fonts_by_names(args.get("font_names"))
        seed = args.get("seed")
        perturb = self._parse_perturb(args.get("perturb"), seed)
        spec = TextSpec(
            text=text,
            font_names=font_names if font_names is not None
            else self.win._default_font_chain(),
            size=_num(args.get("size", 10.0), "size", lo=1.0, hi=100.0),
            line_spacing=_num(args.get("line_spacing", 1.4), "line_spacing",
                              lo=0.5, hi=5.0),
            char_spacing=_num(args.get("char_spacing", 0.0), "char_spacing",
                              lo=-10.0, hi=50.0),
            align=self._parse_align(args.get("align")),
            frame_width=_num(args.get("frame_width", 0.0), "frame_width",
                             lo=0.0, hi=2000.0),
            fixed_line_height=_num(args.get("fixed_line_height", 0.0),
                                   "fixed_line_height", lo=0.0, hi=200.0),
            frame_height=_num(args.get("frame_height", 0.0), "frame_height",
                              lo=0.0, hi=2000.0),
            flow_id=str(args.get("flow_id") or "").strip(),
            flow_index=int(_num(args.get("flow_index", 0), "flow_index",
                                lo=0, hi=9999)),
            perturb=perturb,
            direction=self._parse_direction(args.get("direction")),
        )
        if seed is not None:
            spec.font_seed = int(seed)
        custom_name = args.get("name")
        if custom_name is not None and not isinstance(custom_name, str):
            raise ToolError("name 必须是字符串")
        obj = self._make_text(spec, name=custom_name)
        if not obj.local_strokes and not spec.flow_id:
            fonts = self.win.font_manager.visible_entries()
            raise ToolError(
                f"所选字体无法绘制该文本的任何字符（文本含 {len(spec.text)} 字符）。"
                f"可用字体：{[e.name for e in fonts]}")
        if spec.flow_id:
            from ..fonts.flow import reflow_flow_chain
            from ..ui.controller import snapshot_object
            stack = self.win.controller.undo_stack
            stack.beginMacro("AI：添加文本")
            try:
                existing = [o for o in self.win._chain_objs_for(spec.flow_id) if o is not obj]
                pre = {id(o): snapshot_object(o) for o in existing}
                self._place_and_add(obj, self._common_pos(args), "添加文本",
                                    anchor=self._common_anchor(args))
                reflow_flow_chain(self._doc, spec.flow_id, self.win.font_manager)
                entries = [(o, pre[id(o)], snapshot_object(o)) for o in existing]
                if entries:
                    self.win.controller.replace_objects(entries, "串联重排")
            finally:
                stack.endMacro()
            self.win.canvas.sync_scene()
        else:
            self._place_and_add(obj, self._common_pos(args), "添加文本",
                                anchor=self._common_anchor(args))
        out = self._added_result(obj, missing=self._missing_of(obj))
        out["has_overflow"] = bool(obj.meta.get("has_overflow"))
        out["overflow_count"] = len(str(obj.meta.get("overflow_text") or ""))
        if spec.flow_id:
            out["flow_id"] = spec.flow_id
            out["flow_index"] = int(spec.flow_index)
        return out

    def _make_text(self, spec: TextSpec, name: Optional[str] = None):
        return make_text_object(spec, self.win.font_manager, name=name)

    def tool_paginate_text(self, args: dict) -> dict:
        """按当前页面尺寸/辅助横线/页边距自动折行分页并生成多页串联文本。"""
        text = args.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ToolError("text 必须是非空字符串")

        doc = self._doc
        cur = self._page
        g = normalized_guide(cur.guide) or default_guide()
        is_lined = g.get("style") in (GUIDE_LINES, GUIDE_DOUBLE_LINES)

        font_names = self._fonts_by_names(args.get("font_names"))
        if font_names is None:
            font_names = self.win._default_font_chain()
        size = _num(args.get("size", 5.0), "size", lo=1.0, hi=100.0)
        char_spacing = _num(args.get("char_spacing", 0.0), "char_spacing", lo=-10.0, hi=50.0)
        line_spacing = _num(args.get("line_spacing", 1.4), "line_spacing", lo=0.5, hi=5.0)
        align = self._parse_align(args.get("align"))
        seed = args.get("seed")
        perturb = self._parse_perturb(args.get("perturb"), seed)
        baseline_off = _num(args.get("baseline_offset", g.get("baseline_offset", 0.0)), "baseline_offset", lo=-20.0, hi=20.0)

        if args.get("fixed_line_height") is not None:
            fixed_lh = _num(args.get("fixed_line_height"), "fixed_line_height", lo=0.0, hi=200.0)
        elif is_lined:
            fixed_lh = float(g.get("line_spacing", 8.0) or 8.0)
        else:
            fixed_lh = 0.0

        left_m = float(g.get("left_margin", cur.margin) if is_lined else cur.margin)
        right_m = float(g.get("right_margin", cur.margin) if is_lined else cur.margin)
        top_m = float(g.get("top_margin", cur.margin) if is_lined else cur.margin)
        bot_m = float(g.get("bottom_margin", cur.margin) if is_lined else cur.margin)

        x_mm = _num(args["x"], "x", lo=0.0, hi=cur.width) if args.get("x") is not None else left_m
        if args.get("frame_width") is not None:
            frame_w = _num(args.get("frame_width"), "frame_width", lo=5.0, hi=2000.0)
        else:
            frame_w = max(10.0, cur.width - x_mm - right_m)

        if args.get("frame_height") is not None:
            frame_h = _num(args.get("frame_height"), "frame_height", lo=5.0, hi=2000.0)
        elif fixed_lh > 0.0:
            avail_h = max(fixed_lh, cur.height - top_m - bot_m)
            lines_per_page = max(1, int((avail_h + 1e-6) // fixed_lh))
            frame_h = lines_per_page * fixed_lh
        else:
            frame_h = max(10.0, cur.height - top_m - bot_m)

        if args.get("y") is not None:
            y_top_mm = _num(args.get("y"), "y", lo=0.0, hi=cur.height)
            y_baseline0 = cur.height - y_top_mm - (fixed_lh if fixed_lh > 0.0 else size * 0.8) + baseline_off
        elif is_lined and fixed_lh > 0.0:
            # 辅助横线第一条写字主线位于顶留白下方 1 个行距处
            y_baseline0 = cur.height - top_m - fixed_lh + baseline_off
        else:
            step = fixed_lh if fixed_lh > 0.0 else size
            y_baseline0 = cur.height - top_m - step + baseline_off

        mode = str(args.get("mode") or "replace").strip().lower()
        if mode not in ("replace", "append"):
            raise ToolError("mode 只能是 replace 或 append")

        duplex_arg = args.get("duplex_rotate_mode")
        if duplex_arg is not None:
            duplex_mode = str(duplex_arg).strip()
            if duplex_mode not in VALID_DUPLEX_MODES:
                raise ToolError(f"duplex_rotate_mode 只能是 {sorted(VALID_DUPLEX_MODES)} 之一")
        else:
            duplex_mode = doc.duplex_rotate_mode

        existing = {
            str(o.source.data.get("flow_id", "") or "").strip()
            for _, o in doc.iter_all_objects()
            if o.source.kind == "text"
        }
        fid = str(args.get("flow_id") or "").strip()
        if not fid:
            n = 1
            while f"flow{n}" in existing:
                n += 1
            fid = f"flow{n}"
        elif mode == "append" and fid in existing:
            raise ToolError(f"追加模式下 flow_id '{fid}' 已存在，请更换名称或省略由系统自动生成")

        base_spec = TextSpec(
            text="",
            font_names=font_names,
            size=size,
            line_spacing=line_spacing,
            char_spacing=char_spacing,
            align=align,
            frame_width=frame_w,
            fixed_line_height=fixed_lh,
            frame_height=frame_h,
            perturb=perturb,
        )
        if seed is not None:
            base_spec.font_seed = int(seed)

        from ..fonts.flow import paginate_notebook_text, reflow_flow_chain
        chunks = paginate_notebook_text(text, base_spec, self.win.font_manager, frame_w, frame_h)
        new_pages: list[PageData] = []
        created_objs = []
        for idx_c, (_chunk_txt, _lay) in enumerate(chunks):
            sp = base_spec.clone()
            sp.text = text if idx_c == 0 else ""
            sp.flow_id = fid
            sp.flow_index = idx_c
            obj = make_text_object(sp, self.win.font_manager)
            obj.transform = AffineTransform.translate(x_mm, y_baseline0)
            new_pages.append(PageData(page=cur.clone(), objects=[obj]))
            created_objs.append(obj)

        proxy = type("_AiPaginateProxy", (), {"pages": new_pages})()
        reflow_flow_chain(proxy, fid, self.win.font_manager)

        start_idx = doc.page_count if mode == "append" else 0
        final_pages = (list(doc.pages) + new_pages) if mode == "append" else new_pages
        self.win.controller.replace_pages(
            final_pages,
            active_index=start_idx,
            duplex_rotate_mode=duplex_mode,
            text="AI：长文自动分页",
        )
        self.win._refresh_page_bar()
        self.win.canvas.fit_page()

        page_summaries = []
        for i_pg, obj in enumerate(created_objs):
            lay = obj.meta.get("layout")
            page_idx = start_idx + i_pg
            page_summaries.append({
                "page_index": page_idx,
                "page_no": page_idx + 1,
                "object_id": obj.id,
                "line_count": len(lay.lines) if lay is not None else 0,
                "char_count": len(str(obj.source.data.get("text") or "")),
            })
        return {
            "ok": True,
            "flow_id": fid,
            "added_pages": len(new_pages),
            "page_count": doc.page_count,
            "current_page_index": doc.current_page_index,
            "duplex_rotate_mode": doc.duplex_rotate_mode,
            "pages": page_summaries,
        }

    def tool_add_markdown(self, args: dict) -> dict:
        from ..content.markdown import MarkdownStyle
        text = args.get("markdown")
        if not isinstance(text, str) or not text.strip():
            raise ToolError("markdown 必须是非空字符串（支持 # 标题、列表、"
                            "**粗体**、| 表格 |、$公式$）")
        font_names = self._fonts_by_names(args.get("font_names"))
        style = MarkdownStyle(
            size=_num(args.get("size", 4.0), "size", lo=1.0, hi=50.0),
            wrap_width=_num(args.get("wrap_width", 120.0), "wrap_width",
                            lo=0.0, hi=2000.0),
            table_width=_num(args.get("table_width", 0.0), "table_width",
                             lo=0.0, hi=2000.0),
        )
        obj = make_markdown_object(
            text, self.win.font_manager, font_names=font_names, style=style,
            perturb=self._parse_perturb(args.get("perturb"),
                                        args.get("seed")))
        if not obj.local_strokes:
            raise ToolError("未能生成任何笔画：字体无法绘制该内容")
        self._place_and_add(obj, self._common_pos(args), "添加Markdown",
                               anchor=self._common_anchor(args))
        return self._added_result(obj, missing=self._missing_of(obj))

    def tool_add_tikz(self, args: dict) -> dict:
        from ..machine.serial_link import State as LinkState
        if self.win.machine_panel.link.state in (LinkState.RUNNING, LinkState.PAUSED):
            raise ToolError("作业进行中或已暂停，禁止执行耗时的 TikZ 编译以免阻塞串口流控")
        code = args.get("code") or args.get("tikz")
        if not isinstance(code, str) or not code.strip():
            raise ToolError("code 必须是非空 TikZ 代码字符串（tikzpicture "
                            "环境可省略，直接写 \\draw 等命令）")
        if not tikz_available():
            from ..content.tikz import tikz_report
            rep = tikz_report()
            detail = "；".join(rep["notes"]) or "依赖探测未通过"
            tm = rep.get("texmf", {})
            extra = "".join(
                f" {k}={v['path']}({'存在' if v['exists'] else '不存在'})"
                for k, v in tm.items() if isinstance(v, dict))
            raise ToolError(
                f"TikZ 不可用：{detail}。环境自检（check_tex 工具可随时查看）："
                f"engine={rep['engine']}，converter={rep['converter']}，{extra}。"
                "隔离 HOME/自定义 TEXMFHOME 时个人 texmf 树与 xelatex.fmt 会"
                "查不到，需把 TEXMFHOME/TEXMFVAR/TEXMFCONFIG 指回真实 HOME。"
                "也可以改用 add_text/add_markdown/add_equation 完成排版")
        width = args.get("width_mm")
        width = _num(width, "width_mm", lo=5.0, hi=2000.0) if width is not None else None
        font_names = self._fonts_by_names(args.get("font_names"))
        try:
            obj = make_tikz_object(
                code, width, name=args.get("name") or None,
                font_names=font_names if font_names is not None
                else self.win._default_font_chain(),
                manager=self.win.font_manager,
                text_scale=_num(args.get("text_scale", 1.0), "text_scale",
                                lo=0.2, hi=5.0),
                perturb=self._parse_perturb(args.get("perturb"),
                                            args.get("seed")),
            )
        except ValueError as exc:
            from ..content.tikz import tikz_report
            notes = tikz_report()["notes"]
            hint = ("；环境提示：" + "；".join(notes)) if notes else ""
            raise ToolError(f"TikZ 编译失败：{exc}{hint}") from exc
        if not obj.local_strokes:
            raise ToolError("TikZ 编译成功但未产生任何笔画，请检查代码")
        self._place_and_add(obj, self._common_pos(args), "添加TikZ",
                               anchor=self._common_anchor(args))
        return self._added_result(obj, missing=self._missing_of(obj))

    def tool_add_equation(self, args: dict) -> dict:
        latex = args.get("latex")
        if not isinstance(latex, str) or not latex.strip():
            raise ToolError("latex 必须是非空 mathtext 公式字符串，如 "
                            r"$F = m a$")
        font_names = self._fonts_by_names(args.get("font_names"))
        try:
            obj = make_equation_object(
                latex, _num(args.get("size_mm", 6.0), "size_mm",
                            lo=1.0, hi=50.0),
                font_names=font_names if font_names is not None
                else self.win._default_font_chain(),
                manager=self.win.font_manager,
                perturb=self._parse_perturb(args.get("perturb"),
                                            args.get("seed")),
            )
        except Exception as exc:
            raise ToolError(f"公式渲染失败（需 matplotlib mathtext 语法）：{exc}")
        if not obj.local_strokes:
            raise ToolError("公式渲染成功但未产生任何笔画")
        self._place_and_add(obj, self._common_pos(args), "添加公式",
                               anchor=self._common_anchor(args))
        return self._added_result(obj, missing=self._missing_of(obj))

    def tool_add_pdf(self, args: dict) -> dict:
        """导入 PDF 指定页的矢量图形与文档文字为可绘制对象。"""
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path 必须是 PDF 文件的绝对路径")
        p = Path(path).expanduser()
        if not p.exists():
            raise ToolError(f"文件不存在：{p}")
        page_num = 1
        if args.get("page") is not None:
            page_num = int(_num(args["page"], "page", lo=1, hi=10000))
        page_index = page_num - 1
        width_mm = args.get("width_mm")
        if width_mm is not None:
            width_mm = _num(width_mm, "width_mm", lo=1.0, hi=2000.0)
        raw_wa = args.get("wobble_amplitude")
        wobble_amp = _num(0.0 if raw_wa is None else raw_wa,
                          "wobble_amplitude", lo=0.0, hi=10.0)
        raw_wl = args.get("wobble_wavelength")
        wobble_wl = _num(20.0 if raw_wl is None else raw_wl,
                         "wobble_wavelength", lo=1.0, hi=500.0)
        text_mode = str(args.get("text_mode") or "auto")
        if text_mode not in ("auto", "font", "outline", "none"):
            raise ToolError("text_mode 只能是 auto / font / outline / none")
        font_names = self._fonts_by_names(args.get("font_names"))
        eff_fonts = (font_names if font_names is not None
                     else self.win._default_font_chain())
        raw_ts = args.get("text_scale")
        text_scale = _num(1.0 if raw_ts is None else raw_ts,
                          "text_scale", lo=0.2, hi=5.0)
        optimize = bool(args.get("optimize", True))
        name = args.get("name")
        if name is not None and not isinstance(name, str):
            raise ToolError("name 必须是字符串")
        from ..content.pdf_import import import_pdf
        try:
            imp = import_pdf(
                str(p), page_index=page_index, target_width_mm=width_mm,
                text_mode=text_mode, font_names=eff_fonts,
                manager=self.win.font_manager, text_scale=text_scale,
                optimize=optimize,
            )
            obj = make_pdf_object(
                str(p),
                page_index=page_index,
                target_width_mm=width_mm,
                name=name,
                wobble_amplitude=wobble_amp,
                wobble_wavelength=wobble_wl,
                perturb=self._parse_perturb(args.get("perturb"),
                                            args.get("seed")),
                seed=args.get("seed"),
                text_mode=text_mode,
                font_names=eff_fonts,
                manager=self.win.font_manager,
                text_scale=text_scale,
                optimize=optimize,
                imported=imp,
            )
        except Exception as exc:
            raise ToolError(f"PDF 导入失败：{exc}") from exc
        if not obj.local_strokes:
            detail = "；".join(imp.warnings) if imp.warnings else "未发现可绘制矢量路径"
            raise ToolError(f"PDF 第 {page_num} 页未提取到任何笔画：{detail}")
        self._place_and_add(obj, self._common_pos(args), "添加PDF",
                              anchor=self._common_anchor(args))
        res = self._added_result(obj, missing=self._missing_of(obj))
        res.update({
            "page": page_num,
            "page_count": imp.page_count,
            "stroke_count": len(obj.local_strokes),
            "raw_stroke_count": imp.raw_stroke_count,
            "text_count": imp.text_count,
            "engine": imp.engine,
        })
        if imp.warnings:
            res["warnings"] = list(imp.warnings)
        return res

    def tool_add_dxf(self, args: dict) -> dict:
        """导入 CAD DXF 图纸的几何实体为可绘制对象。"""
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path 必须是 DXF 文件的绝对路径")
        p = Path(path).expanduser()
        if not p.exists():
            raise ToolError(f"文件不存在：{p}")
        width_mm = args.get("width_mm")
        if width_mm is not None:
            width_mm = _num(width_mm, "width_mm", lo=1.0, hi=2000.0)
        unit = args.get("unit")
        if unit is not None and not isinstance(unit, str):
            raise ToolError("unit 必须是字符串（auto/mm/cm/m/in/ft/pt）")
        layers = args.get("layers")
        if layers is not None:
            if not isinstance(layers, list) or not all(isinstance(x, str) for x in layers):
                raise ToolError("layers 必须是图层名字符串列表")
        raw_wa = args.get("wobble_amplitude")
        wobble_amp = _num(0.0 if raw_wa is None else raw_wa,
                          "wobble_amplitude", lo=0.0, hi=10.0)
        raw_wl = args.get("wobble_wavelength")
        wobble_wl = _num(20.0 if raw_wl is None else raw_wl,
                         "wobble_wavelength", lo=1.0, hi=500.0)
        name = args.get("name")
        if name is not None and not isinstance(name, str):
            raise ToolError("name 必须是字符串")
        from ..content.dxf_import import import_dxf
        try:
            imp = import_dxf(str(p), target_width_mm=width_mm,
                             unit_override=unit, layers=layers)
            obj = make_dxf_object(
                str(p),
                target_width_mm=width_mm,
                unit_override=unit,
                layers=layers,
                name=name,
                wobble_amplitude=wobble_amp,
                wobble_wavelength=wobble_wl,
                perturb=self._parse_perturb(args.get("perturb"),
                                            args.get("seed")),
                seed=args.get("seed"),
                imported=imp,
            )
        except Exception as exc:
            raise ToolError(f"DXF 导入失败：{exc}") from exc
        if not obj.local_strokes:
            detail = "；".join(imp.warnings) if imp.warnings else "未发现可绘制几何实体"
            raise ToolError(f"DXF 未提取到任何笔画：{detail}")
        self._place_and_add(obj, self._common_pos(args), "添加DXF",
                              anchor=self._common_anchor(args))
        res = self._added_result(obj)
        res.update({
            "unit": imp.unit_name,
            "layers": list(imp.layers),
            "stroke_count": len(obj.local_strokes),
        })
        if imp.warnings:
            res["warnings"] = list(imp.warnings)
        return res

    def tool_update_text(self, args: dict) -> dict:
        obj = self._find(args.get("object_id"))
        if obj.locked:
            raise ToolError(f"对象 {obj.id} 已锁定，请先解锁")
        if obj.source.kind != "text":
            raise ToolError(
                f"对象 {obj.id} 不是文本对象（kind={obj.source.kind}）；"
                "请删除后用对应的 add_* 工具重建")
        spec = TextSpec.from_data(obj.source.data)
        text_arg = args.get("text")
        if text_arg is not None:
            if not isinstance(text_arg, str) or not text_arg.strip():
                raise ToolError("text 必须是非空字符串")
        if args.get("font_names") is not None:
            names = self._fonts_by_names(args["font_names"])
            if names:
                spec.font_names = names
        if args.get("size") is not None:
            spec.size = _num(args["size"], "size", lo=1.0, hi=100.0)
        if args.get("line_spacing") is not None:
            spec.line_spacing = _num(args["line_spacing"], "line_spacing",
                                     lo=0.5, hi=5.0)
        if args.get("char_spacing") is not None:
            spec.char_spacing = _num(args["char_spacing"], "char_spacing",
                                     lo=-10.0, hi=50.0)
        if args.get("align") is not None:
            spec.align = self._parse_align(args["align"])
        if args.get("frame_width") is not None:
            spec.frame_width = _num(args["frame_width"], "frame_width",
                                    lo=0.0, hi=2000.0)
        if args.get("fixed_line_height") is not None:
            spec.fixed_line_height = _num(args["fixed_line_height"],
                                          "fixed_line_height", lo=0.0, hi=200.0)
        if args.get("frame_height") is not None:
            spec.frame_height = _num(args["frame_height"], "frame_height",
                                     lo=0.0, hi=2000.0)
        old_fid = str(spec.flow_id or "").strip()
        if args.get("flow_id") is not None:
            spec.flow_id = str(args["flow_id"]).strip()
        if args.get("flow_index") is not None:
            spec.flow_index = int(_num(args["flow_index"], "flow_index", lo=0, hi=9999))
        if args.get("perturb") is not None or args.get("seed") is not None:
            base_p = args.get("perturb")
            if base_p is None:
                base_p = spec.perturb.to_data()
            spec.perturb = self._parse_perturb(base_p, args.get("seed"))
        custom_name = args.get("name")
        if custom_name is not None and not isinstance(custom_name, str):
            raise ToolError("name 必须是字符串")
        from ..fonts.flow import (
            apply_flow_text_edit,
            collect_flow_chain,
            reflow_flow_chain,
            sync_flow_style,
        )
        from ..ui.controller import restore_object, snapshot_object
        new_fid = str(spec.flow_id or "").strip()
        is_tail_text_edit = False
        if text_arg is not None and new_fid and new_fid == old_fid:
            chain_now = collect_flow_chain(self._doc, new_fid)
            if chain_now and obj is not chain_now[0]:
                is_tail_text_edit = True
        if text_arg is not None and not is_tail_text_edit:
            spec.text = text_arg
        rel = self.win._chain_objs_for(old_fid, new_fid)
        if obj not in rel:
            rel.append(obj)
        pre = {id(o): snapshot_object(o) for o in rel}
        sync_style = bool(args.get("sync_flow_style", False))
        try:
            update_text_object(obj, spec, self.win.font_manager, name=custom_name, preserve_position=True)
            if is_tail_text_edit:
                if sync_style:
                    sync_flow_style(self._doc, new_fid, spec)
                apply_flow_text_edit(self._doc, obj, text_arg, self.win.font_manager)
            elif new_fid:
                if sync_style:
                    sync_flow_style(self._doc, new_fid, spec)
                reflow_flow_chain(self._doc, new_fid, self.win.font_manager)
            if old_fid and old_fid != new_fid:
                reflow_flow_chain(self._doc, old_fid, self.win.font_manager)
        except Exception:
            for o in rel:
                restore_object(o, pre[id(o)])
            raise
        entries = [(o, pre[id(o)], snapshot_object(o)) for o in rel]
        self.win.controller.replace_objects(
            entries, f"AI：修改文本（{obj.name}）")
        self.win.canvas.sync_scene()
        out = {
            "ok": True,
            "id": obj.id,
            "name": obj.name,
            "bbox": _bbox_to_ai(self._page, self._world_bbox(obj)),
            "missing": self._missing_of(obj),
            "has_overflow": bool(obj.meta.get("has_overflow")),
            "overflow_count": len(str(obj.meta.get("overflow_text") or "")),
        }
        if new_fid:
            out["flow_id"] = new_fid
            out["flow_index"] = int(spec.flow_index)
        return out

    def tool_move_object(self, args: dict) -> dict:
        obj = self._find(args.get("object_id"))
        if obj.locked:
            raise ToolError(f"对象 {obj.id} 已锁定，请先解锁")
        dx_arg, dy_arg = args.get("dx"), args.get("dy")
        if dx_arg is not None or dy_arg is not None:
            dx = _num(dx_arg, "dx") if dx_arg is not None else 0.0
            dy = _num(dy_arg, "dy") if dy_arg is not None else 0.0
            # AI 语义 y 向下、内部 y 向上：相对平移的 dy 取反
            dx_int, dy_int = dx, -dy
        else:
            pos = _Pos.parse(args, required=True)
            box = self._world_bbox(obj)
            if box.is_empty:
                raise ToolError(f"对象 {obj.id} 没有可见内容，无法定位")
            tx, ty = _page_top_left(self._page, pos)
            anchor = self._common_anchor(args)
            lbox = obj.local_bbox()
            if anchor == "baseline-left" and not lbox.is_empty:
                lx, ly = self._anchor_local(obj, lbox, anchor)
                ax, ay = obj.transform.apply(lx, ly)
            else:
                fx, fy = _ANCHOR_FRACTIONS.get(anchor, (0.0, 0.0))
                ax = box.x0 + fx * box.width
                ay = box.y1 - fy * box.height if fy >= 0.0 else box.y0
            dx_int, dy_int = tx - ax, ty - ay
        self.win.controller.set_transform(
            obj, self._moved_transform(obj, dx_int, dy_int),
            f"AI：移动（{obj.name}）")
        return {"ok": True, "id": obj.id,
                "bbox": _bbox_to_ai(self._page, self._world_bbox(obj))}

    def tool_transform_object(self, args: dict) -> dict:
        obj = self._find(args.get("object_id"))
        if obj.locked:
            raise ToolError(f"对象 {obj.id} 已锁定，请先解锁")
        scale = args.get("scale")
        rotate = args.get("rotate_deg")
        if scale is None and rotate is None:
            raise ToolError("请提供 scale（缩放倍数）和/或 rotate_deg（逆时针°）")
        box = self._world_bbox(obj)
        if box.is_empty:
            raise ToolError(f"对象 {obj.id} 没有可见内容，无法变换")
        c = box.center
        t = obj.transform
        if scale is not None:
            s = _num(scale, "scale", lo=0.01, hi=100.0)
            t = AffineTransform.scale_about(s, s, c) @ t
        if rotate is not None:
            t = AffineTransform.rotate_about(_num(rotate, "rotate_deg"), c) @ t
        self.win.controller.set_transform(
            obj, t, f"AI：变换（{obj.name}）")
        return {"ok": True, "id": obj.id,
                "bbox": _bbox_to_ai(self._page, self._world_bbox(obj))}

    def tool_remove_object(self, args: dict) -> dict:
        obj = self._find(args.get("object_id"))
        fid = str(obj.source.data.get("flow_id", "") or "").strip() if obj.source.kind == "text" else ""
        if fid:
            from ..fonts.flow import prepare_flow_head_removal, reflow_flow_chain
            from ..ui.controller import snapshot_object
            surviving = [o for o in self.win._chain_objs_for(fid) if o is not obj]
            pre = {id(o): snapshot_object(o) for o in surviving}
            stack = self.win.controller.undo_stack
            stack.beginMacro("AI：删除对象")
            try:
                prepare_flow_head_removal(self._doc, [obj])
                self.win.controller.remove_object(obj)
                reflow_flow_chain(self._doc, fid, self.win.font_manager)
                entries = [(o, pre[id(o)], snapshot_object(o)) for o in surviving]
                if entries:
                    self.win.controller.replace_objects(entries, "串联重排")
            finally:
                stack.endMacro()
            self.win.canvas.sync_scene()
        else:
            self.win.controller.remove_object(obj)
        return {"ok": True}

    def tool_clear_page(self, args: dict) -> dict:
        objs = list(self._doc.objects)
        if not objs:
            return {"ok": True, "removed": 0}
        fids = []
        for o in objs:
            if o.source.kind == "text":
                fid = str(o.source.data.get("flow_id", "") or "").strip()
                if fid and fid not in fids:
                    fids.append(fid)
        if fids:
            from ..fonts.flow import prepare_flow_head_removal, reflow_flow_chain
            from ..ui.controller import snapshot_object
            removed_ids = {id(o) for o in objs}
            surviving = [o for o in self.win._chain_objs_for(*fids) if id(o) not in removed_ids]
            pre = {id(o): snapshot_object(o) for o in surviving}
            stack = self.win.controller.undo_stack
            stack.beginMacro("AI：清空页面")
            try:
                prepare_flow_head_removal(self._doc, objs)
                self.win.controller.remove_objects(objs)
                for fid in fids:
                    reflow_flow_chain(self._doc, fid, self.win.font_manager)
                entries = [(o, pre[id(o)], snapshot_object(o)) for o in surviving]
                if entries:
                    self.win.controller.replace_objects(entries, "串联重排")
            finally:
                stack.endMacro()
            self.win.canvas.sync_scene()
        else:
            self.win.controller.remove_objects(objs)
        return {"ok": True, "removed": len(objs)}

    # ============================================================ 文件
    def tool_open_project(self, args: dict) -> dict:
        from .. import recovery
        from ..machine.serial_link import State as LinkState
        if self.win.machine_panel.link.state in (LinkState.RUNNING, LinkState.PAUSED):
            raise ToolError("作业进行中或已暂停，禁止打开其他项目")
        path = str(args.get("path") or "")
        if not path:
            raise ToolError("path 不能为空（.wsproj 文件绝对路径）")
        p = Path(path).expanduser()
        if not p.exists():
            raise ToolError(f"文件不存在：{p}")
        if getattr(self.win, "_dirty", False):
            try:
                recovery.write(self.win._collect_project(include_history=False))
            except Exception:
                pass
        if not self.win._load_project_path(str(p.resolve()), interactive=False):
            raise ToolError(f"打开失败：{p}（详见软件状态栏/日志）")
        return {"ok": True, "path": str(p),
                "object_count": len(self._doc.objects)}

    def tool_save_project(self, args: dict) -> dict:
        path = args.get("path") or self.win.project_path
        if not path:
            raise ToolError("当前文档尚未保存过，请提供 path（.wsproj 绝对路径）")
        p = Path(str(path)).expanduser().resolve()
        if p.suffix.lower() != ".wsproj":
            p = p.with_suffix(".wsproj")
        p.parent.mkdir(parents=True, exist_ok=True)
        # 与手动保存同一套保护：文件在别处被改过就拒绝——AI 不能替用户
        # 决定要不要覆盖别人写进去的内容，让用户在界面里选
        expect = None
        if self.win.project_path and Path(self.win.project_path).resolve() == p:
            expect = self.win._file_stamp
        try:
            save_project(str(p), self.win._collect_project(), expect=expect)
        except ExternalChangeError as exc:
            raise ToolError(
                f"文件已被外部修改：{p}（磁盘上那份 {exc.actual.mtime_text()}）。"
                "请在 WriterStudio 里保存并选择「覆盖保存 / 另存为 / 重新载入」。") from None
        self.win._set_current_path(str(p))    # 登记 + 刷新磁盘指纹
        self.win._mark_clean()
        try:
            self.win.controller.undo_stack.setClean()
        except Exception:
            pass
        return {"ok": True, "path": str(p),
                "object_count": len(self._doc.objects)}

    def _resolve_rotate_180(self, page_index: int, duplex_mode: str) -> bool:
        doc = self._doc
        mode = str(duplex_mode or "follow").strip()
        if mode == "follow":
            return doc.should_rotate_page_180(page_index)
        if mode not in VALID_DUPLEX_MODES:
            raise ToolError(f"duplex_mode 只能是 follow / {sorted(VALID_DUPLEX_MODES)} 之一")
        if len(doc.pages) <= 1 or mode == DUPLEX_NONE:
            return False
        page_no = page_index + 1
        if mode == DUPLEX_EVEN:
            return page_no % 2 == 0
        if mode == DUPLEX_ODD:
            return page_no % 2 == 1
        return False

    def tool_export_gcode(self, args: dict) -> dict:
        path = str(args.get("path") or "")
        if not path:
            raise ToolError("path 不能为空（.gcode 文件绝对路径）")
        doc = self._doc
        idx_arg = args.get("page_index")
        page_index = (
            doc.current_page_index if idx_arg is None
            else int(_num(idx_arg, "page_index", lo=0, hi=max(0, doc.page_count - 1)))
        )
        target_pg = doc.pages[page_index]
        if not target_pg.objects:
            raise ToolError("目标页面为空，没有可导出的内容")
        optimize = bool(args.get("optimize", True))
        duplex_mode = str(args.get("duplex_mode") or "follow")
        rotate_180 = self._resolve_rotate_180(page_index, duplex_mode)
        self.win.global_perturb.flush()
        cfg = self.win._machine_config()
        anchor = self.win._start_anchor(page_index=page_index, rotate_180=rotate_180)
        start, offset = anchor if anchor is not None else (None, (0.0, 0.0))
        from ..machine.gcode_gen import generate_from_document
        result = generate_from_document(
            doc, cfg, optimize=optimize, start_point=start, start_offset=offset,
            rotate_180=rotate_180, page_index=page_index,
        )
        p = Path(path).expanduser().resolve()
        if p.suffix.lower() not in (".gcode", ".nc", ".ngc"):
            raise ToolError("G-code 导出路径后缀必须是 .gcode / .nc / .ngc")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(result.text(), encoding="utf-8")
        return {
            "ok": True, "path": str(p),
            "page_index": page_index,
            "rotated_180": rotate_180,
            "lines": len(result.lines),
            "strokes": result.stroke_count,
            "draw_length_mm": round(result.draw_length, 1),
            "travel_length_mm": round(result.travel_length, 1),
            "stripped_forbidden_count": int(getattr(result, "stripped_forbidden_count", 0) or 0),
            "stripped_forbidden_commands": list(getattr(result, "stripped_forbidden_commands", []) or []),
            "estimated_seconds": round(result.estimated_seconds),
            "note": "G-code 已生成。发送到机器请在软件「机器」面板连接后"
                    "点「发送到机器」，发送前建议先用界面预览确认",
        }

    def tool_export_pages_gcode(self, args: dict) -> dict:
        """将多页文档按页批量导出为独立的 .gcode 文件，支持自定义命名与奇偶双面 180° 旋转。"""
        out_dir = str(args.get("out_dir") or "").strip()
        if not out_dir:
            raise ToolError("out_dir 不能为空（输出文件夹绝对路径）")
        doc = self._doc
        pages_arg = args.get("pages")
        if pages_arg is None:
            indices = list(range(doc.page_count))
        elif isinstance(pages_arg, list) and pages_arg:
            indices = [int(_num(v, "pages[]", lo=0, hi=max(0, doc.page_count - 1))) for v in pages_arg]
        else:
            raise ToolError("pages 必须是非空的 0 起始页下标列表")

        import re as _re
        raw_prefix = str(args.get("prefix") or "page").strip() or "page"
        prefix = _re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", raw_prefix).replace("..", "_").strip("._ ")
        if not prefix:
            prefix = "page"
        optimize = bool(args.get("optimize", True))
        duplex_mode = str(args.get("duplex_mode") or "follow")
        d = Path(out_dir).expanduser().resolve()
        d.mkdir(parents=True, exist_ok=True)
        self.win.global_perturb.flush()
        cfg = self.win._machine_config()
        from ..machine.gcode_gen import generate_from_document

        files = []
        rotated_count = 0
        stripped_total = 0
        stripped_cmds_all: list[str] = []
        for p_idx in indices:
            if not doc.pages[p_idx].objects:
                continue
            rot = self._resolve_rotate_180(p_idx, duplex_mode)
            if rot:
                rotated_count += 1
            anchor = self.win._start_anchor(page_index=p_idx, rotate_180=rot)
            start, offset = anchor if anchor is not None else (None, (0.0, 0.0))
            res = generate_from_document(
                doc, cfg, optimize=optimize, start_point=start, start_offset=offset,
                rotate_180=rot, page_index=p_idx,
            )
            fp = (d / f"{prefix}_{p_idx + 1:03d}.gcode").resolve()
            if fp.parent != d:
                raise ToolError(f"非法输出文件名：{raw_prefix!r}")
            fp.write_text(res.text(), encoding="utf-8")
            page_stripped_n = int(getattr(res, "stripped_forbidden_count", 0) or 0)
            page_stripped_cmds = list(getattr(res, "stripped_forbidden_commands", []) or [])
            stripped_total += page_stripped_n
            for cmd in page_stripped_cmds:
                if cmd not in stripped_cmds_all:
                    stripped_cmds_all.append(cmd)
            files.append({
                "page_index": p_idx,
                "page_no": p_idx + 1,
                "path": str(fp),
                "strokes": res.stroke_count,
                "rotated_180": rot,
                "draw_length_mm": round(res.draw_length, 1),
                "stripped_forbidden_count": page_stripped_n,
                "stripped_forbidden_commands": page_stripped_cmds,
            })
        if not files:
            raise ToolError("所选页面均为空，没有可导出的内容")
        return {
            "ok": True,
            "out_dir": str(d),
            "exported_count": len(files),
            "rotated_count": rotated_count,
            "stripped_forbidden_count": stripped_total,
            "stripped_forbidden_commands": stripped_cmds_all,
            "files": files,
        }

    def tool_export_pdf(self, args: dict) -> dict:
        """把当前页面或指定多页合并导出为 1:1 物理尺寸的矢量 PDF 文档。"""
        path = str(args.get("path") or "").strip()
        if not path:
            raise ToolError("path 不能为空（.pdf 文件绝对路径）")
        doc = self._doc
        pages_arg = args.get("pages")
        all_pages = bool(args.get("all_pages", False))
        if pages_arg is not None:
            if not isinstance(pages_arg, list) or not pages_arg:
                raise ToolError("pages 必须是非空的 0 起始页下标列表")
            indices = [int(_num(v, "pages[]", lo=0, hi=max(0, doc.page_count - 1))) for v in pages_arg]
        elif all_pages:
            indices = list(range(doc.page_count))
        else:
            indices = [doc.current_page_index]

        p = Path(path).expanduser().resolve()
        if p.suffix.lower() != ".pdf":
            p = p.with_suffix(".pdf")
        p.parent.mkdir(parents=True, exist_ok=True)
        transparent = bool(args.get("transparent", False))
        self.win.global_perturb.flush()
        if len(indices) == 1:
            idx0 = indices[0]
            if not doc.pages[idx0].objects:
                raise ToolError("目标页面为空，没有可导出的内容")
            from ..export import save_pages_pdf
            n_pages, count = save_pages_pdf(doc, str(p), [idx0], transparent=transparent)
            page = doc.pages[idx0].page
        else:
            if not any(doc.pages[i].objects for i in indices):
                raise ToolError("所选页面均为空，没有可导出的内容")
            from ..export import save_pages_pdf
            n_pages, count = save_pages_pdf(doc, str(p), indices, transparent=transparent)
            page = doc.pages[indices[0]].page
        return {
            "ok": True, "path": str(p), "object_count": count,
            "page_count": n_pages,
            "width_mm": page.width, "height_mm": page.height,
            "transparent": transparent,
        }

    def tool_export_dxf(self, args: dict) -> dict:
        """把当前页面导出为 CAD DXF 图纸（AC1015 ASCII DXF，单位 mm，按对象分图层）。"""
        path = str(args.get("path") or "").strip()
        if not path:
            raise ToolError("path 不能为空（.dxf 文件绝对路径）")
        if not self._doc.objects:
            raise ToolError("文档为空，没有可导出的内容")
        p = Path(path).expanduser().resolve()
        if p.suffix.lower() != ".dxf":
            p = p.with_suffix(".dxf")
        p.parent.mkdir(parents=True, exist_ok=True)
        self.win.global_perturb.flush()
        from ..export import save_page_dxf
        count = save_page_dxf(self._doc, str(p))
        page = self._page
        return {
            "ok": True, "path": str(p), "object_count": count,
            "width_mm": page.width, "height_mm": page.height,
            "unit": "mm",
        }

    # ============================================================ 机器辅助
    def tool_pen_test(self, args: dict) -> dict:
        """单次落笔/抬笔测试（用于换笔/换纸时标定落笔深度）。

        action: tap（默认，落笔停顿 hold_ms 后自动抬回）/ down（落笔不抬回）/ up（立即抬笔）。
        z: 可选临时测试深度(mm)，仅 Z 轴笔控且 action 为 tap/down 时生效。
        hold_ms: tap 模式的下压保持时长(100~10000 ms，默认 1500)。
        apply_z: 为 true 且给出 z 时，把该深度同步写入面板「落笔 Z」参数。
        """
        from ..machine.config import PEN_LASER, PEN_Z
        from ..machine.serial_link import State as LinkState

        action = str(args.get("action") or "tap").strip().lower()
        if action not in ("tap", "down", "up"):
            raise ToolError(f"action 只能是 tap/down/up，收到：{action!r}")

        mp = self.win.machine_panel
        link = mp.link
        if not link.connected:
            raise ToolError("未连接机器：请先在软件「机器控制」面板连接串口")
        if link.state in (LinkState.RUNNING, LinkState.PAUSED):
            raise ToolError("作业进行中或已暂停，无法执行落笔测试")
        if link.state is LinkState.ALARM:
            raise ToolError("机器处于 ALARM 状态，请先回零（$H）或解锁（$X）")

        z_raw = args.get("z")
        to_z = _num(z_raw, "z", lo=-10.0, hi=50.0) if z_raw is not None else None
        hold_ms = int(_num(args.get("hold_ms", 1500),
                           "hold_ms", lo=100, hi=5000))
        apply_z = bool(args.get("apply_z", False))

        cfg = mp.current_config()
        if cfg.pen_mode == PEN_LASER and action == "down":
            raise ToolError("激光模式下禁止执行持续下压/常亮（action='down'）")
        if apply_z and to_z is not None and cfg.pen_mode == PEN_Z:
            if abs(to_z - cfg.pen_up_z) < 1e-9:
                raise ToolError(
                    f"落笔深度 to_z ({to_z}) 不能等于抬笔高度 pen_up_z ({cfg.pen_up_z})"
                )
            mp.pen_down_z.setValue(to_z)
            mp.config.pen_down_z = to_z
            cfg = mp.current_config()

        if action == "up":
            cmds = mp.pen_up_now()
        elif action == "down":
            cmds = mp.pen_test(to_z=to_z, hold_ms=0)
        else:
            cmds = mp.pen_test(to_z=to_z, hold_ms=hold_ms)

        if not cmds:
            raise ToolError("发送抬/落笔测试指令失败，请检查串口连接状态")
        return {
            "ok": True,
            "action": action,
            "pen_mode": cfg.pen_mode,
            "commands": cmds,
            "pen_down_z": round(float(cfg.pen_down_z), 3),
            "pen_up_z": round(float(cfg.pen_up_z), 3),
            "tested_z": round(float(to_z if to_z is not None else cfg.pen_down_z), 3),
            "hold_ms": hold_ms if action == "tap" else 0,
            "applied_z": bool(apply_z and to_z is not None and cfg.pen_mode == PEN_Z),
        }

    def tool_set_start_origin(self, args: dict) -> dict:
        """把当前机器笔位设为写字起点（或移除起点标记）。

        clear: 为 true 时清除当前起点标记。
        mode: canvas（默认，把内容包围盒左下角对齐当前笔位）/
              register（笔位校准：把画布参考标记处与当前笔位绑定，适合套打填表）。
        page_x / page_y: 可选页面坐标(mm，左上原点 y 向下)；mode=register 时
              同时将红色参考标记放到该页面点并校准（省略则复用已有标记）。
        """
        from ..machine.serial_link import State as LinkState
        mp = self.win.machine_panel
        if mp.link.state in (LinkState.RUNNING, LinkState.PAUSED):
            raise ToolError("作业进行中或已暂停，禁止修改或清除写字起点")
        if bool(args.get("clear", False)):
            self.win._on_remove_start_marker()
            return {"ok": True, "cleared": True, "mode": "none"}

        mode = str(args.get("mode") or "canvas").strip().lower()
        if mode not in ("canvas", "register"):
            raise ToolError(f"mode 只能是 canvas 或 register，收到：{mode!r}")

        if not mp.link.connected:
            raise ToolError("未连接机器：请先在软件「机器控制」面板连接串口")
        pos = self.win._read_machine_pos()
        if pos is None:
            raise ToolError("尚未收到机器坐标回报，请稍等状态刷新后再试")

        px_raw, py_raw = args.get("page_x"), args.get("page_y")
        if (px_raw is None) != (py_raw is None):
            raise ToolError("page_x 与 page_y 必须成对提供（页面左上原点，y 向下，mm）")

        page = self._page
        if mode == "register":
            if px_raw is not None:
                px = _num(px_raw, "page_x")
                py = _num(py_raw, "page_y")
                page_pt = _page_top_left(page, _Pos(px, py))
                mp.start_point.pen_marker = self.win._canvas_page_to_machine(page_pt)
            elif mp.start_point.pen_marker is None:
                raise ToolError(
                    "笔位校准需要先放置起点标记：请传入 page_x/page_y（如表格框角），"
                    "或在软件画布上先手动标记起点")
            self.win._register_pen_at(pos)
        else:
            self.win._set_start_from_machine(
                pos,
                f"AI：已将当前笔位 ({pos[0]:.1f}, {pos[1]:.1f}) mm 设为写字起点")

        marker_m = mp.start_point.pen_marker
        marker_page_ai = None
        if marker_m is not None:
            mx_p, my_p = self.win._machine_to_canvas_page(marker_m)
            marker_page_ai = {
                "x": round(mx_p, 3),
                "y": round(page.height - my_p, 3),
            }
        return {
            "ok": True,
            "mode": mp.start_point.mode,
            "machine_xy": [round(pos[0], 3), round(pos[1], 3)],
            "marker_page_ai": marker_page_ai,
        }

    def tool_get_machine_settings(self, args: dict) -> dict:
        """读取当前机器控制面板的完整参数与连接/起点状态快照。"""
        mp = self.win.machine_panel
        cfg = mp.current_config()
        pstate = mp.panel_state()
        sp = mp.current_start_point()
        return {
            "ok": True,
            "pen_mode": cfg.pen_mode,
            "pen_up_z": round(float(cfg.pen_up_z), 3),
            "pen_down_z": round(float(cfg.pen_down_z), 3),
            "pen_z_feed": round(float(cfg.pen_z_feed), 1),
            "stroke_taper_mm": round(float(cfg.stroke_taper_mm), 3),
            "entry_taper_mm": round(float(cfg.entry_taper_mm), 3),
            "pressure_enabled": bool(getattr(cfg, "pressure_enabled", False)),
            "pressure_depth_mm": round(float(getattr(cfg, "pressure_depth_mm", 0.8)), 3),
            "pressure_gamma": round(float(getattr(cfg, "pressure_gamma", 0.85)), 3),
            "pen_down_s": int(cfg.pen_down_s),
            "pen_down_angle": int(cfg.pen_down_angle),
            "pen_up_s": int(cfg.pen_up_s),
            "laser_power": int(cfg.laser_power),
            "laser_preview_power": int(cfg.laser_preview_power),
            "pen_on_delay": round(float(cfg.pen_on_delay), 3),
            "pen_off_delay": round(float(cfg.pen_off_delay), 3),
            "draw_feed": round(float(cfg.draw_feed), 1),
            "travel_feed": round(float(cfg.travel_feed), 1),
            "swap_xy": bool(cfg.swap_xy),
            "invert_x": bool(cfg.invert_x),
            "invert_y": bool(cfg.invert_y),
            "order_mode": str(cfg.order_mode),
            "simplify_mm": round(float(cfg.simplify_mm), 3),
            "return_to_start": bool(cfg.return_to_start),
            "custom_start_gcode": str(cfg.custom_start_gcode),
            "custom_end_gcode": str(cfg.custom_end_gcode),
            "forbidden_commands": str(getattr(cfg, "forbidden_commands", "") or ""),
            "baud": int(mp.baud()),
            "jog_step": round(float(pstate["jog_step"]), 3),
            "jog_feed": int(pstate["jog_feed"]),
            "single_step": bool(pstate["single_step"]),
            "sleep_after": bool(pstate["sleep_after"]),
            "auto_register_on_send": bool(pstate.get("auto_register_on_send", False)),
            "dtr": bool(pstate["dtr"]),
            "rts": bool(pstate["rts"]),
            "param_load_mode": str(mp.param_load_mode()),
            "connected": bool(mp.link.connected),
            "link_state": str(mp.link.state.value),
            "start_point": {
                "mode": sp.mode,
                "point": [round(float(sp.point[0]), 3),
                          round(float(sp.point[1]), 3)],
                "pen_marker": (
                    [round(float(sp.pen_marker[0]), 3),
                     round(float(sp.pen_marker[1]), 3)]
                    if sp.pen_marker is not None else None
                ),
            },
        }

    def tool_set_machine_settings(self, args: dict) -> dict:
        """修改机器控制面板参数（支持局部更新、校验、UI 同步与持久化控制）。

        注意：
        * Z 轴模式同时兼容弹簧回位笔架（pen_down_z > pen_up_z，如 6.0 / 0.0）
          与传统负向 CNC（pen_down_z < pen_up_z），仅禁止两者相等；
        * 轴映射（swap_xy/invert_x/invert_y）变更后会同步刷新主窗口轴基线
          与画布原点/标记，避免笔位校准错位；
        * persist=False 时仅对本次会话生效，退出软件不会覆盖磁盘原配置。
        """
        from ..machine.config import GCodeConfig, PEN_MODES, PEN_SERVO_ANGLE, PEN_Z
        from ..machine.serial_link import State as LinkState
        from ..machine.start_point import StartPoint
        from ..settings import PARAM_MODE_FILE, PARAM_MODE_LAST
        from ..ui.machine_panel import _BAUD_RATES

        allowed_keys = {
            "pen_mode", "pen_up_z", "pen_down_z", "pen_z_feed",
            "stroke_taper_mm", "entry_taper_mm",
            "pressure_enabled", "pressure_depth_mm", "pressure_gamma",
            "pen_down_s", "pen_down_angle", "pen_up_s",
            "laser_power", "laser_preview_power",
            "pen_on_delay", "pen_off_delay",
            "draw_feed", "travel_feed",
            "swap_xy", "invert_x", "invert_y",
            "order_mode", "simplify_mm", "return_to_start",
            "custom_start_gcode", "custom_end_gcode", "forbidden_commands",
            "baud", "jog_step", "jog_feed",
            "single_step", "sleep_after", "auto_register_on_send", "dtr", "rts",
            "param_load_mode", "persist",
        }
        unknown = sorted(k for k in args.keys() if k not in allowed_keys)
        if unknown:
            raise ToolError(
                f"未知的机器参数字段：{', '.join(unknown)}。"
                f"可用字段：{', '.join(sorted(allowed_keys))}")

        mp = self.win.machine_panel
        if mp.link.state in (LinkState.RUNNING, LinkState.PAUSED):
            raise ToolError("作业进行中或已暂停，禁止远程修改机器参数（请先完成或中止作业）")

        def _bool_val(v, name: str) -> bool:
            if isinstance(v, bool):
                return v
            raise ToolError(f"{name} 必须是布尔值 (true/false)，收到：{v!r}")

        def _int_val(v, name: str, lo: int, hi: int) -> int:
            if isinstance(v, bool):
                raise ToolError(f"{name} 必须是整数，不能是布尔值")
            n = _num(v, name, lo=float(lo), hi=float(hi))
            iv = int(round(n))
            if abs(n - iv) > 1e-6:
                raise ToolError(f"{name} 必须是整数，收到：{v!r}")
            return iv

        cfg = mp.current_config()
        pstate = mp.panel_state()
        new_baud = mp.baud()
        new_load_mode = mp.param_load_mode()
        updated: list[str] = []

        # 1) 抬落笔方式（先于 Z/S 联合校验；兼容下划线别名 servo_angle -> servo-angle）
        if "pen_mode" in args and args["pen_mode"] is not None:
            mode = str(args["pen_mode"]).strip().lower()
            if mode == "servo_angle":
                mode = PEN_SERVO_ANGLE
            if mode not in PEN_MODES:
                raise ToolError(
                    f"pen_mode 只能是 {' / '.join(PEN_MODES.keys())}，收到：{mode!r}")
            cfg.pen_mode = mode
            updated.append("pen_mode")

        # 2) 浮点参数校验
        float_specs = (
            ("pen_up_z", -10.0, 50.0),
            ("pen_down_z", -10.0, 50.0),
            ("pen_z_feed", 1.0, 20000.0),
            ("stroke_taper_mm", 0.0, 5.0),
            ("entry_taper_mm", 0.0, 5.0),
            ("pressure_depth_mm", 0.0, 3.0),
            ("pressure_gamma", 0.3, 3.0),
            ("pen_on_delay", 0.0, 5.0),
            ("pen_off_delay", 0.0, 5.0),
            ("draw_feed", 1.0, 20000.0),
            ("travel_feed", 1.0, 30000.0),
            ("simplify_mm", 0.0, 1.0),
        )
        for key, lo, hi in float_specs:
            if key in args and args[key] is not None:
                setattr(cfg, key, _num(args[key], key, lo=lo, hi=hi))
                updated.append(key)

        # 3) 整数参数校验
        int_specs = (
            ("pen_down_s", 0, 30000),
            ("pen_down_angle", 0, 30000),
            ("pen_up_s", 0, 30000),
            ("laser_power", 0, 30000),
            ("laser_preview_power", 0, 30000),
        )
        for key, lo, hi in int_specs:
            if key in args and args[key] is not None:
                setattr(cfg, key, _int_val(args[key], key, lo, hi))
                updated.append(key)

        # 4) 布尔配置项
        for key in ("swap_xy", "invert_x", "invert_y", "return_to_start", "pressure_enabled"):
            if key in args and args[key] is not None:
                setattr(cfg, key, _bool_val(args[key], key))
                updated.append(key)

        # 5) 顺序与自定义 G-code
        if "order_mode" in args and args["order_mode"] is not None:
            om = str(args["order_mode"]).strip().lower()
            if om not in ("reading", "shortest"):
                raise ToolError(f"order_mode 只能是 reading 或 shortest，收到：{om!r}")
            cfg.order_mode = om
            updated.append("order_mode")
        from ..machine.config import merge_forbidden_commands
        if "forbidden_commands" in args and args["forbidden_commands"] is not None:
            if not isinstance(args["forbidden_commands"], str):
                raise ToolError("forbidden_commands 必须是字符串")
            # 与本机已有禁用指令取并集：允许 AI 追加新禁令，禁止削弱或清空用户禁令
            cfg.forbidden_commands = merge_forbidden_commands(
                cfg.forbidden_commands, args["forbidden_commands"]
            )
            updated.append("forbidden_commands")
        for key in ("custom_start_gcode", "custom_end_gcode"):
            if key in args and args[key] is not None:
                if not isinstance(args[key], str):
                    raise ToolError(f"{key} 必须是字符串")
                raw_lines = [
                    ln.strip()
                    for ln in args[key].replace("\r\n", "\n").replace("\r", "\n").split("\n")
                    if ln.strip()
                ]
                setattr(cfg, key, "\n".join(raw_lines))
                updated.append(key)

        # 6) Z 轴逻辑一致性：正负方向皆合法，仅禁止抬笔与落笔 Z 完全相等
        if cfg.pen_mode == PEN_Z and abs(cfg.pen_down_z - cfg.pen_up_z) < 1e-9:
            raise ToolError(
                f"Z 轴模式下 pen_down_z ({cfg.pen_down_z}) 与 pen_up_z "
                f"({cfg.pen_up_z}) 不能相等，否则无法完成抬落笔动作")

        # 7) 面板散项（波特率、点动、串口电平、单步/休眠、参数读取模式）
        if "baud" in args and args["baud"] is not None:
            b = _int_val(args["baud"], "baud", 9600, 250000)
            if b not in _BAUD_RATES:
                raise ToolError(
                    f"baud 必须是支持列表之一 {_BAUD_RATES}，收到：{b}")
            if mp.link.connected and b != mp.baud():
                raise ToolError("当前串口已连接，请先断开连接再修改波特率")
            new_baud = b
            updated.append("baud")
        if "jog_step" in args and args["jog_step"] is not None:
            pstate["jog_step"] = _num(args["jog_step"], "jog_step", lo=0.1, hi=100.0)
            updated.append("jog_step")
        if "jog_feed" in args and args["jog_feed"] is not None:
            pstate["jog_feed"] = _int_val(args["jog_feed"], "jog_feed", 10, 20000)
            updated.append("jog_feed")
        for key in ("single_step", "sleep_after", "auto_register_on_send", "dtr", "rts"):
            if key in args and args[key] is not None:
                pstate[key] = _bool_val(args[key], key)
                updated.append(key)
        if "param_load_mode" in args and args["param_load_mode"] is not None:
            lm = str(args["param_load_mode"]).strip().lower()
            if lm not in (PARAM_MODE_LAST, PARAM_MODE_FILE):
                raise ToolError(
                    f"param_load_mode 只能是 {PARAM_MODE_LAST} 或 "
                    f"{PARAM_MODE_FILE}，收到：{lm!r}")
            new_load_mode = lm
            updated.append("param_load_mode")

        persist = _bool_val(args.get("persist", True), "persist")

        if not persist:
            disk_cfg = GCodeConfig()
            self.win.settings.load_machine_into(disk_cfg, StartPoint())
            disk_pstate = self.win.settings.panel_state()
            disk_baud = self.win.settings.baud()
            disk_load_mode = self.win.settings.param_load_mode()

        # 全部校验通过后再一次性写入 UI，保证校验失败时无部分污染
        mp.config = cfg
        mp._apply_config_to_ui()
        mp.apply_panel_state(pstate)
        mp.set_baud(new_baud)
        mp.set_param_load_mode(new_load_mode)
        # 显式同步主窗口轴基线与画布原点/起点标记（_apply_config_to_ui 屏蔽了轴复选框信号）
        self.win._on_machine_config_changed()

        if persist:
            self.win._session_only_overrides = {}
            self.win.settings.save_machine(mp.current_config(),
                                           mp.current_start_point())
            self.win.settings.set_panel_state(**mp.panel_state())
            self.win.settings.set_baud(mp.baud())
            self.win.settings.set_param_load_mode(mp.param_load_mode())
            self.win.settings.sync()
        else:
            overrides = getattr(self.win, "_session_only_overrides", None)
            if not isinstance(overrides, dict):
                overrides = {}
                self.win._session_only_overrides = overrides
            cur_cfg = mp.current_config()
            cur_pstate = mp.panel_state()
            cur_baud = mp.baud()
            cur_load_mode = mp.param_load_mode()
            for field in updated:
                if field == "baud":
                    okey = "baud"
                    dval, nval = disk_baud, cur_baud
                elif field == "param_load_mode":
                    okey = "param_load_mode"
                    dval, nval = disk_load_mode, cur_load_mode
                elif field in cur_pstate:
                    okey = f"panel:{field}"
                    dval, nval = disk_pstate[field], cur_pstate[field]
                else:
                    okey = f"cfg:{field}"
                    dval, nval = getattr(disk_cfg, field), getattr(cur_cfg, field)
                if okey in overrides:
                    overrides[okey] = (overrides[okey][0], nval)
                else:
                    overrides[okey] = (dval, nval)

        warnings: list[str] = []
        if new_load_mode == PARAM_MODE_FILE:
            warnings.append(
                "当前参数读取策略为 from_file，后续 open_project 会以项目文件内保存的"
                "机器参数覆盖面板值（可设 param_load_mode='last_used' 保持当前机型参数）")

        snapshot = self.tool_get_machine_settings({})
        snapshot["updated"] = updated
        snapshot["persisted"] = persist
        if warnings:
            snapshot["warnings"] = warnings
        return snapshot

    # ============================================================ 检查
    def tool_check_layout(self, args: dict) -> dict:
        page = self._page
        boxes = {}
        for o in self._doc.objects:
            if o.visible:
                b = self._world_bbox(o)
                if not b.is_empty:
                    boxes[o.id] = b
        issues = []
        margin_box = page.margin_bbox()
        for oid, b in boxes.items():
            out = (b.x0 < -_EPS or b.y0 < -_EPS
                   or b.x1 > page.width + _EPS or b.y1 > page.height + _EPS)
            if out:
                issues.append({
                    "type": "out_of_page", "severity": "error",
                    "object_ids": [oid],
                    "message": f"对象 {oid} 超出页面范围",
                    "bbox": _bbox_to_ai(page, b),
                })
                continue
            if (b.x0 < margin_box.x0 - _EPS or b.y0 < margin_box.y0 - _EPS
                    or b.x1 > margin_box.x1 + _EPS
                    or b.y1 > margin_box.y1 + _EPS):
                issues.append({
                    "type": "crosses_margin", "severity": "warning",
                    "object_ids": [oid],
                    "message": f"对象 {oid} 越过页边距（边距 "
                               f"{page.margin}mm），打印机物理边界可能裁切",
                    "bbox": _bbox_to_ai(page, b),
                })
        ids = sorted(boxes)
        for i, a in enumerate(ids):
            for b_id in ids[i + 1:]:
                inter = _bbox_intersection(boxes[a], boxes[b_id])
                if inter is None:
                    continue
                area = inter.width * inter.height
                if area > _OVERLAP_AREA:
                    objs = {o.id: o for o in self._doc.objects}
                    issues.append({
                        "type": "overlap", "severity": "warning",
                        "object_ids": [a, b_id],
                        "message": (
                            f"对象 {a}（{self._obj_summary(objs[a])[:24]}）"
                            f"与 {b_id}（{self._obj_summary(objs[b_id])[:24]}）"
                            f"重叠约 {area:.0f} mm²"),
                        # 相交矩形：程序化修版（挪谁、挪多少）直接用它算，
                        # 不必自己再解析两个 bbox
                        "overlap_bbox": _bbox_to_ai(page, inter),
                        "overlap_area_mm2": round(area, 1),
                        "bbox": {a: _bbox_to_ai(page, boxes[a]),
                                 b_id: _bbox_to_ai(page, boxes[b_id])},
                    })
        return {
            "page": {"width_mm": page.width, "height_mm": page.height,
                     "margin_mm": page.margin},
            "objects": {oid: _bbox_to_ai(page, b) for oid, b in boxes.items()},
            "issues": issues,
            "ok": not any(i["severity"] == "error" for i in issues),
        }

    def tool_render_preview(self, args: dict) -> dict:
        """整页渲染为 PNG。

        ``include_references=true`` 时把参考图层（底图）按各自透明度一并
        画出——套打表单时用它核对内容与底图是否对齐（不开启时只画书写
        内容，保持与输出一致）。
        """
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPainterPath

        _MAX_PREVIEW_PIXELS = 16_000_000
        page = self._page
        width_px = int(_num(args.get("width_px", 1024), "width_px",
                            lo=200, hi=4000))
        scale = width_px / page.width
        height_px = max(1, int(round(page.height * scale)))
        if width_px * height_px > _MAX_PREVIEW_PIXELS:
            ratio = (_MAX_PREVIEW_PIXELS / float(width_px * height_px)) ** 0.5
            width_px = max(1, int(width_px * ratio))
            height_px = max(1, int(height_px * ratio))
            scale = width_px / page.width
        img = QImage(width_px, height_px, QImage.Format_RGB32)
        img.fill(QColor("#ffffff"))
        painter = QPainter(img)
        painter.setRenderHint(QPainter.Antialiasing)
        # 页面边框 + 页边距参考线（AI 坐标系一致：左上原点、y 向下）
        painter.setPen(QPen(QColor("#999999"), 1.0))
        painter.drawRect(QRectF(0.5, 0.5, width_px - 1, height_px - 1))
        m = page.margin * scale
        if m > 2:
            painter.setPen(QPen(QColor("#dddddd"), 1.0, Qt.DashLine))
            painter.drawRect(QRectF(m, m, width_px - 2 * m, height_px - 2 * m))
        refs_drawn = 0
        if args.get("include_references"):
            self._paint_references(painter, page, scale)
            refs_drawn = sum(1 for r in self._doc.references
                             if r.visible and r.path)
        painter.setPen(QPen(QColor("#111111"), 0.35 * scale))
        painter.setBrush(Qt.NoBrush)
        path = QPainterPath()
        for o in self._doc.objects:
            if not o.visible:
                continue
            for s in o.world_strokes():
                pts = s.points
                if not pts:
                    continue
                path.moveTo(pts[0][0] * scale,
                            (page.height - pts[0][1]) * scale)
                for x, y in pts[1:]:
                    path.lineTo(x * scale, (page.height - y) * scale)
                if s.closed:
                    path.closeSubpath()
        painter.drawPath(path)
        painter.end()
        png = _qimage_to_png(img)
        return {
            "ok": True,
            "format": "png",
            "width_px": width_px, "height_px": height_px,
            "png_base64": base64.b64encode(png).decode("ascii"),
            "page": {"width_mm": page.width, "height_mm": page.height},
            "references_drawn": refs_drawn,
        }

    def _paint_references(self, painter, page, scale: float) -> None:
        """把可见参考图按各自透明度画到预览图上（变换与画布一致）。"""
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import (
            QImage,
            QImageReader,
            QPainter,
            QTransform,
        )

        _MAX_REF_PIXELS = 16_000_000

        def _cap_size(w: int, h: int) -> tuple[int, int]:
            w = max(1, int(w))
            h = max(1, int(h))
            if w * h > _MAX_REF_PIXELS:
                ratio = (_MAX_REF_PIXELS / float(w * h)) ** 0.5
                w = max(1, int(w * ratio))
                h = max(1, int(h * ratio))
            return w, h

        for ref in self._doc.references:
            if not ref.visible or not ref.path:
                continue
            img = None
            try:
                if ref.kind == "svg":
                    from PySide6.QtSvg import QSvgRenderer
                    r = QSvgRenderer(ref.path)
                    if r.isValid():
                        w, h = _cap_size(ref.width_mm * scale, ref.height_mm * scale)
                        img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
                        img.fill(0)
                        p = QPainter(img)
                        r.render(p)
                        p.end()
                elif ref.kind == "pdf":
                    from PySide6.QtCore import QSize
                    from PySide6.QtPdf import QPdfDocument
                    pdoc = QPdfDocument()
                    try:
                        if pdoc.load(ref.path) == QPdfDocument.Error.None_:
                            pidx = max(0, int(getattr(ref, "page_index", 0) or 0))
                            if pidx < pdoc.pageCount():
                                w, h = _cap_size(ref.width_mm * scale, ref.height_mm * scale)
                                img = pdoc.render(pidx, QSize(w, h))
                    finally:
                        try:
                            pdoc.close()
                        except Exception:
                            pass
                else:
                    from PySide6.QtCore import QSize
                    reader = QImageReader(ref.path)
                    reader.setAutoTransform(True)
                    sz = reader.size()
                    if sz.isValid() and sz.width() * sz.height() > _MAX_REF_PIXELS:
                        w, h = _cap_size(sz.width(), sz.height())
                        reader.setScaledSize(QSize(w, h))
                    img = reader.read()
            except Exception:
                img = None
            if img is None or img.isNull():
                continue
            t = ref.transform
            # 本地(mm, y 向上) → 页面(mm) → 图像像素(y 向下)，两步合成
            tr = QTransform(scale * t.a, -scale * t.b,
                            scale * t.c, -scale * t.d,
                            scale * t.e,
                            scale * (page.height - t.f))
            painter.save()
            painter.setOpacity(max(0.0, min(1.0, float(ref.opacity))))
            painter.setTransform(tr)
            # item 本地坐标为 Y 向上，而 QImage 为 Y 向下；与主画布
            # ReferenceGraphicsItem._paint_pix_direct 保持同一翻转，
            # 使图像顶部落在本地 y=height_mm（页面视觉上方）。
            painter.translate(0.0, ref.height_mm)
            painter.scale(1.0, -1.0)
            painter.drawImage(QRectF(0.0, 0.0, ref.width_mm, ref.height_mm), img)
            painter.restore()

    def tool_check_tex(self, args: dict) -> dict:
        """TeX/TikZ 环境自检：引擎、转换器、宏包与 texmf 路径。

        add_tikz 报错时先跑这个——它会指出到底是没装、还是隔离 HOME
        导致个人 texmf 树 / xelatex 格式文件找不到。
        """
        from ..content.tikz import tikz_report
        rep = tikz_report()
        out = {"ok": rep["ok"], "engine": rep["engine"],
               "converter": rep["converter"], "notes": rep["notes"],
               "texmf": rep["texmf"],
               "hint": "ok=true 时 add_tikz 可用；notes 里逐条给出缺什么/该设哪个变量"}
        return out

    # ============================================================ 解析
    def _parse_align(self, v) -> str:
        if v is None:
            return ALIGN_LEFT
        if v in (ALIGN_LEFT, ALIGN_CENTER, ALIGN_RIGHT):
            return v
        raise ToolError(f"align 只能是 left/center/right，收到：{v!r}")

    def _parse_direction(self, v) -> str:
        if v is None:
            from ..fonts.layout import DIR_H
            return DIR_H
        if v in ("h", "v-rl", "v-lr"):
            return v
        raise ToolError("direction 只能是 h（横排）/ v-rl（竖排右→左）/ "
                        "v-lr（竖排左→右），收到：" + repr(v))

    def _parse_perturb(self, raw, seed) -> PerturbParams:
        if raw is None:
            p = PerturbParams()
            if seed is not None:
                try:
                    p.seed = int(seed)
                except (TypeError, ValueError):
                    raise ToolError("seed 必须是整数")
            return p
        if not isinstance(raw, dict):
            raise ToolError("perturb 必须是参数字典，如 "
                            '{"enabled": true, "size_sigma": 0.03, '
                            '"baseline_amplitude": 0.4}')
        p = PerturbParams.from_data(raw)
        if seed is not None:
            try:
                p.seed = int(seed)
            except (TypeError, ValueError):
                raise ToolError("seed 必须是整数")
        return p

    def _added_result(self, obj, *, missing: Optional[list[str]] = None) -> dict:
        page = self._page
        box = self._world_bbox(obj)
        out = {
            "ok": True, "id": obj.id, "name": obj.name,
            "kind": obj.source.kind,
            "bbox": _bbox_to_ai(page, box),
            **self._fits_note(box),
        }
        if missing:
            out["missing"] = missing
            out["warning"] = (
                f"以下字符当前字体链无法绘制，已留空：{''.join(missing)}。"
                "请换用包含这些字符的字体（见 list_fonts）")
        return out


def _qimage_to_png(img) -> bytes:
    """QImage → PNG 字节流（QBuffer 写入）。"""
    from PySide6.QtCore import QBuffer, QIODevice
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())
