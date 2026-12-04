#!/usr/bin/env python
"""AI 排版端到端演示与主图生成脚本（OTL 分立功率放大器实验脱敏版）。

用法：
    1. 连接运行中的 WriterStudio（默认 127.0.0.1:8765）：
       python scripts/ai_layout_demo.py [--save out.wsproj]
    2. 离屏启动软件并抓取高清界面截图（用于 README 演示图）：
       QT_QPA_PLATFORM=offscreen QT_SCALE_FACTOR=2 \\
         python scripts/ai_layout_demo.py --capture resources/preview.png

脚本采用纯白纸面（无参考层底图）与多款公共手写单线字体混排，开启完整
三级手写随机扰动，依次生成脱敏后的《实验五：OTL 分立功率放大器实验》
双栏排版：左侧为 TikZ 手绘完整 OTL 电路原理图与核心性能指标单线公式，
右侧为精简原理要点、静态调试指标合并表与实验步骤，底部附 AI 自动排版
来源说明。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

ROOT = Path(__file__).resolve().parents[1]

# 严格排除用户个人专属字迹，改用公共行楷与手写单线体混排
_EXCLUDED_FONT_KEYWORDS = ("手写真迹", "手写符号")

# 文字三级手写扰动（对齐真人执笔自然呼吸感）
TEXT_PERTURB: dict[str, Any] = {
    "enabled": True,
    "size_sigma": 0.038,
    "char_x_sigma": 0.25,
    "char_y_sigma": 0.21,
    "char_rot_sigma": 1.2,
    "char_shear_sigma": 2.2,
    "line_y_sigma": 0.60,
    "line_start_sigma": 0.75,
    "line_tilt_sigma": 0.90,
    "char_spacing_sigma": 0.13,
    "word_gap_em": 0.10,
    "sine_amplitude": 0.42,
    "sine_wavelength": 42.0,
    "stroke_x_sigma": 0.032,
    "stroke_y_sigma": 0.032,
    "stroke_theta_sigma": 4.0,
    "stroke_stretch_sigma": 0.05,
    "stroke_trim_mm": 0.15,
    "line_wobble": 0.35,
    "line_wobble_wavelength": 13.0,
    "line_tremor": 0.035,
    "smoothing": 0.15,
}

# 标题、表格与页脚扰动：保留字符与手绘线抖动，收敛行首偏移保证对齐整洁
TABLE_PERTURB: dict[str, Any] = {
    **TEXT_PERTURB,
    "char_x_sigma": 0.16,
    "char_y_sigma": 0.15,
    "line_y_sigma": 0.28,
    "line_start_sigma": 0.0,
    "line_tilt_sigma": 0.20,
    "sine_amplitude": 0.22,
    "line_wobble": 0.35,
}

# OTL 电路图手绘扰动（清晰标注 + 生动纸笔手绘微扰，字号与小标签不漂移撞线）
CIRCUIT_PERTURB: dict[str, Any] = {
    "enabled": True,
    "stroke_x_sigma": 0.04,
    "stroke_y_sigma": 0.04,
    "stroke_theta_sigma": 0.8,
    "line_wobble": 0.42,
    "line_wobble_wavelength": 15.0,
    "line_tremor": 0.035,
    "smoothing": 0.12,
}

# 单线 LaTeX 公式微扰
EQUATION_PERTURB: dict[str, Any] = {
    "enabled": True,
    "size_sigma": 0.03,
    "char_x_sigma": 0.16,
    "char_y_sigma": 0.14,
    "char_rot_sigma": 0.8,
    "char_shear_sigma": 1.8,
    "stroke_theta_sigma": 2.5,
    "line_wobble": 0.25,
    "line_wobble_wavelength": 14.0,
    "line_tremor": 0.025,
    "smoothing": 0.12,
}

# 页眉双线装饰（带手绘微抖动）
_TIKZ_HEADER_RULE = r"""
\draw[thick] (0, 0.08) -- (26.7, 0.08);
\draw[dashed] (0, 0.0) -- (26.7, 0.0);
"""

# 页脚细手绘分隔线
_TIKZ_FOOTER_RULE = r"""
\draw (0, 0.0) -- (26.7, 0.0);
"""

# OTL 分立互补推挽功率放大器完整电路原理图
_TIKZ_OTL_CIRCUIT = r"""
  % --- 电源轨：节点T、R(510)、mA表、+5V ---
  \draw (3.5,9.35) -- (6.0,9.35);
  \draw (6.00,9.50) rectangle (6.75,9.20);
  \node[above,inner sep=1.5pt] at (6.38,9.80) {R};
  \node[below,inner sep=1.5pt] at (6.38,8.70) {510};
  \draw (6.75,9.35) -- (10.25,9.35);
  \fill (8.95,9.35) circle (0.16);
  \node[above,inner sep=2pt] at (8.95,9.85) {mA};
  \node[right,inner sep=2pt] at (10.30,9.35) {+5V};
  % --- 自举电容 C2：节点T 到 A ---
  \draw (3.5,9.35) -- (3.5,7.05);
  \draw (3.30,7.05) -- (3.70,7.05);
  \draw (3.30,6.82) -- (3.70,6.82);
  \node[left,inner sep=2pt] at (2.62,7.10) {C2};
  \node[left,inner sep=2pt] at (2.62,6.58) {100μF};
  \node[right,inner sep=1pt] at (3.78,7.20) {+};
  \draw (3.5,6.82) -- (3.5,6.05);
  % --- RC1 ---
  \fill (4.8,9.35) circle (0.075);
  \draw (4.8,9.35) -- (4.8,8.85);
  \draw (4.60,8.85) rectangle (5.00,8.00);
  \node[left,inner sep=2.5pt] at (4.52,8.60) {$R_{C1}$};
  \node[right,inner sep=2.5pt] at (5.08,8.20) {680};
  \draw (4.8,8.00) -- (4.8,7.45);
  % --- N2 到 VT2 基极 ---
  \fill (4.8,7.45) circle (0.075);
  \draw (4.8,7.45) -- (7.5,7.45);
  % --- RP2 ---
  \draw (4.8,7.45) -- (4.8,7.00);
  \draw (4.60,7.00) rectangle (5.00,6.30);
  \node[right,inner sep=2pt] at (5.50,6.92) {$R_{P2}$};
  \node[right,inner sep=2pt] at (5.50,6.40) {1K};
  \draw[->] (5.30,6.65) -- (5.02,6.65);
  \draw (5.30,6.65) -- (5.30,7.45);
  \fill (5.30,7.45) circle (0.075);
  \draw (4.8,6.30) -- (4.8,6.05);
  % --- A 电平线 ---
  \draw (3.5,6.05) -- (8.95,6.05);
  \fill (3.5,6.05) circle (0.075);
  \fill (4.8,6.05) circle (0.075);
  \fill (8.3,6.05) circle (0.075);
  \node[above left,inner sep=2.5pt] at (8.24,6.28) {A};
  % --- VD ---
  \draw (4.8,6.05) -- (4.8,5.30);
  \draw[fill=black] (4.56,5.30) -- (5.04,5.30) -- (4.8,4.82) -- cycle;
  \draw (4.56,4.70) -- (5.04,4.70);
  \node[right,inner sep=2.5pt] at (5.16,5.26) {VD};
  \node[right,inner sep=2.5pt] at (5.16,4.74) {1N4007};
  \draw (4.8,4.70) -- (4.8,4.25);
  \fill (4.8,4.25) circle (0.075);
  \draw (4.8,4.25) -- (7.5,4.25);
  \draw (4.8,4.25) -- (4.8,3.35);
  % --- VT2（NPN 8050） ---
  \draw (7.5,7.10) -- (7.5,7.80);
  \draw (7.5,7.62) -- (8.3,7.85) -- (8.3,9.35);
  \fill (8.3,9.35) circle (0.075);
  \draw[->] (7.5,7.28) -- (8.3,7.05);
  \draw (8.3,7.05) -- (8.3,6.05);
  \node[right,inner sep=2.5pt] at (8.38,8.35) {VT2};
  \node[right,inner sep=2.5pt] at (8.38,7.80) {8050};
  % --- VT3（PNP 8550） ---
  \draw (7.5,4.00) -- (7.5,4.50);
  \draw[->] (8.3,4.66) -- (7.51,4.44);
  \draw (8.3,4.66) -- (8.3,6.05);
  \draw (7.5,4.06) -- (8.3,3.85) -- (8.3,0);
  \node[right,inner sep=2.5pt] at (8.38,4.45) {VT3};
  \node[right,inner sep=2.5pt] at (8.38,3.90) {8550};
  % --- C3、负载 RL ---
  \draw (8.95,5.83) -- (8.95,6.27);
  \draw (9.12,5.83) -- (9.12,6.27);
  \node[above,inner sep=1.5pt] at (8.62,6.65) {C3};
  \node[below,inner sep=1.5pt] at (9.03,5.05) {100μF};
  \node[above,inner sep=1pt] at (9.20,6.55) {+};
  \draw (9.12,6.05) -- (11.15,6.05);
  \draw (11.15,6.05) -- (11.15,1.30) -- (11.60,1.30);
  \draw (11.60,0.30) -- (11.15,0.30) -- (11.15,0);
  \draw (11.60,0.30) rectangle (11.85,1.30);
  \draw (11.85,0.30) -- (12.30,-0.15) -- (12.30,1.75) -- (11.85,1.30);
  \node[above,inner sep=2pt] at (12.10,2.05) {8Ω $R_L$};
  % --- 左列：RP1、RB2、RB1 ---
  \draw (3.5,6.05) -- (3.5,5.40);
  \draw (3.30,5.40) rectangle (3.70,4.60);
  \node[left,inner sep=2.5pt] at (3.02,4.98) {$R_{P1}$};
  \node[left,inner sep=2.5pt] at (3.02,5.95) {W21};
  \node[left,inner sep=2.5pt] at (3.02,5.45) {10K};
  \draw[->] (3.98,4.95) -- (3.72,4.95);
  \draw (3.98,4.95) -- (3.98,4.20) -- (3.5,4.20);
  \fill (3.5,4.20) circle (0.075);
  \draw (3.5,4.20) -- (3.5,3.70);
  \draw (3.30,3.70) rectangle (3.70,2.90);
  \node[right,inner sep=2.5pt] at (3.80,3.56) {2.4K};
  \draw (3.5,2.90) -- (3.5,1.30);
  \fill (3.5,2.22) circle (0.075);
  \draw (3.30,1.30) rectangle (3.70,0.50);
  \node[right,inner sep=2.5pt] at (3.80,0.94) {3.3K};
  \draw (3.5,0.50) -- (3.5,0);
  % --- VT1（8050）推动级、RE1、CE1 ---
  \draw (4.6,2.70) -- (4.6,3.15);
  \draw (4.6,2.92) -- (4.10,2.92);
  \draw (4.10,2.92) -- (4.10,2.22) -- (3.5,2.22);
  \draw (4.6,3.05) -- (4.8,3.35);
  \draw[->] (4.6,2.80) -- (4.8,2.50);
  \node[right,inner sep=2.5pt] at (4.85,3.20) {VT1};
  \node[right,inner sep=2.5pt] at (4.85,2.60) {8050};
  \draw (4.8,2.50) -- (4.8,2.10);
  \draw (4.60,2.10) rectangle (5.00,1.50);
  \node[left,inner sep=2.5pt] at (4.52,1.80) {$R_{E1}$};
  \node[right,inner sep=2.5pt] at (5.08,1.80) {100};
  \draw (4.8,2.30) -- (6.00,2.30);
  \draw (6.00,2.08) -- (6.00,2.52);
  \draw (6.20,2.08) -- (6.20,2.52);
  \draw (6.20,2.30) -- (6.40,2.30) -- (6.40,0);
  \node[right,inner sep=2pt] at (6.72,2.92) {$C_{E1}$};
  \node[right,inner sep=2pt] at (6.72,2.24) {100μF};
  \draw (4.8,1.50) -- (4.8,0);
  % --- 输入：Ui、C1 ---
  \draw (0.35,2.22) -- (1.65,2.22);
  \draw (1.65,2.00) -- (1.65,2.44);
  \draw (1.85,2.00) -- (1.85,2.44);
  \node[above,inner sep=1.5pt] at (1.75,2.55) {C1};
  \node[below,inner sep=1.5pt] at (1.75,1.92) {10μF};
  \node[above right,inner sep=1pt] at (1.97,2.42) {+};
  \draw (1.85,2.22) -- (3.5,2.22);
  \draw (0.35,2.22) circle (0.09);
  \node[left,inner sep=2pt] at (0.22,2.22) {+};
  \node[left,inner sep=2pt] at (0.22,1.30) {$U_i$};
  \draw (0.35,0) circle (0.09);
  \draw (0.10,0.03) -- (0.28,0.03);
  % --- 地 ---
  \draw (0.35,0) -- (11.15,0);
  \draw (3.5,0) -- (3.5,-0.15);
  \draw (3.18,-0.15) -- (3.82,-0.15);
  \draw (3.30,-0.30) -- (3.70,-0.30);
  \draw (3.40,-0.45) -- (3.60,-0.45);
