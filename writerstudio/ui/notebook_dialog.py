"""笔记本长文自动分页与多页串联排版向导。

面向真实手抄作业（普通横线本、规培笔记、教案抄写、双面印刷本）：
用户输入/导入整段长文并设定纸张规格、横线间距、字号与扰动后，即时估算总页数并
一键生成全部页面与跨页串联文本框（每页自动对齐横线基线、除末页外每页尽量满行）。
"""

from __future__ import annotations

import uuid
from typing import Optional

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.document import (
    DUPLEX_EVEN,
    DUPLEX_NONE,
    DUPLEX_ODD,
    GUIDE_DOUBLE_LINES,
    GUIDE_LINES,
    PageData,
    PageSpec,
    normalized_guide,
)
from ..core.geometry import AffineTransform
from ..fonts.builder import DEFAULT_FONT_SEED, TextSpec, make_text_object
from ..fonts.flow import paginate_notebook_text, reflow_flow_chain
from ..fonts.manager import FontManager
from ..i18n import tr, trf
from ..perturb.params import PerturbParams
from .perturb_panel import PerturbPanel
from .style import fit_dialog_to_screen, localize_dialog_buttons, set_role, spin, unify_inputs

NOTEBOOK_PRESETS: tuple[dict, ...] = (
    {
        "key": "a5_ruled",
        "label": "A5 横线笔记本 (148×210 mm, 8 mm)",
        "width": 148.0,
        "height": 210.0,
        "margin": 12.0,
        "style": "ruled",
        "line_spacing": 8.0,
        "top_margin": 18.0,
        "bottom_margin": 14.0,
        "double_gap": 2.0,
        "font_size": 4.8,
    },
    {
        "key": "b5_double",
        "label": "B5 规培/笔记双横线 (176×250 mm, 8 mm)",
        "width": 176.0,
        "height": 250.0,
        "margin": 15.0,
        "style": "double",
        "line_spacing": 8.0,
        "top_margin": 20.0,
        "bottom_margin": 16.0,
        "double_gap": 2.2,
        "font_size": 5.0,
    },
    {
        "key": "a4_ruled",
        "label": "A4 纵版横线纸 (210×297 mm, 8 mm)",
        "width": 210.0,
        "height": 297.0,
        "margin": 16.0,
        "style": "ruled",
        "line_spacing": 8.0,
        "top_margin": 22.0,
        "bottom_margin": 18.0,
        "double_gap": 2.0,
        "font_size": 5.2,
    },
    {
        "key": "a4_lesson",
        "label": "A4 教案双横线 (210×297 mm, 9 mm)",
        "width": 210.0,
        "height": 297.0,
        "margin": 18.0,
        "style": "double",
        "line_spacing": 9.0,
        "top_margin": 24.0,
        "bottom_margin": 18.0,
        "double_gap": 2.5,
        "font_size": 5.5,
    },
)


