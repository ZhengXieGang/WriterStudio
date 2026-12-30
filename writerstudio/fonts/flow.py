"""多文本框串联接力排版与长文自动分页引擎。

支持：
* ``collect_flow_chain``：跨单页或多页收集同一 ``flow_id`` 的文本框并按 ``flow_index`` 排序；
* ``reflow_flow_chain``：从链首主文本出发依次向后续接力框切割并重渲染，不丢字不重复；
* ``apply_flow_text_edit``：编辑串联链中任一节点内容后反向同步至主全文并重流；
* ``paginate_notebook_text``：按笔记本可用宽高与固定行距模拟全篇分页，供向导一键生成多页。
"""

from __future__ import annotations

import copy
from typing import Any, Iterable, Optional

from .builder import (
    CUSTOM_NAME_KEY,
    SOURCE_KIND_TEXT,
    TextSpec,
    _apply_render,
    _default_name,
    resolve_fonts,
    sanitize_display_name,
)
from .layout import TextLayout, layout_text
from .manager import FontManager
from ..core.document import DocumentObject


def _iter_indexed_objects(doc_or_objects: Any) -> Iterable[tuple[int, int, DocumentObject]]:
    pages = getattr(doc_or_objects, "pages", None)
    if pages is not None:
        for p_idx, page in enumerate(pages):
            for o_idx, obj in enumerate(getattr(page, "objects", ())):
                yield p_idx, o_idx, obj
        return
    objs = getattr(doc_or_objects, "objects", None)
    if objs is None:
        objs = doc_or_objects
    for o_idx, obj in enumerate(objs or ()):
        yield 0, o_idx, obj


def collect_flow_chain(doc_or_objects: Any, flow_id: str) -> list[DocumentObject]:
    """收集并排序同 ``flow_id`` 的串联文本对象列表。"""
    fid = str(flow_id or "").strip()
    if not fid:
        return []
    found: list[tuple[int, int, int, DocumentObject]] = []
    for p_idx, o_idx, obj in _iter_indexed_objects(doc_or_objects):
        if obj.source.kind != SOURCE_KIND_TEXT:
            continue
        data = obj.source.data
        if str(data.get("flow_id", "") or "").strip() != fid:
            continue
        try:
            fidx = int(data.get("flow_index", 0) or 0)
        except (TypeError, ValueError):
            fidx = 0
        found.append((fidx, p_idx, o_idx, obj))
    found.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in found]


def collect_all_flow_ids(doc_or_objects: Any) -> list[str]:
    """按出现顺序返回文档中出现过的全部非空 ``flow_id``。"""
    seen: set[str] = set()
    ids: list[str] = []
    for _, _, obj in _iter_indexed_objects(doc_or_objects):
        if obj.source.kind != SOURCE_KIND_TEXT:
            continue
        fid = str(obj.source.data.get("flow_id", "") or "").strip()
        if fid and fid not in seen:
            seen.add(fid)
            ids.append(fid)
    return ids