"""


def _is_excluded(name: str) -> bool:
    return any(kw in name for kw in _EXCLUDED_FONT_KEYWORDS)


def select_demo_font_chain(available_fonts: list[dict[str, Any]]) -> list[str]:
    """挑选正文与电路图使用的公共手写字体回退链（严格避开个人字迹）。"""
    usable = [f for f in available_fonts if not _is_excluded(f["name"])]
    by_name = {f["name"]: f for f in usable}

    for primary in ("如果梦万国库_kvenjoy_如果梦", "第467号字体", "第307号字体"):
        if primary in by_name:
            chain = [primary]
            for fb in ("STRK-Kaiti", "futural"):
                if fb in by_name and fb not in chain:
                    chain.append(fb)
            return chain

    zh = [f["name"] for f in usable if f.get("kind") in ("gfont", "stroke-json")][:1]
    chain = list(zh)
    if "futural" in by_name and "futural" not in chain:
        chain.append("futural")
    return chain or ([usable[0]["name"]] if usable else [])


def select_accent_font_chain(available_fonts: list[dict[str, Any]]) -> list[str]:
    """挑选标题与图题混排用的公共手写行楷字体链。"""
    usable = [f for f in available_fonts if not _is_excluded(f["name"])]
    by_name = {f["name"]: f for f in usable}

    for primary in ("陈继世6_kvenjoy_1", "如果梦万国库_kvenjoy_如果梦", "第306号字体"):
        if primary in by_name:
            chain = [primary]
            for fb in ("如果梦万国库_kvenjoy_如果梦", "STRK-Kaiti", "futural"):
                if fb in by_name and fb not in chain:
                    chain.append(fb)
            return chain
    return select_demo_font_chain(available_fonts)


async def build_demo_page(
    call: Callable[..., Awaitable[dict[str, Any]]],
    body_fonts: list[str],
    accent_fonts: list[str],
) -> dict[str, Any]:
    """生成纯白纸面的脱敏 OTL 分立功率放大器双栏手写实验笔记。"""
    await call("clear_page")
    await call("set_page", width=297.0, height=210.0, margin=12.0)

    created: list[dict[str, Any]] = []
    missing_report: list[tuple[str, list[str]]] = []

    async def add(label: str, tool_name: str, **kwargs: Any) -> dict[str, Any]:
        res = await call(tool_name, **kwargs)
        created.append({"label": label, "result": res})
        missing = res.get("missing_chars") or []
        if missing:
            missing_report.append((label, missing))
        return res

    # ---- 页眉区 --------------------------------------------------------
    await add(
        "页眉主标题",
        "add_text",
        text="实验五：OTL 分立功率放大器实验",
        x=15.0,
        y=12.5,
        size=8.6,
        font_names=accent_fonts,
        perturb=TABLE_PERTURB,
        seed=701,
    )
    await add(
        "页眉AI标识",
        "add_text",
        text="电子技术基础  |  AI (MCP) 自动排版演示",
        x=282.0,
        y=15.5,
        size=4.0,
        align="right",
        anchor="top-right",
        font_names=body_fonts,
        perturb=TABLE_PERTURB,
        seed=702,
    )
    rule_hdr = await add(
        "页眉双线",
        "add_tikz",
        code=_TIKZ_HEADER_RULE,
        x=15.0,
        y=23.5,
        width_mm=267.0,
        font_names=body_fonts,
        name="页眉分隔线",
        perturb=EQUATION_PERTURB,
        seed=703,
    )

    top_y = rule_hdr["bbox"]["y"] + rule_hdr["bbox"]["h"] + 4.8

    # ---- 左栏：手绘 OTL 完整原理图 + 性能指标公式 ----------------------
    circuit = await add(
        "OTL实验电路图",
        "add_tikz",
        code=_TIKZ_OTL_CIRCUIT,
        x=15.0,
        y=top_y,
        width_mm=130.0,
        text_scale=0.92,
        font_names=body_fonts,
        name="TikZ: OTL 功率放大器电路",
        perturb=CIRCUIT_PERTURB,
        seed=704,
    )

    cap = await add(
        "电路图题",
        "add_text",
        text="图 1  OTL 分立互补推挽功率放大器实验电路",
        x=80.0,
        y=circuit["bbox"]["y"] + circuit["bbox"]["h"] + 3.0,
        size=4.4,
        anchor="top-center",
        font_names=accent_fonts,
        perturb=TABLE_PERTURB,
        seed=705,
    )

    eq_lbl = await add(
        "公式标题",
        "add_text",
        text="主要性能指标计算式：",
        x=16.0,
        y=cap["bbox"]["y"] + cap["bbox"]["h"] + 7.5,
        size=4.7,
        font_names=body_fonts,
        perturb=TABLE_PERTURB,
        seed=706,
    )

    eq_box = await add(
        "性能指标计算式",
        "add_equation",
        latex=r"$P_{om}=\frac{U_o^2}{R_L}\Rightarrow P_{om,\max}=\frac{V_{CC}^2}{8R_L},\quad \eta=\frac{P_{om}}{P_{av}}\times 100\%$",
        x=18.0,
        y=eq_lbl["bbox"]["y"] + eq_lbl["bbox"]["h"] + 3.5,
        size_mm=6.2,
        font_names=body_fonts,
        perturb=EQUATION_PERTURB,
        seed=707,
    )

    # ---- 右栏：精简原理 + 调试指标表 + 实验步骤要点 --------------------
    sec1 = await add(
        "实验原理精要",
        "add_markdown",
        markdown=(
            "## 一、实验原理精要\n\n"
            "**1. 电路结构：** VT1(8050) 为甲类推动级，VT2/VT3(8050/8550) 构成互补推挽 OTL 功放，"
            "RP2 与二极管 VD 提供偏压以消除交越失真。\n\n"
            "**2. 静态与自举：** 调 RP1 使中点电位 UA ≈ VCC/2 并引入负反馈稳定工作点；"
            "负半周 VT3 向 C3 充电，正半周由 C3 经 RL 放电，C2 与 R 构成自举电路拓宽动态范围。"
        ),
        x=154.0,
        y=top_y,
        size=4.2,
        wrap_width=127.0,
        font_names=body_fonts,
        perturb=TABLE_PERTURB,
        seed=708,
    )

    sec2 = await add(
        "静态调试与指标表",
        "add_markdown",
        markdown=(
            "## 二、静态调试与测试指标\n"
            "| 测试项目 | 调节或测试条件 | 目标参考值 |\n"
            "|---|---|---|\n"
            "| 中点电位 UA | 调节电位器 RP1 | 约 2.5 V (VCC/2) |\n"
            "| 静态电流 IC | 调节电位器 RP2 | 约 6.5 mA |\n"
            "| 输出噪声 UN | 输入端对地短路 | < 15 mV |\n"
            "| 功率与频响 | 1 kHz 测 Pom 与效率，50 Hz~100 kHz 扫频 | << |"
        ),
        x=154.0,
        y=sec1["bbox"]["y"] + sec1["bbox"]["h"] + 6.5,
        size=4.15,
        wrap_width=128.0,
        table_width=127.0,
        font_names=body_fonts,
        perturb=TABLE_PERTURB,
        seed=709,
    )

    sec3 = await add(
        "实验步骤要点",
        "add_markdown",
        markdown=(
            "## 三、实验步骤要点\n\n"
            "1. **静态调试：** 调 RP1、RP2 达标后实测三极管各极静态电压。\n"
            "2. **功率效率：** 加 1 kHz 信号至最大不失真输出，算 Pom 与效率。\n"
            "3. **灵敏度频响：** 测满功率输入 Ui，保持 20 mV 扫频求 fL 与 fH。"
        ),
        x=154.0,
        y=sec2["bbox"]["y"] + sec2["bbox"]["h"] + 6.5,
        size=4.2,
        wrap_width=127.0,
        font_names=body_fonts,
        perturb=TABLE_PERTURB,
        seed=710,
    )

    # ---- 底部页脚（明确呈现 AI 自动排版演示属性） ----------------------
    footer_y = max(
        eq_box["bbox"]["y"] + eq_box["bbox"]["h"],
        sec3["bbox"]["y"] + sec3["bbox"]["h"],
    ) + 6.5
    rule_ftr = await add(
        "页脚分隔线",
        "add_tikz",
        code=_TIKZ_FOOTER_RULE,
        x=15.0,
        y=footer_y,
        width_mm=267.0,
        font_names=body_fonts,
        name="页脚分隔线",
        perturb=EQUATION_PERTURB,
        seed=711,
    )

    await add(
        "AI生成演示说明",
        "add_text",
        text="说明：本页文字、LaTeX 公式、调试指标表与手绘 OTL 电路图由 AI 经 WriterStudio MCP 自动排版生成，已启用三级手写扰动。",
        x=15.0,
        y=rule_ftr["bbox"]["y"] + rule_ftr["bbox"]["h"] + 2.2,
        size=3.65,
        font_names=body_fonts,
        perturb=TABLE_PERTURB,
        seed=712,
    )

    check = await call("check_layout")
    return {
        "blocks": len(created),
        "missing": missing_report,
        "check": check,
    }


async def agent_flow(port: int, out_path: str | None) -> None:
    """通过 MCP stdio 桥连接运行中的 WriterStudio 生成演示页面。"""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "writerstudio.ai.bridge", "--port", str(port)],
        cwd=str(ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()
            tools = {t.name for t in (await s.list_tools()).tools}
            print(f"[agent] 连接成功，{len(tools)} 个工具可用")

            async def call(tool_name: str, **args: Any) -> dict[str, Any]:
                r = await s.call_tool(tool_name, args)
                if r.isError:
                    raise RuntimeError(r.content[0].text)
                return json.loads(r.content[0].text)

            fonts = (await call("list_fonts"))["fonts"]
            body_chain = select_demo_font_chain(fonts)
            accent_chain = select_accent_font_chain(fonts)
            print(f"[agent] {len(fonts)} 款字体，正文={body_chain}，标题={accent_chain}")

            summary = await build_demo_page(call, body_chain, accent_chain)
            issues = summary["check"].get("issues", [])
            errors = [i for i in issues if i.get("severity") == "error"]
            print(f"[agent] 已生成 {summary['blocks']} 块内容，布局检查: "
                  f"{'通过' if not errors else errors}")
            if summary["missing"]:
                print(f"[agent] 缺字提醒: {summary['missing']}")

            r = await s.call_tool("render_preview", {"width_px": 1200})
            png = next(c for c in r.content if c.type == "image")
            out = Path(tempfile.gettempdir()) / "writerstudio_ai_preview.png"
            import base64
            out.write_bytes(base64.b64decode(png.data))
            print(f"[agent] 预览图已存 {out}")

            if out_path:
                await call("save_project", path=out_path)
                print(f"[agent] 项目已存 {out_path}")


def capture_ui_preview(
    output_path: Path | None,
    width: int = 1400,
    height: int = 860,
    save_path: Path | None = None,
    from_project: Path | None = None,
) -> None:
    """离屏启动 WriterStudio 完整界面，生成演示页并抓取高清窗口截图或导出项目。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("QT_SCALE_FACTOR", "2")

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from writerstudio.ai.tools import AiTools
    from writerstudio.perturb.params import PerturbParams
    from writerstudio.settings import Settings, _MemoryBackend
    from writerstudio.ui.main_window import MainWindow
    from writerstudio.ui.theme import apply_theme

    # 继承本机字体目录但不覆盖用户的窗口/配置状态
    real_settings = Settings()
    iso_settings = Settings(_MemoryBackend())
    iso_settings.set_font_search_dirs(real_settings.font_search_dirs())
    iso_settings.set_ui_theme("dark")
    iso_settings.set_ui_language("zh")

    app = QApplication(sys.argv[:1])
    app.setApplicationName("WriterStudio")
    apply_theme(app, "dark")

    win = MainWindow(settings=iso_settings)
    win.resize(width, height)

    # 左侧展示「手写扰动」面板，右侧上方保留「历史」、下方展示「对象」列表
    win.perturb_dock.raise_()
    win.dock.raise_()
    win.resizeDocks([win.font_panel, win.perturb_dock, win.reference_dock],
                    [250, 250, 250], Qt.Horizontal)
    win.resizeDocks([win.undo_panel, win.dock, win.machine_dock],
                    [270, 270, 270], Qt.Horizontal)

    tools = AiTools(win)
    if from_project is not None:
        tools.call("open_project", {"path": str(from_project.resolve())})
        # 从项目对象中同步首个已启用的手写扰动参数，若无则回退预设
        panel_perturb = None
        for obj in win.controller.doc.objects:
            p = getattr(obj.source, "perturb", None)
            if p is not None and getattr(p, "enabled", False):
                panel_perturb = p
                break
        win.global_perturb.set_params(
            panel_perturb if panel_perturb is not None else PerturbParams(**TEXT_PERTURB)
        )
        print(f"[capture] 已载入项目 {from_project} (对象数={len(win.controller.doc.objects)})")
    else:
        win.global_perturb.set_params(PerturbParams(**TEXT_PERTURB))
        fonts = tools.tool_list_fonts({})["fonts"]
        body_chain = select_demo_font_chain(fonts)
        accent_chain = select_accent_font_chain(fonts)
        print(f"[capture] 字体数量={len(fonts)}，正文={body_chain}，标题={accent_chain}")

        async def _call(tool_name: str, **args: Any) -> dict[str, Any]:
            return tools.call(tool_name, args)

        summary = asyncio.run(build_demo_page(_call, body_chain, accent_chain))
        issues = summary["check"].get("issues", [])
        errors = [i for i in issues if i.get("severity") == "error"]
        print(f"[capture] 生成对象={summary['blocks']}，缺字={summary['missing']}，"
              f"布局错误={errors}")
        if errors:
            raise RuntimeError(f"演示布局存在错误: {errors}")

    if save_path is not None:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        tools.call("save_project", {"path": str(save_path)})
        print(f"[capture] 已导出项目文件 {save_path} ({save_path.stat().st_size} bytes)")

    if output_path is not None:
        # 清除选中框，恢复完整页面缩放并标明 AI 自动排版生成来源
        win.canvas.clear_selection()
        win.setWindowTitle("实验五-OTL分立功率放大器-AI自动排版演示.wsproj — WriterStudio")
        win.show()
        for _ in range(5):
            app.processEvents()
        win.canvas.fit_page()
        win.statusBar().showMessage(
            "AI 排版服务已启动: 127.0.0.1:8765 · 本页由 MCP 自动排版生成（已启用三级手写扰动）",
            0,
        )
        for _ in range(5):
            app.processEvents()

        output_path.parent.mkdir(parents=True, exist_ok=True)
        pixmap = win.grab()
        if pixmap.isNull():
            raise RuntimeError("窗口截图失败：返回空 QPixmap")
        if not pixmap.save(str(output_path), "PNG"):
            raise RuntimeError(f"保存截图失败: {output_path}")

        # 优化 PNG 体积（无损重压，保持 Retina 清晰度）
        try:
            from PIL import Image
            with Image.open(output_path) as im:
                im.save(output_path, format="PNG", optimize=True)
                print(f"[capture] 已保存高清截图 {output_path} "
                      f"({im.size[0]}x{im.size[1]}, {output_path.stat().st_size} bytes)")
        except Exception:
            print(f"[capture] 已保存高清截图 {output_path}")

    # 离屏导出/抓图完成后立即退出进程，避免 AiTcpServer 随事件循环驻留等待
    os._exit(0)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("WRITERSTUDIO_MCP_PORT", 8765)))
    ap.add_argument("--save", help="排版结果另存为 .wsproj 的路径（可选）")
    ap.add_argument("--capture", help="离屏启动界面并保存高清预览图路径")
    ap.add_argument("--export", help="离屏直接导出 .wsproj 项目文件路径")
    ap.add_argument("--from-project", help="从已有 .wsproj 项目打开并抓取预览图")
    ap.add_argument("--width", type=int, default=1400, help="截图窗口逻辑宽度")
    ap.add_argument("--height", type=int, default=860, help="截图窗口逻辑高度")
    args = ap.parse_args()

    if args.capture or args.export:
        capture_ui_preview(
            Path(args.capture) if args.capture else None,
            width=args.width,
            height=args.height,
            save_path=Path(args.export or args.save) if (args.export or args.save) else None,
            from_project=Path(args.from_project) if args.from_project else None,
        )
        return 0

    asyncio.run(asyncio.wait_for(agent_flow(args.port, args.save), 300))
    return 0


if __name__ == "__main__":
    sys.exit(main())
