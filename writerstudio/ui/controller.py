"""文档控制器：持有文档 + 撤销栈，统一发出变更通知。

所有会改变文档的操作都通过这里的方法进行，内部包装成 ``QUndoCommand``，
保证「撤销/重做」与「界面刷新」不会遗漏。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QUndoCommand, QUndoStack

from ..i18n import tr, trf
from ..core.document import (
    DUPLEX_NONE,
    Document,
    DocumentObject,
    PageData,
    PageSpec,
    VALID_DUPLEX_MODES,
)
from ..core.geometry import AffineTransform
from ..core.reference import ReferenceItem
from ..project import (
    SnapshotPool,
    apply_document_data,
    history_entry_doc,
    snapshot_entry,
)

#: 撤销历史日志的最大条数（超出丢弃最旧的快照，控制项目文件体积）
JOURNAL_LIMIT = 60


# ---------------------------------------------------------------------------
# 对象状态快照（用于「内容/扰动编辑」的撤销）
# ---------------------------------------------------------------------------
@dataclass
class _ObjectState:
    source: Any
    strokes: list
    name: str
    meta: dict
    transform: Optional[AffineTransform] = None


def snapshot_object(obj: DocumentObject) -> _ObjectState:
    return _ObjectState(
        source=obj.source.clone(),
        strokes=[s.clone() for s in obj.local_strokes],
        name=obj.name,
        meta=copy.copy(obj.meta),
        transform=obj.transform,
    )


def restore_object(obj: DocumentObject, st: _ObjectState) -> None:
    obj.source = st.source.clone()
    obj.local_strokes = [s.clone() for s in st.strokes]
    obj.name = st.name
    obj.meta = dict(st.meta)
    if st.transform is not None:
        obj.transform = st.transform


class _DocCommand(QUndoCommand):
    """所有文档命令的基类，持有控制器与构造时页面引用，防止跨页撤销/重做错页。"""

    def __init__(self, controller: "DocumentController", text: str) -> None:
        super().__init__(text)
        self._ctrl = controller
        self._page_ref = controller.doc.active_page

    def _ensure_page(self) -> None:
        """若当前活跃页已切走而命令所属页仍在文档中，自动切回目标页。"""
        doc = self._ctrl.doc
        if doc.active_page is not self._page_ref and self._page_ref in doc.pages:
            idx = doc.pages.index(self._page_ref)
            doc.switch_page(idx)
            self._ctrl.pageChanged.emit(idx)

    def _notify(self) -> None:
        self._ctrl.notify()

    def can_merge_with(self, other: QUndoCommand) -> bool:
        """只读判断是否可与后续命令合并（供撤销日志预判与 ``mergeWith`` 复用）。"""
        return False


class TransformCommand(_DocCommand):
    """对象的变换（移动/缩放/旋转/组合）。

    适用于任何带有 ``transform`` 与 ``name`` 的模型（DocumentObject 或
    ReferenceItem），因此参考层也能复用同一套撤销机制。
    """

    _CMD_ID = 0x5753_0002

    def __init__(self, controller: "DocumentController", obj,
                 new_transform: AffineTransform, text: str = "变换对象",
                 merge_key: Optional[str] = None) -> None:
        super().__init__(controller, trf('{v0}：{v1}', v0=tr(text), v1=obj.name))
        self._obj = obj
        self._old = obj.transform
        self._new = new_transform
        self._merge_key = merge_key

    def id(self) -> int:
        return self._CMD_ID if self._merge_key else -1

    def can_merge_with(self, other: QUndoCommand) -> bool:
        if not isinstance(other, TransformCommand):
            return False
        if not self._merge_key or other._merge_key != self._merge_key:
            return False
        return other._obj is self._obj

    def mergeWith(self, other: QUndoCommand) -> bool:  # noqa: N802
        if not self.can_merge_with(other):
            return False
        # 保留最初的 _old，合并为最新的 _new
        self._new = other._new
        return True

    def redo(self) -> None:
        self._ensure_page()
        self._obj.transform = self._new
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        self._obj.transform = self._old
        self._notify()


class AddReferenceCommand(_DocCommand):
    def __init__(self, controller: "DocumentController", ref: ReferenceItem,
                 index: Optional[int] = None) -> None:
        super().__init__(controller, trf('添加参考图：{v0}', v0=ref.name))
        self._ref = ref
        self._index = index

    def redo(self) -> None:
        self._ensure_page()
        self._ctrl.doc.add_reference(self._ref, self._index)
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        self._index = self._ctrl.doc.remove_reference(self._ref)
        self._notify()


class RemoveReferenceCommand(_DocCommand):
    def __init__(self, controller: "DocumentController", ref: ReferenceItem) -> None:
        super().__init__(controller, trf('删除参考图：{v0}', v0=ref.name))
        self._ref = ref
        self._index = controller.doc.references.index(ref)

    def redo(self) -> None:
        self._ensure_page()
        self._index = self._ctrl.doc.remove_reference(self._ref)
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        self._ctrl.doc.add_reference(self._ref, self._index)
        self._notify()


class ReferenceEditCommand(_DocCommand):
    """参考图的属性/几何修改（可见性、锁定、透明度、尺寸/变换）。"""

    def __init__(self, controller: "DocumentController", ref: ReferenceItem,
                 text: str, changes: dict) -> None:
        super().__init__(controller, trf('{v0}：{v1}', v0=tr(text), v1=ref.name))
        self._ref = ref
        self._changes = dict(changes)
        self._old = {k: getattr(ref, k) for k in self._changes}

    def redo(self) -> None:
        self._ensure_page()
        for k, v in self._changes.items():
            setattr(self._ref, k, v)
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        for k, v in self._old.items():
            setattr(self._ref, k, v)
        self._notify()


class ObjectStateCommand(_DocCommand):
    """对象「源内容 + 笔画 + 名称」的整体替换（改文字/换字体/调扰动）。

    命令创建时对象**已经**是 ``new`` 状态，因此 :meth:`redo` 只是幂等地写回
    ``new``；撤销则恢复 ``old``。这样上层可以照常调用既有的重生成函数，
    再把前后快照交给控制器入栈。

    支持一次命令覆盖多个对象；``merge_key`` 非空时同键的连续命令会合并为
    一条（用于滑杆连续拖动，避免一步撤销只退一点点）。
    """

    _CMD_ID = 0x5753_0001

    def __init__(self, controller: "DocumentController",
                 entries: list[tuple[DocumentObject, _ObjectState, _ObjectState]],
                 text: str, merge_key: Optional[str] = None) -> None:
        super().__init__(controller, tr(text))
        self._entries = list(entries)
        self._merge_key = merge_key

    def id(self) -> int:
        return self._CMD_ID if self._merge_key else -1

    def can_merge_with(self, other: QUndoCommand) -> bool:
        if not isinstance(other, ObjectStateCommand):
            return False
        if self._merge_key is None or other._merge_key != self._merge_key:
            return False
        return ([id(o) for o, _, _ in self._entries]
                == [id(o) for o, _, _ in other._entries])

    def mergeWith(self, other: QUndoCommand) -> bool:  # noqa: N802
        if not self.can_merge_with(other):
            return False
        # 保留最初的 old，采用最新的 new
        self._entries = [(o, old, new2) for (o, old, _), (_, _, new2)
                         in zip(self._entries, other._entries)]
        return True

    def redo(self) -> None:
        self._ensure_page()
        for obj, _, new in self._entries:
            restore_object(obj, new)
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        for obj, old, _ in self._entries:
            restore_object(obj, old)
        self._notify()


class ObjectFlagCommand(_DocCommand):
    """对象的可见性/锁定等布尔属性（合并为一条命令可同时改多项）。"""

    def __init__(self, controller: "DocumentController", obj: DocumentObject,
                 text: str, changes: dict) -> None:
        super().__init__(controller, trf('{v0}：{v1}', v0=tr(text), v1=obj.name))
        self._obj = obj
        self._changes = dict(changes)
        self._old = {k: getattr(obj, k) for k in self._changes}

    def redo(self) -> None:
        self._ensure_page()
        for k, v in self._changes.items():
            setattr(self._obj, k, v)
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        for k, v in self._old.items():
            setattr(self._obj, k, v)
        self._notify()


class PageCommand(_DocCommand):
    """整页参数（尺寸/边距/预设名/笔记本横线）替换。"""

    def __init__(self, controller: "DocumentController",
                 old: PageSpec, new: PageSpec, text: str = "页面设置") -> None:
        super().__init__(controller, tr(text))
        self._old = old.clone()
        self._new = new.clone()

    def _apply(self, p: PageSpec) -> None:
        self._ensure_page()
        page = self._ctrl.doc.page
        page.width = p.width
        page.height = p.height
        page.margin = p.margin
        page.preset_name = p.preset_name
        page.guide = dict(p.guide) if isinstance(p.guide, dict) else None
        self._notify()

    def redo(self) -> None:
        self._apply(self._new)

    def undo(self) -> None:
        self._apply(self._old)


class AddPageCommand(_DocCommand):
    """插入新页面（或复制页面）到文档。"""

    def __init__(self, controller: "DocumentController", page_data: PageData,
                 index: int, prev_index: int, text: str = "新建页面") -> None:
        super().__init__(controller, tr(text))
        self._pg = page_data
        self._index = index
        self._prev_index = prev_index

    def redo(self) -> None:
        doc = self._ctrl.doc
        pos = max(0, min(self._index, len(doc.pages)))
        doc.pages.insert(pos, self._pg)
        doc.switch_page(pos)
        self._ctrl.pageChanged.emit(doc.current_page_index)
        self._notify()

    def undo(self) -> None:
        doc = self._ctrl.doc
        if self._pg in doc.pages and len(doc.pages) > 1:
            doc.pages.remove(self._pg)
        doc.switch_page(self._prev_index)
        self._ctrl.pageChanged.emit(doc.current_page_index)
        self._notify()


class RemovePageCommand(_DocCommand):
    """删除文档中的一页。"""

    def __init__(self, controller: "DocumentController", index: int) -> None:
        doc = controller.doc
        label = doc.page_label(index)
        super().__init__(controller, trf('删除页面：{v0}', v0=label))
        self._index = int(index)
        self._pg = doc.pages[self._index]
        self._prev_active = doc.current_page_index

    def redo(self) -> None:
        doc = self._ctrl.doc
        if len(doc.pages) <= 1 or self._pg not in doc.pages:
            return
        idx = doc.pages.index(self._pg)
        doc.remove_page(idx)
        self._ctrl.pageChanged.emit(doc.current_page_index)
        self._notify()

    def undo(self) -> None:
        doc = self._ctrl.doc
        pos = max(0, min(self._index, len(doc.pages)))
        if self._pg not in doc.pages:
            doc.pages.insert(pos, self._pg)
        doc.switch_page(self._prev_active)
        self._ctrl.pageChanged.emit(doc.current_page_index)
        self._notify()


class RenamePageCommand(_DocCommand):
    """修改页面显示名称。"""

    def __init__(self, controller: "DocumentController", index: int, new_name: str) -> None:
        super().__init__(controller, tr("重命名页面"))
        self._index = int(index)
        self._old_name = controller.doc.pages[self._index].name
        self._new_name = str(new_name or "")

    def redo(self) -> None:
        doc = self._ctrl.doc
        if 0 <= self._index < len(doc.pages):
            doc.pages[self._index].name = self._new_name
            self._ctrl.pageChanged.emit(doc.current_page_index)
            self._notify()

    def undo(self) -> None:
        doc = self._ctrl.doc
        if 0 <= self._index < len(doc.pages):
            doc.pages[self._index].name = self._old_name
            self._ctrl.pageChanged.emit(doc.current_page_index)
            self._notify()


class DuplexRotateCommand(_DocCommand):
    """设置多页双面奇偶自动旋转 180° 导出模式。"""

    def __init__(self, controller: "DocumentController", new_mode: str) -> None:
        super().__init__(controller, tr("双面 180° 导出模式"))
        self._old_mode = controller.doc.duplex_rotate_mode
        mode = str(new_mode or DUPLEX_NONE)
        self._new_mode = mode if mode in VALID_DUPLEX_MODES else DUPLEX_NONE

    def redo(self) -> None:
        self._ctrl.doc.duplex_rotate_mode = self._new_mode
        self._ctrl.pageChanged.emit(self._ctrl.doc.current_page_index)
        self._notify()

    def undo(self) -> None:
        self._ctrl.doc.duplex_rotate_mode = self._old_mode
        self._ctrl.pageChanged.emit(self._ctrl.doc.current_page_index)
        self._notify()


class ReplacePagesCommand(_DocCommand):
    """整组替换或批量追加多页内容（供笔记本长文排版向导一步撤销）。"""

    def __init__(
        self,
        controller: "DocumentController",
        new_pages: list[PageData],
        new_index: int,
        new_duplex_mode: str,
        text: str = "笔记本长文排版",
    ) -> None:
        super().__init__(controller, tr(text))
        doc = controller.doc
        self._old_pages = list(doc.pages)
        self._old_index = doc.current_page_index
        self._old_duplex = doc.duplex_rotate_mode
        self._new_pages = list(new_pages)
        self._new_index = int(new_index)
        self._new_duplex = str(new_duplex_mode or DUPLEX_NONE)

    def redo(self) -> None:
        doc = self._ctrl.doc
        doc.pages = list(self._new_pages)
        doc.duplex_rotate_mode = self._new_duplex
        doc.switch_page(self._new_index)
        self._ctrl.pageChanged.emit(doc.current_page_index)
        self._notify()

    def undo(self) -> None:
        doc = self._ctrl.doc
        doc.pages = list(self._old_pages)
        doc.duplex_rotate_mode = self._old_duplex
        doc.switch_page(self._old_index)
        self._ctrl.pageChanged.emit(doc.current_page_index)
        self._notify()


class AddObjectCommand(_DocCommand):
    def __init__(self, controller: "DocumentController", obj: DocumentObject,
                 index: Optional[int] = None) -> None:
        super().__init__(controller, trf('添加对象：{v0}', v0=obj.name))
        self._obj = obj
        self._index = index

    def redo(self) -> None:
        self._ensure_page()
        self._ctrl.doc.add(self._obj, self._index)
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        self._index = self._ctrl.doc.remove(self._obj)
        self._notify()


class RemoveObjectCommand(_DocCommand):
    def __init__(self, controller: "DocumentController", obj: DocumentObject) -> None:
        super().__init__(controller, trf('删除对象：{v0}', v0=obj.name))
        self._obj = obj
        self._index = controller.doc.index_of(obj)

    def redo(self) -> None:
        self._ensure_page()
        self._index = self._ctrl.doc.remove(self._obj)
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        self._ctrl.doc.add(self._obj, self._index)
        self._notify()


class MoveZCommand(_DocCommand):
    """调整图层顺序。"""

    def __init__(self, controller: "DocumentController", obj: DocumentObject, delta: int) -> None:
        super().__init__(controller, trf('{v0}：{v1}', v0=tr('上移') if delta > 0 else tr('下移'), v1=obj.name))
        self._obj = obj
        self._delta = delta

    def redo(self) -> None:
        self._ensure_page()
        self._ctrl.doc.move_z(self._obj, self._delta)
        self._notify()

    def undo(self) -> None:
        self._ensure_page()
        self._ctrl.doc.move_z(self._obj, -self._delta)
        self._notify()


class RestoreSnapshotCommand(_DocCommand):
    """把整份文档恢复到快照（打开项目时重建撤销历史用）。

    ``before``/``after`` 是**历史条目**（池化下标或旧式全量快照），只在执行
    时才展开成完整文档数据——历史条目在内存里保持池化形态，不再各存一份
    整份文档（见 :class:`~writerstudio.project.SnapshotPool`）。
    """

    def __init__(self, controller: "DocumentController",
                 before: dict, after: Optional[dict], pool: SnapshotPool,
                 text: str, *, skip_first_redo: bool = False) -> None:
        super().__init__(controller, tr(text))
        self.before = before
        self.after = after
        self._pool = pool
        self._skip_first_redo = skip_first_redo

    def _apply(self, entry: dict) -> None:
        apply_document_data(self._ctrl.doc,
                            history_entry_doc(entry, self._pool.items))
        cb = getattr(self._ctrl, "on_snapshot_restored", None)
        if callable(cb):
            cb()
        self._ctrl.pageChanged.emit(self._ctrl.doc.current_page_index)
        self._notify()

    def redo(self) -> None:
        if self._skip_first_redo:
            self._skip_first_redo = False
            return
        if self.after is not None:
            self._apply(self.after)

    def undo(self) -> None:
        if self.after is None:
            self.after = snapshot_entry(self._ctrl.doc, self._pool)
        self._apply(self.before)


def _will_merge(top, cmd) -> bool:
    """预判 ``cmd`` 入栈时会不会与栈顶命令合并（QUndoStack 的合并规则）。

    Qt 只在 ``cmd.id() != -1 且与栈顶 id 相同 且 mergeWith 返回真`` 时合并；
    此处直接分派到命令类自身的只读协议 ``can_merge_with``，与 ``mergeWith``
    共享唯一真相源，避免新增可合并命令时日志预判与栈行为失步。
    """
    if top is None or cmd.id() == -1 or cmd.id() != top.id():
        return False
    can_merge = getattr(top, "can_merge_with", None)
    return bool(can_merge(cmd)) if callable(can_merge) else False


class JournalingUndoStack(QUndoStack):
    """带文档快照日志的撤销栈。

    每次 ``push`` 前记录执行前的文档快照（连同命令文字），供项目文件保存/
    恢复撤销历史——关闭程序再打开后仍能逐步回撤。日志与栈条目一一对应
    （合并命令在重建后会拆回多步，粒度略有差异，不影响正确性）。

    日志是**池化**的：条目只存对象池下标，池里每个对象内容一份（见
    :class:`~writerstudio.project.SnapshotPool`），因此内存占用取决于
    「改动过的对象版本数」而不是「编辑步数 × 文档大小」。
    """

    def __init__(self, snapshot_fn, parent=None) -> None:
        super().__init__(parent)
        # snapshot_fn(pool) -> 一条池化快照
        self._snapshot_fn = snapshot_fn
        self._pool = SnapshotPool()
        self._journal: list[dict] = []
        self._suspended = False      # 历史重建（重放）期间不再记日志
        self._dropped = 0            # 日志头部被裁掉的条数（对齐栈下标用）
        self._macro_depth = 0        # beginMacro/endMacro 嵌套深度
        self._macro_start_index = 0
        self._macro_recorded = False

    @property
    def pool(self) -> SnapshotPool:
        return self._pool

    def set_pool(self, pool: SnapshotPool) -> None:
        """接手一份已有对象池（打开项目后继续记日志用）。"""
        self._pool = pool

    def _record_snapshot(self, text: str) -> bool:
        if self._suspended or self._snapshot_fn is None:
            return False
        try:
            entry = self._snapshot_fn(self._pool)
            entry["text"] = text
            self._journal.append(entry)
        except Exception:
            return False              # 日志失败不影响正常撤销
        while len(self._journal) > JOURNAL_LIMIT:
            self._journal.pop(0)
            self._dropped += 1
        return True

    def _truncate_redo_journal(self) -> bool:
        keep = self.index() - self._dropped
        if 0 <= keep < len(self._journal):
            del self._journal[keep:]
            return True
        return False

    def beginMacro(self, text: str) -> None:  # noqa: N802
        if self._macro_depth == 0:
            self._truncate_redo_journal()
            self._macro_start_index = self.index()
            self._macro_recorded = self._record_snapshot(text)
        self._macro_depth += 1
        super().beginMacro(text)

    def endMacro(self) -> None:  # noqa: N802
        super().endMacro()
        if self._macro_depth > 0:
            self._macro_depth -= 1
        if self._macro_depth == 0:
            if self._macro_recorded and self.index() == self._macro_start_index:
                # 空宏未在栈中增加条目，回弹刚才预记的那条快照以保持 1:1 对齐
                if self._journal:
                    self._journal.pop()
            self._macro_recorded = False
            if not self._suspended:
                self.release_unused()

    def push(self, cmd) -> None:  # noqa: N802
        if self._macro_depth > 0:
            # 整个宏在栈里只算 1 条复合命令，宏内子 push 不再单独记日志
            super().push(cmd)
            return
        top = self.command(self.index() - 1) if self.index() > 0 else None
        if not self._suspended and not _will_merge(top, cmd):
            self._record_snapshot(cmd.text())
            self.release_unused()
        super().push(cmd)
        # 撤销后重新 push：栈会截掉 redo 分支，日志按对齐偏移同步截断
        if self._truncate_redo_journal():
            self.release_unused()

    def live_entries(self) -> list[dict]:
        """仍被引用的历史条目（日志 + 撤销栈里的重建命令）。

        重放出来的命令与日志共享同一批条目对象，这里只用来收集池下标，
        重复计入无妨。
        """
        out = list(self._journal)
        for i in range(self.count()):
            cmd = self.command(i)
            if isinstance(cmd, RestoreSnapshotCommand):
                out.append(cmd.before)
                if cmd.after is not None:
                    out.append(cmd.after)
        return out

    def release_unused(self) -> int:
        """释放不再被任何历史条目引用的池对象（见 ``SnapshotPool.release``）。"""
        return self._pool.release(self.live_entries())

    def clear(self) -> None:  # noqa: N802
        self._journal.clear()
        self._pool = SnapshotPool()
        self._dropped = 0
        self._macro_depth = 0
        self._macro_start_index = 0
        self._macro_recorded = False
        super().clear()

    def journal_upto(self, index: int) -> list[dict]:
        """栈中前 ``index`` 条命令对应的日志（不含已撤销的 redo 分支）。"""
        return list(self._journal[:max(0, index - self._dropped)])

    @property
    def journal(self) -> list[dict]:
        """当前日志（每项 = 一条命令执行前的文档快照 + 命令文字）。"""
        return list(self._journal)


class DocumentController(QObject):
    """文档 + 撤销栈 + 变更信号。"""

    documentChanged = Signal()   # 文档内容/几何发生变化，画布需重建
    documentReplaced = Signal()  # 整个文档被替换，需完全重建
    selectionChanged = Signal()
    pageChanged = Signal(int)    # 活跃页切换或页属性/列表变更

    def __init__(self, doc: Optional[Document] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._doc = doc if doc is not None else Document()
        self.undo_stack = JournalingUndoStack(self._snapshot_entry, self)
        self.undo_stack.setUndoLimit(200)
        # 双击对象时的回调（由主窗口设置）：on_object_activated(obj)
        self.on_object_activated = None
        # 双击参考图时的回调：on_reference_activated(ref)
        self.on_reference_activated = None
        # 快照历史恢复后的回调（重建串联缓存/定高溢出状态）
        self.on_snapshot_restored = None

    # -- 文档访问 -----------------------------------------------------------
    @property
    def doc(self) -> Document:
        return self._doc

    def set_document(self, doc: Document) -> None:
        self._doc = doc
        self.undo_stack.clear()
        self.documentReplaced.emit()

    def _snapshot_entry(self, pool: SnapshotPool) -> dict:
        """当前文档的一条池化快照（撤销历史日志用；不复制整份文档）。"""
        return snapshot_entry(self._doc, pool)

    def saved_history(self) -> list[dict]:
        """可保存的撤销历史日志（不含已撤销的 redo 分支）。"""
        return self.undo_stack.journal_upto(self.undo_stack.index())

    def saved_history_pool(self) -> list[str]:
        """日志配套的对象池（紧凑 JSON 文本，可能有已释放的空槽）。"""
        return list(self.undo_stack.pool.items)

    def rebuild_history(self, entries: list[dict],
                        pool: Optional[list[str]] = None,
                        *, emit_replaced: bool = True) -> None:
        """按保存的快照日志重建撤销历史（当前文档内容 = 最终状态）。

        日志第 k 项是第 k 条命令执行**前**的文档快照：直接推入带
        ``skip_first_redo=True`` 的快照恢复命令即可接入撤销栈，无需在打开时
        把整份文档重放数十遍；末条命令的 ``after`` 在首次撤销时按需惰性捕获。
        """
        entries = [e for e in (entries or [])
                   if isinstance(e, dict) and ("doc" in e or "objects" in e or "pages" in e)]
        stack = self.undo_stack
        stack.clear()
        stack.set_pool(SnapshotPool(pool or ()))
        if not entries:
            return
        stack._suspended = True
        self.blockSignals(True)
        stack.blockSignals(True)
        ok = True
        try:
            for i, e in enumerate(entries):
                after = entries[i + 1] if i + 1 < len(entries) else None
                stack.push(RestoreSnapshotCommand(
                    self, e, after, stack.pool,
                    str(e.get("text") or trf('步骤 {v0}', v0=i + 1)),
                    skip_first_redo=True))
        except Exception:
            ok = False
        finally:
            stack.blockSignals(False)
            self.blockSignals(False)
            stack._suspended = False
        if not ok:
            stack.clear()
        else:
            # 重建出来的这些命令与日志一一对应（日志[k] = 第 k 条命令之前的
            # 状态），把日志接上去，之后保存项目时历史原样写回，不会丢。
            stack._journal = list(entries)
            stack._dropped = 0
        if emit_replaced:
            self.documentReplaced.emit()
        stack.setClean()
        stack.indexChanged.emit(stack.index())

    def notify(self) -> None:
        self.documentChanged.emit()

    def notify_selection(self) -> None:
        self.selectionChanged.emit()

    # -- 高层操作（带撤销） -------------------------------------------------
    def add_object(self, obj: DocumentObject, index: Optional[int] = None) -> None:
        self.undo_stack.push(AddObjectCommand(self, obj, index))

    def remove_object(self, obj: DocumentObject) -> None:
        self.undo_stack.push(RemoveObjectCommand(self, obj))

    def remove_objects(self, objs: list[DocumentObject]) -> None:
        if not objs:
            return
        self.undo_stack.beginMacro(trf('删除 {v0} 个对象', v0=len(objs)))
        for o in objs:
            self.undo_stack.push(RemoveObjectCommand(self, o))
        self.undo_stack.endMacro()

    def set_transform(self, obj: DocumentObject, transform: AffineTransform,
                      text: str = "变换对象",
                      merge_key: Optional[str] = None) -> None:
        self.undo_stack.push(
            TransformCommand(self, obj, transform, text, merge_key=merge_key))

    def set_model_transform(self, model, transform: AffineTransform,
                            text: str = "变换对象") -> None:
        """对任意带 transform 的模型（对象或参考图）设置变换。"""
        self.undo_stack.push(TransformCommand(self, model, transform, text))

    def set_model_transforms(self,
                             entries: list[tuple[object, AffineTransform]],
                             text: str = "变换对象") -> None:
        """一次设置多个模型的变换（批量拖动/缩放）：整批只占一步撤销。

        单个模型直接走 :meth:`set_model_transform`；多个模型用撤销宏包住，
        撤销时整批一起退回，不会出现「拖动十个对象要按十次 Ctrl+Z」。
        """
        entries = [(m, t) for m, t in entries if t != m.transform]
        if not entries:
            return
        if len(entries) == 1:
            self.set_model_transform(entries[0][0], entries[0][1], text)
            return
        self.undo_stack.beginMacro(text)
        for model, transform in entries:
            self.set_model_transform(model, transform, text)
        self.undo_stack.endMacro()

    def move_z(self, obj: DocumentObject, delta: int) -> None:
        self.undo_stack.push(MoveZCommand(self, obj, delta))

    # -- 参考层（不参与书写） -----------------------------------------------
    def add_reference(self, ref: ReferenceItem,
                      index: Optional[int] = None) -> None:
        self.undo_stack.push(AddReferenceCommand(self, ref, index))

    def remove_reference(self, ref: ReferenceItem) -> None:
        self.undo_stack.push(RemoveReferenceCommand(self, ref))

    def remove_references(self, refs: list[ReferenceItem]) -> None:
        if not refs:
            return
        self.undo_stack.beginMacro(trf('删除 {v0} 个参考图', v0=len(refs)))
        for r in refs:
            self.undo_stack.push(RemoveReferenceCommand(self, r))
        self.undo_stack.endMacro()

    def edit_reference(self, ref: ReferenceItem, text: str,
                       changes: dict) -> None:
        self.undo_stack.push(ReferenceEditCommand(self, ref, text, changes))

    # -- 内容/扰动编辑（带撤销） --------------------------------------------
    def replace_object(self, obj: DocumentObject, old: _ObjectState,
                       new: _ObjectState, text: str) -> None:
        """把一次「内容重生成」纳入撤销栈（对象当前已处于 ``new`` 状态）。"""
        self.undo_stack.push(
            ObjectStateCommand(self, [(obj, old, new)], text))

    def replace_objects(self,
                        entries: list[tuple[DocumentObject, _ObjectState,
                                            _ObjectState]],
                        text: str, merge_key: Optional[str] = None) -> None:
        if not entries:
            return
        self.undo_stack.push(
            ObjectStateCommand(self, entries, text, merge_key))

    def set_object_flags(self, obj: DocumentObject, text: str,
                         changes: dict) -> None:
        self.undo_stack.push(ObjectFlagCommand(self, obj, text, changes))

    def set_page(self, old: PageSpec, new: PageSpec,
                 text: str = "页面设置") -> None:
        self.undo_stack.push(PageCommand(self, old, new, text))

    # -- 多页操作 -----------------------------------------------------------
    def switch_page(self, index: int) -> None:
        if 0 <= int(index) < self._doc.page_count and int(index) != self._doc.current_page_index:
            self._doc.switch_page(int(index))
            self.pageChanged.emit(self._doc.current_page_index)
            self.documentChanged.emit()

    def add_page(self, page_spec: Optional[PageSpec] = None, *,
                 name: str = "", index: Optional[int] = None,
                 text: str = "新建页面") -> PageData:
        spec = page_spec.clone() if page_spec is not None else self._doc.page.clone()
        pg = PageData(page=spec, name=str(name or ""))
        pos = (self._doc.current_page_index + 1) if index is None else int(index)
        self.undo_stack.push(AddPageCommand(self, pg, pos, self._doc.current_page_index, text))
        return pg

    def duplicate_page(self, index: Optional[int] = None) -> PageData:
        idx = self._doc.current_page_index if index is None else int(index)
        src = self._doc.pages[idx]
        objs = [o.clone(with_id=False) for o in src.objects]
        if objs:
            from ..fonts.flow import detach_flow_clone
            for orig_o, cloned_o in zip(src.objects, objs):
                detach_flow_clone(cloned_o, source_obj=orig_o)
        refs = [r.clone(with_id=False) for r in src.references]
        base = src.name.strip() or self._doc.page_label(idx)
        pg = PageData(
            page=src.page.clone(),
            objects=objs,
            references=refs,
            name=trf("{v0} 副本", v0=base),
        )
        self.undo_stack.push(AddPageCommand(self, pg, idx + 1, self._doc.current_page_index, "复制页面"))
        return pg

    def remove_page(self, index: Optional[int] = None) -> None:
        if self._doc.page_count <= 1:
            return
        idx = self._doc.current_page_index if index is None else int(index)
        self.undo_stack.push(RemovePageCommand(self, idx))

    def rename_page(self, index: int, name: str) -> None:
        if 0 <= int(index) < self._doc.page_count:
            if self._doc.pages[int(index)].name != name:
                self.undo_stack.push(RenamePageCommand(self, int(index), name))

    def set_duplex_rotate_mode(self, mode: str) -> None:
        if mode in VALID_DUPLEX_MODES and mode != self._doc.duplex_rotate_mode:
            self.undo_stack.push(DuplexRotateCommand(self, mode))

    def replace_pages(self, new_pages: list[PageData], *,
                      active_index: int = 0,
                      duplex_rotate_mode: Optional[str] = None,
                      text: str = "笔记本长文排版") -> None:
        if not new_pages:
            return
        mode = self._doc.duplex_rotate_mode if duplex_rotate_mode is None else duplex_rotate_mode
        self.undo_stack.push(
            ReplacePagesCommand(self, new_pages, active_index, mode, text)
        )

    # -- 撤销/重做 ----------------------------------------------------------
    def undo(self) -> None:
        self.undo_stack.undo()

    def redo(self) -> None:
        self.undo_stack.redo()

    @property
    def can_undo(self) -> bool:
        return self.undo_stack.canUndo()

    @property
    def can_redo(self) -> bool:
        return self.undo_stack.canRedo()