def reflow_flow_chain(doc_or_objects: Any, flow_id: str,
                      manager: FontManager, *,
                      master_text: Optional[str] = None) -> list[DocumentObject]:
    """从链首整篇源文出发沿整条串联链重排，返回受影响的对象列表。

    规则：
    * 链首 ``chain[0].source.data["text"]`` 始终完整保留整篇源文本；
    * 后续接力框 ``source.data["text"]`` 保存当前分配到的文本切片；
    * 若前面某框发生溢出且后方仍有接力框，前框 ``meta["has_overflow"] = False``，
      仅在整链最后一个框仍有未消耗溢出文本时保留 ``has_overflow = True``。
    """
    chain = collect_flow_chain(doc_or_objects, flow_id)
    if not chain:
        return []

    head = chain[0]
    if master_text is not None:
        head.source.data["text"] = master_text
    full_raw = str(head.source.data.get("text", "") or "")
    norm_full = full_raw.replace("\r\n", "\n").replace("\r", "\n")

    n = len(chain)
    offset = 0
    rem = norm_full

    for i, obj in enumerate(chain):
        spec = TextSpec.from_data(obj.source.data)
        if i == 0:
            spec.text = full_raw
            if not sanitize_display_name(str(obj.source.data.get(CUSTOM_NAME_KEY, "") or "")):
                obj.name = _default_name(spec)
        else:
            spec.text = rem

        fonts = resolve_fonts(spec, manager)
        if not fonts:
            obj.local_strokes = []
            obj.meta["layout"] = TextLayout()
            obj.meta["perturb"] = None
            obj.meta["overflow_index"] = None
            obj.meta["overflow_text"] = ""
            obj.meta["has_overflow"] = False
            if i > 0:
                obj.source.data["text"] = rem
                if not sanitize_display_name(str(obj.source.data.get(CUSTOM_NAME_KEY, "") or "")):
                    obj.name = _default_name(spec)
            obj.meta["flow_slice"] = (offset, offset + len(rem))
            obj.meta["flow_role"] = "head" if i == 0 else "tail"
            offset += len(rem)
            rem = ""
            continue

        lay = _apply_render(obj, spec, fonts, text_override=rem)
        consumed = lay.overflow_index if lay.overflow_index is not None else len(rem)
        assigned_slice = rem[:consumed]
        next_rem = lay.overflow_text if lay.overflow_index is not None else ""

        if i > 0:
            obj.source.data["text"] = assigned_slice
            spec.text = assigned_slice
            if not sanitize_display_name(str(obj.source.data.get(CUSTOM_NAME_KEY, "") or "")):
                obj.name = _default_name(spec)

        obj.meta["flow_slice"] = (offset, offset + consumed)
        obj.meta["flow_role"] = "head" if i == 0 else "tail"
        if i < n - 1:
            obj.meta["has_overflow"] = False
        else:
            obj.meta["has_overflow"] = bool(next_rem)

        offset += consumed
        rem = next_rem

    return chain


_STYLE_SYNC_FIELDS: tuple[str, ...] = (
    "font_names",
    "size",
    "char_spacing",
    "line_spacing",
    "fixed_line_height",
    "word_space",
    "word_space_random",
    "align",
    "direction",
    "random_fonts",
    "font_weights",
    "fallback_font",
    "font_seed",
    "char_overrides",
)


def detach_flow_clone(
    obj: DocumentObject,
    *,
    source_obj: Optional[DocumentObject] = None,
) -> None:
    """剥离克隆文本对象的串联归属；若是首框副本则截取自身实际显示的文本切片。"""
    if obj.source.kind != SOURCE_KIND_TEXT:
        return
    data = obj.source.data
    fid = str(data.get("flow_id", "") or "").strip()
    if not fid:
        return
    try:
        fidx = int(data.get("flow_index", 0) or 0)
    except (TypeError, ValueError):
        fidx = 0
    ref_meta = source_obj.meta if source_obj is not None else obj.meta
    sl = ref_meta.get("flow_slice")
    if fidx == 0 and isinstance(sl, (tuple, list)) and len(sl) == 2:
        raw = str(data.get("text", "") or "").replace("\r\n", "\n").replace("\r", "\n")
        start = max(0, min(int(sl[0]), len(raw)))
        end = max(start, min(int(sl[1]), len(raw)))
        data["text"] = raw[start:end]
    data["flow_id"] = ""
    data["flow_index"] = 0
    obj.meta.pop("flow_slice", None)
    obj.meta.pop("flow_role", None)
    obj.meta["has_overflow"] = False


def sync_flow_style(
    doc_or_objects: Any,
    flow_id: str,
    src_spec: TextSpec,
    *,
    fields: Optional[Iterable[str]] = None,
) -> list[DocumentObject]:
    """把基准样式同步写入同 ``flow_id`` 串联链的全部文本框，保留各框自身切片和尺寸。"""
    chain = collect_flow_chain(doc_or_objects, flow_id)
    if not chain:
        return []
    src_data = src_spec.to_data()
    keys = tuple(fields) if fields is not None else _STYLE_SYNC_FIELDS
    for obj in chain:
        data = obj.source.data
        for key in keys:
            if key in src_data:
                data[key] = copy.deepcopy(src_data[key])
    return chain