def compute_notebook_frame(
    page_width: float,
    page_height: float,
    margin: float,
    line_spacing: float,
    top_margin: float,
    bottom_margin: float,
    baseline_offset: float = 0.0,
) -> tuple[float, float, float, float, int]:
    """计算笔记本正文区域的 ``(x_origin, y_baseline0, frame_width, frame_height, lines_per_page)``。"""
    w = max(20.0, float(page_width))
    h = max(20.0, float(page_height))
    m = max(0.0, min(float(margin), w / 2.0 - 2.0))
    ls = max(2.0, float(line_spacing))
    top_m = max(0.0, float(top_margin))
    bot_m = max(0.0, float(bottom_margin))
    frame_width = max(10.0, w - 2.0 * m)
    avail_h = max(ls, h - top_m - bot_m)
    lines_per_page = max(1, int((avail_h + 1e-6) // ls))
    frame_height = lines_per_page * ls
    # 第 1 行文字基线落在天头顶线下方第 1 条主横线（k=1）处
    y_baseline0 = h - top_m - ls + float(baseline_offset)
    return m, y_baseline0, frame_width, frame_height, lines_per_page


def build_notebook_pages(
    text: str,
    font_names: list[str],
    manager: FontManager,
    *,
    page_width: float = 148.0,
    page_height: float = 210.0,
    margin: float = 12.0,
    preset_name: str = "",
    nb_style: str = "ruled",
    nb_line_spacing: float = 8.0,
    top_margin: float = 18.0,
    bottom_margin: float = 14.0,
    double_gap: float = 2.0,
    baseline_offset: float = 0.0,
    font_size: float = 4.8,
    char_spacing: float = 0.0,
    random_fonts: bool = False,
    font_weights: Optional[dict[str, float]] = None,
    fallback_font: str = "",
    font_seed: int = DEFAULT_FONT_SEED,
    perturb: Optional[PerturbParams] = None,
    flow_id: Optional[str] = None,
    page_offset: int = 0,
) -> tuple[list[PageData], str]:
    """根据长文与笔记本版面参数生成多页 ``PageData`` 及统一串联 ``flow_id``。"""
    fid = (flow_id or "").strip() or f"nb_{uuid.uuid4().hex[:6]}"
    guide_style = GUIDE_DOUBLE_LINES if nb_style == "double" else GUIDE_LINES
    guide_cfg = normalized_guide({
        "style": guide_style,
        "line_spacing": nb_line_spacing,
        "top_margin": top_margin,
        "bottom_margin": bottom_margin,
        "left_margin": margin,
        "right_margin": margin,
        "double_gap": double_gap,
        "baseline_offset": baseline_offset,
    })
    x0, y0, fw, fh, _n_lines = compute_notebook_frame(
        page_width,
        page_height,
        margin,
        nb_line_spacing,
        top_margin,
        bottom_margin,
        baseline_offset,
    )
    base_perturb = perturb.clone() if perturb is not None else PerturbParams()
    base_spec = TextSpec(
        text=text or "",
        font_names=list(font_names),
        size=float(font_size),
        line_spacing=1.4,
        char_spacing=float(char_spacing),
        perturb=base_perturb,
        font_weights=dict(font_weights or {}),
        random_fonts=bool(random_fonts),
        fallback_font=str(fallback_font or ""),
        font_seed=int(font_seed),
        frame_width=fw,
        fixed_line_height=float(nb_line_spacing),
        frame_height=fh,
        flow_id=fid,
        flow_index=0,
    )
    chunks = paginate_notebook_text(text or "", base_spec, manager, fw, fh)
    pages: list[PageData] = []
    for i, (chunk_text, _lay) in enumerate(chunks):
        ps = PageSpec(
            width=float(page_width),
            height=float(page_height),
            margin=float(margin),
            preset_name=str(preset_name or ""),
            guide=dict(guide_cfg) if guide_cfg is not None else None,
        )
        pg_perturb = base_perturb.clone()
        if i > 0 and pg_perturb.enabled:
            pg_perturb.seed = (pg_perturb.seed + i * 9973) % (2 ** 31)
        spec_i = base_spec.clone()
        spec_i.text = (text or "") if i == 0 else chunk_text
        spec_i.flow_id = fid
        spec_i.flow_index = i
        spec_i.perturb = pg_perturb
        obj = make_text_object(spec_i, manager)
        obj.transform = AffineTransform.translate(x0, y0)
        pg = PageData(
            page=ps,
            objects=[obj],
            name=trf("第 {v0} 页", v0=page_offset + i + 1),
        )
        pages.append(pg)

    proxy = type("_NotebookPagesProxy", (), {"pages": pages})()
    reflow_flow_chain(proxy, fid, manager)
    return pages, fid


class NotebookLayoutDialog(QDialog):
    """笔记本长文自动分页排版向导对话框。"""

    def __init__(
        self,
        manager: FontManager,
        *,
        default_fonts: Optional[list[str]] = None,
        initial_text: str = "",
        current_duplex_mode: str = DUPLEX_NONE,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("笔记本长文排版向导"))
        self.manager = manager
        self._font_names = list(default_fonts or [])
        if not self._font_names:
            entries = self.manager.visible_entries()
            if entries:
                self._font_names = [entries[0].name]

        self._budget_timer = QTimer(self)
        self._budget_timer.setSingleShot(True)
        self._budget_timer.setInterval(120)
        self._budget_timer.timeout.connect(self._update_budget)

        root = QVBoxLayout(self)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # ---- 页签 1：内容 ----
        tab_content = QWidget()
        left = QVBoxLayout(tab_content)
        hdr_row = QHBoxLayout()
        hdr_row.addWidget(QLabel(tr("长文正文（将按可用行数自动分切至多页）：")))
        import_btn = QPushButton(tr("从文件导入…"))
        import_btn.clicked.connect(self._import_text_file)
        hdr_row.addStretch(1)
        hdr_row.addWidget(import_btn)
        left.addLayout(hdr_row)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlaceholderText(
            tr("在这里输入或粘贴整篇笔记本正文/规培笔记/教案内容…"))
        if initial_text:
            self.text_edit.setPlainText(initial_text)
        self.text_edit.textChanged.connect(self._schedule_budget)
        left.addWidget(self.text_edit, 1)
        self.tabs.addTab(tab_content, tr("内容"))

        # ---- 页签 2：字体 / 排版 ----
        tab_layout = QWidget()
        right = QHBoxLayout(tab_layout)
        right.setSpacing(12)
        # 纸张与横线
        box_page = QGroupBox(tr("笔记本纸张与横线"))
        form_p = QFormLayout(box_page)

        self.preset_combo = QComboBox()
        for pr in NOTEBOOK_PRESETS:
            self.preset_combo.addItem(tr(pr["label"]), pr["key"])
        self.preset_combo.currentIndexChanged.connect(self._apply_preset_idx)
        form_p.addRow(tr("常用规格"), self.preset_combo)

        wh_row = QHBoxLayout()
        self.width_spin = spin(30.0, 2000.0, 148.0, " mm", step=1.0)
        self.height_spin = spin(30.0, 2000.0, 210.0, " mm", step=1.0)
        wh_row.addWidget(QLabel(tr("宽")))
        wh_row.addWidget(self.width_spin, 1)
        wh_row.addWidget(QLabel(tr("高")))
        wh_row.addWidget(self.height_spin, 1)
        form_p.addRow(tr("页面尺寸"), wh_row)

        m_row = QHBoxLayout()
        self.margin_spin = spin(0.0, 100.0, 12.0, " mm", step=1.0)
        self.top_spin = spin(0.0, 150.0, 18.0, " mm", step=1.0)
        self.bot_spin = spin(0.0, 150.0, 14.0, " mm", step=1.0)
        m_row.addWidget(QLabel(tr("左右")))
        m_row.addWidget(self.margin_spin, 1)
        m_row.addWidget(QLabel(tr("顶")))
        m_row.addWidget(self.top_spin, 1)
        m_row.addWidget(QLabel(tr("底")))
        m_row.addWidget(self.bot_spin, 1)
        form_p.addRow(tr("页边距"), m_row)

        self.style_combo = QComboBox()
        self.style_combo.addItem(tr("单横线"), "ruled")
        self.style_combo.addItem(tr("双横线（练字/规培格）"), "double")
        form_p.addRow(tr("横线样式"), self.style_combo)

        lh_row = QHBoxLayout()
        self.line_spacing_spin = spin(3.0, 50.0, 8.0, " mm", step=0.5)
        self.double_gap_spin = spin(0.5, 15.0, 2.0, " mm", step=0.2)
        lh_row.addWidget(QLabel(tr("行距")))
        lh_row.addWidget(self.line_spacing_spin, 1)
        lh_row.addWidget(QLabel(tr("副线")))
        lh_row.addWidget(self.double_gap_spin, 1)
        form_p.addRow(tr("固定行距"), lh_row)

        self.baseline_off_spin = spin(-10.0, 10.0, 0.0, " mm", step=0.2)
        self.baseline_off_spin.setToolTip(
            tr("相对横线微调文字基线垂直偏移（正数向上抬，负数向下压）"))
        form_p.addRow(tr("基线微调"), self.baseline_off_spin)
        right.addWidget(box_page, 1)

        # 字体与导出策略
        box_text = QGroupBox(tr("文字与生成方式"))
        form_t = QFormLayout(box_text)

        self.font_combo = QComboBox()
        for e in self.manager.visible_entries():
            self.font_combo.addItem(f"{e.display_name} [{e.kind}]", e.name)
        if self._font_names:
            idx = self.font_combo.findData(self._font_names[0])
            if idx >= 0:
                self.font_combo.setCurrentIndex(idx)
        form_t.addRow(tr("主字体"), self.font_combo)

        sz_row = QHBoxLayout()
        self.size_spin = spin(1.0, 50.0, 4.8, " mm", step=0.2)
        self.cs_spin = spin(-10.0, 20.0, 0.0, " mm", step=0.1)
        sz_row.addWidget(QLabel(tr("字号")))
        sz_row.addWidget(self.size_spin, 1)
        sz_row.addWidget(QLabel(tr("字距")))
        sz_row.addWidget(self.cs_spin, 1)
        form_t.addRow(tr("字符规格"), sz_row)

        self.duplex_combo = QComboBox()
        self.duplex_combo.addItem(tr("不自动旋转（全正向导出）"), DUPLEX_NONE)
        self.duplex_combo.addItem(tr("偶数页 G-code 自动旋转 180°（反面）"), DUPLEX_EVEN)
        self.duplex_combo.addItem(tr("奇数页 G-code 自动旋转 180°（反面）"), DUPLEX_ODD)
        didx = self.duplex_combo.findData(current_duplex_mode)
        self.duplex_combo.setCurrentIndex(max(0, didx))
        form_t.addRow(tr("双面装订"), self.duplex_combo)

        self.target_mode_combo = QComboBox()
        self.target_mode_combo.addItem(tr("替换当前文档全部页面"), "replace")
        self.target_mode_combo.addItem(tr("追加到当前文档末尾"), "append")
        form_t.addRow(tr("生成目标"), self.target_mode_combo)
        right.addWidget(box_text, 1)

        self.tabs.addTab(tab_layout, tr("字体 / 排版"))

        # ---- 页签 3：手写扰动 ----
        self.perturb_panel = PerturbPanel(size_hint=4.8, columns=2, mode="text")
        self.tabs.addTab(self.perturb_panel, tr("手写扰动"))

        self.budget_label = QLabel("—")
        set_role(self.budget_label, "muted")
        self.budget_label.setWordWrap(True)
        root.addWidget(self.budget_label)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)
        localize_dialog_buttons(self)
        unify_inputs(self, button_height=30)
        fit_dialog_to_screen(self, 920, 720)

        for w in (
            self.width_spin,
            self.height_spin,
            self.margin_spin,
            self.top_spin,
            self.bot_spin,
            self.line_spacing_spin,
            self.size_spin,
            self.cs_spin,
        ):
            w.valueChanged.connect(self._schedule_budget)
        self.font_combo.currentIndexChanged.connect(lambda _i: self._schedule_budget())
        self.style_combo.currentIndexChanged.connect(lambda _i: self._sync_style_ui())

        self._apply_preset_idx(0)
        self._sync_style_ui()
        self._update_budget()

    def _sync_style_ui(self) -> None:
        self.double_gap_spin.setEnabled(self.style_combo.currentData() == "double")

    def _apply_preset_idx(self, index: int) -> None:
        if index < 0 or index >= len(NOTEBOOK_PRESETS):
            return
        pr = NOTEBOOK_PRESETS[index]
        for w in (
            self.width_spin,
            self.height_spin,
            self.margin_spin,
            self.top_spin,
            self.bot_spin,
            self.line_spacing_spin,
            self.double_gap_spin,
            self.size_spin,
        ):
            w.blockSignals(True)
        self.width_spin.setValue(pr["width"])
        self.height_spin.setValue(pr["height"])
        self.margin_spin.setValue(pr["margin"])
        self.top_spin.setValue(pr["top_margin"])
        self.bot_spin.setValue(pr["bottom_margin"])
        self.line_spacing_spin.setValue(pr["line_spacing"])
        self.double_gap_spin.setValue(pr["double_gap"])
        self.size_spin.setValue(pr["font_size"])
        sidx = self.style_combo.findData(pr["style"])
        if sidx >= 0:
            self.style_combo.setCurrentIndex(sidx)
        for w in (
            self.width_spin,
            self.height_spin,
            self.margin_spin,
            self.top_spin,
            self.bot_spin,
            self.line_spacing_spin,
            self.double_gap_spin,
            self.size_spin,
        ):
            w.blockSignals(False)
        self._sync_style_ui()
        self._update_budget()

    def _import_text_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("选择长文本文件"),
            "",
            tr("文本与 Markdown (*.txt *.md);;所有文件 (*)"),
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                self.text_edit.setPlainText(f.read())
        except OSError:
            return

    def _selected_font_chain(self) -> list[str]:
        primary = self.font_combo.currentData()
        chain = [primary] if primary else []
        for n in self._font_names:
            if n and n not in chain:
                chain.append(n)
        return chain

    def _schedule_budget(self) -> None:
        self.perturb_panel.set_size_hint(self.size_spin.value())
        self._budget_timer.start()

    def _update_budget(self) -> None:
        text = self.text_edit.toPlainText()
        _, _, fw, fh, lines_per_page = compute_notebook_frame(
            self.width_spin.value(),
            self.height_spin.value(),
            self.margin_spin.value(),
            self.line_spacing_spin.value(),
            self.top_spin.value(),
            self.bot_spin.value(),
            self.baseline_off_spin.value(),
        )
        chain = self._selected_font_chain()
        spec = TextSpec(
            text=text,
            font_names=chain,
            size=self.size_spin.value(),
            char_spacing=self.cs_spin.value(),
            frame_width=fw,
            fixed_line_height=self.line_spacing_spin.value(),
            frame_height=fh,
        )
        chunks = paginate_notebook_text(text, spec, self.manager, fw, fh)
        char_count = sum(1 for ch in text if not ch.isspace())
        self.budget_label.setText(
            trf(
                "可用区 {v0:.1f} × {v1:.1f} mm · 每页 {v2} 行 · 当前共 {v3} 有效字 · 预计生成 {v4} 页",
                v0=fw,
                v1=fh,
                v2=lines_per_page,
                v3=char_count,
                v4=len(chunks),
            )
        )

    def duplex_mode(self) -> str:
        return str(self.duplex_combo.currentData() or DUPLEX_NONE)

    def append_mode(self) -> bool:
        return self.target_mode_combo.currentData() == "append"

    def build_pages(self, *, page_offset: int = 0) -> tuple[list[PageData], str]:
        p_idx = self.preset_combo.currentIndex()
        preset_label = ""
        if 0 <= p_idx < len(NOTEBOOK_PRESETS):
            preset_label = tr(NOTEBOOK_PRESETS[p_idx]["label"])
        return build_notebook_pages(
            self.text_edit.toPlainText(),
            self._selected_font_chain(),
            self.manager,
            page_width=self.width_spin.value(),
            page_height=self.height_spin.value(),
            margin=self.margin_spin.value(),
            preset_name=preset_label,
            nb_style=str(self.style_combo.currentData() or "ruled"),
            nb_line_spacing=self.line_spacing_spin.value(),
            top_margin=self.top_spin.value(),
            bottom_margin=self.bot_spin.value(),
            double_gap=self.double_gap_spin.value(),
            baseline_offset=self.baseline_off_spin.value(),
            font_size=self.size_spin.value(),
            char_spacing=self.cs_spin.value(),
            perturb=self.perturb_panel.params(),
            page_offset=page_offset,
        )