def prepare_flow_head_removal(
    doc_or_objects: Any,
    removed_objs: Any,
) -> list[DocumentObject]:
    """在删除串联链对象前，若原链首将被删除则把剩余全文过继给新链首并归一化索引。

    返回所有受影响且仍然存活的串联对象列表（供调用方在撤销宏内记录状态快照并随后重流）。
    """
    if isinstance(removed_objs, DocumentObject):
        removed_list = [removed_objs]
    else:
        removed_list = list(removed_objs or ())
    if not removed_list:
        return []
    removed_ids = {id(o) for o in removed_list}
    flow_ids: list[str] = []
    for o in removed_list:
        if o.source.kind != SOURCE_KIND_TEXT:
            continue
        fid = str(o.source.data.get("flow_id", "") or "").strip()
        if fid and fid not in flow_ids:
            flow_ids.append(fid)
    if not flow_ids:
        return []

    affected_surviving: list[DocumentObject] = []
    for fid in flow_ids:
        chain = collect_flow_chain(doc_or_objects, fid)
        surviving = [o for o in chain if id(o) not in removed_ids]
        if not surviving:
            continue
        head = chain[0]
        if id(head) in removed_ids:
            full_norm = str(head.source.data.get("text", "") or "").replace("\r\n", "\n").replace("\r", "\n")
            new_head = surviving[0]
            sl = new_head.meta.get("flow_slice")
            if isinstance(sl, (tuple, list)) and len(sl) == 2:
                start = max(0, min(int(sl[0]), len(full_norm)))
            else:
                # 兜底：若新链首缺失 flow_slice，尝试用其已有切片在全文中定位或按前面被删节点估算
                start = 0
                cur_slice_text = str(new_head.source.data.get("text", "") or "").replace("\r\n", "\n").replace("\r", "\n")
                if cur_slice_text:
                    pos = full_norm.find(cur_slice_text)
                    if pos >= 0:
                        start = pos
                if start == 0:
                    acc = 0
                    for prev in chain:
                        if prev is new_head:
                            break
                        psl = prev.meta.get("flow_slice")
                        if isinstance(psl, (tuple, list)) and len(psl) == 2:
                            acc = max(acc, int(psl[1]))
                    start = max(0, min(acc, len(full_norm)))
            new_head.source.data["text"] = full_norm[start:]
            new_head.meta["flow_role"] = "head"
        for idx, o in enumerate(surviving):
            o.source.data["flow_index"] = idx
            affected_surviving.append(o)
    return affected_surviving


def sync_flow_metadata(doc_or_objects: Any, flow_id: str, manager: FontManager) -> bool:
    """仅推算并恢复串联链节点的 ``flow_slice`` / ``flow_role`` / ``has_overflow``（不改动已有笔画）。"""
    chain = collect_flow_chain(doc_or_objects, flow_id)
    if not chain:
        return False
    head = chain[0]
    norm_full = str(head.source.data.get("text", "") or "").replace("\r\n", "\n").replace("\r", "\n")
    rem = norm_full
    offset = 0
    n = len(chain)
    for i, obj in enumerate(chain):
        spec = TextSpec.from_data(obj.source.data)
        fonts = resolve_fonts(spec, manager)
        if not fonts:
            obj.meta["flow_slice"] = (offset, offset + len(rem))
            obj.meta["flow_role"] = "head" if i == 0 else "tail"
            obj.meta["has_overflow"] = False
            offset += len(rem)
            rem = ""
            continue
        style = spec.to_style()
        lay = layout_text(rem, fonts, style, origin=(0.0, 0.0),
                          seed=spec.font_seed, with_strokes=False)
        consumed = lay.overflow_index if lay.overflow_index is not None else len(rem)
        next_rem = lay.overflow_text if lay.overflow_index is not None else ""
        obj.meta["flow_slice"] = (offset, offset + consumed)
        obj.meta["flow_role"] = "head" if i == 0 else "tail"
        obj.meta["has_overflow"] = bool(next_rem) if i == n - 1 else False
        offset += consumed
        rem = next_rem
    return True


def find_empty_tail_flow_pages(doc: Any, flow_id: str) -> list[int]:
    """检测可安全清理的串联链尾部空白页下标（按从尾到前降序返回，绝不删首框与非空页）。"""
    pages = getattr(doc, "pages", None)
    if not pages or len(pages) <= 1:
        return []
    chain = collect_flow_chain(doc, flow_id)
    if len(chain) <= 1:
        return []

    obj_page: dict[int, int] = {}
    for p_idx, pg in enumerate(pages):
        for o in getattr(pg, "objects", ()):
            obj_page[id(o)] = p_idx

    to_remove: list[int] = []
    cur_last = len(pages) - 1
    for i in range(len(chain) - 1, 0, -1):
        obj = chain[i]
        p_idx = obj_page.get(id(obj), -1)
        if p_idx <= 0 or p_idx != cur_last:
            break
        pg = pages[p_idx]
        text_val = str(obj.source.data.get("text", "") or "")
        if text_val or obj.local_strokes:
            break
        if len(getattr(pg, "objects", ())) != 1 or len(getattr(pg, "references", ())) != 0:
            break
        to_remove.append(p_idx)
        cur_last -= 1
    return to_remove


def apply_flow_text_edit(doc_or_objects: Any, edited_obj: DocumentObject,
                         new_text: str, manager: FontManager) -> list[DocumentObject]:
    """当用户修改串联链中任一框的文本时，按切片区间合并回主全文并重流。"""
    fid = str(edited_obj.source.data.get("flow_id", "") or "").strip()
    if not fid:
        return []
    chain = collect_flow_chain(doc_or_objects, fid)
    if not chain:
        return []
    if edited_obj is chain[0]:
        return reflow_flow_chain(doc_or_objects, fid, manager, master_text=new_text)

    head = chain[0]
    full_norm = str(head.source.data.get("text", "") or "").replace("\r\n", "\n").replace("\r", "\n")
    sl = edited_obj.meta.get("flow_slice")
    if not (isinstance(sl, (tuple, list)) and len(sl) == 2):
        # 缺失 flow_slice 时先重建整链偏移，严禁把新文本盲目拼到文末造成内容翻倍
        reflow_flow_chain(doc_or_objects, fid, manager)
        full_norm = str(head.source.data.get("text", "") or "").replace("\r\n", "\n").replace("\r", "\n")
        sl = edited_obj.meta.get("flow_slice")
    if isinstance(sl, (tuple, list)) and len(sl) == 2:
        start, end = int(sl[0]), int(sl[1])
        start = max(0, min(start, len(full_norm)))
        end = max(start, min(end, len(full_norm)))
        merged = full_norm[:start] + new_text + full_norm[end:]
    else:
        cur_slice = str(edited_obj.source.data.get("text", "") or "").replace("\r\n", "\n").replace("\r", "\n")
        pos = full_norm.find(cur_slice) if cur_slice else -1
        if pos >= 0:
            merged = full_norm[:pos] + new_text + full_norm[pos + len(cur_slice):]
        else:
            merged = new_text
    return reflow_flow_chain(doc_or_objects, fid, manager, master_text=merged)


def paginate_notebook_text(text: str, base_spec: TextSpec,
                           manager: FontManager,
                           frame_width: float,
                           frame_height: float, *,
                           max_pages: int = 200) -> list[tuple[str, TextLayout]]:
    """按指定框宽与框高模拟长文自动分页，返回 ``[(每页文本切片, TextLayout), ...]``。

    除最后一页外，每一页都会尽量写满可容纳行数；绝不丢字、不重复字。
    """
    norm = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    spec = base_spec.clone()
    spec.frame_width = max(1.0, float(frame_width))
    spec.frame_height = max(1.0, float(frame_height))
    fonts = resolve_fonts(spec, manager)
    if not fonts:
        return [(norm, TextLayout())]
    style = spec.to_style()

    pages: list[tuple[str, TextLayout]] = []
    rem = norm
    for _ in range(max(1, int(max_pages))):
        lay = layout_text(rem, fonts, style, origin=(0.0, 0.0),
                          seed=spec.font_seed, with_strokes=False)
        if lay.overflow_index is None:
            pages.append((rem, lay))
            break
        ov = int(lay.overflow_index)
        if ov <= 0:
            # 极端保底防死循环：至少消耗首字符
            pages.append((rem[:1], lay))
            rem = rem[1:]
        else:
            pages.append((rem[:ov], lay))
            rem = lay.overflow_text
        if not rem:
            break
    else:
        if rem:
            pages.append((rem, layout_text(rem, fonts, style, origin=(0.0, 0.0),
                                           seed=spec.font_seed, with_strokes=False)))
    return pages or [("", TextLayout())]
