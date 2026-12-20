# WriterStudio

[简体中文](README.md) | **English**

[![Release](https://img.shields.io/github/v/release/ZhengXieGang/WriterStudio?style=flat-square&logo=github&label=Release)](https://github.com/ZhengXieGang/WriterStudio/releases)
[![License](https://img.shields.io/github/license/ZhengXieGang/WriterStudio?style=flat-square&color=blue&label=License)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Rust](https://img.shields.io/badge/Rust-Native%20Accel-DEA584?style=flat-square&logo=rust&logoColor=black)
![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-555555?style=flat-square)
![MCP](https://img.shields.io/badge/AI-MCP%20Ready-7C3AED?style=flat-square)

A GRBL pen plotter host application. Text, tables, LaTeX formulas, TikZ and SVG vector graphics, stroke editing and handwriting simulation in one tool: mix multiple fonts, tune random handwriting perturbation, and align work to paper with reference layers.

![WriterStudio UI: an AI (MCP) auto-layout demo of a sanitized OTL discrete power amplifier lab note on a clean white page, showcasing full handwriting perturbation, mixed single-stroke fonts, a TikZ hand-drawn OTL schematic, single-stroke equations, and a Markdown tuning table](resources/preview.png)

## Download

Get the file for your platform from [Releases](https://github.com/ZhengXieGang/WriterStudio/releases):

| Platform | File | Usage |
|----------|------|-------|
| Windows | `WriterStudio.exe` | Double-click to run; no installation |
| Windows | `WriterStudioMCP.exe` | MCP bridge for AI layout; does not need to run, referenced by the AI app's MCP config, see [below](#ai-layout-mcp) |
| macOS | `WriterStudio-macos.zip` | Unzip and drag WriterStudio.app to Applications |
| Linux | `WriterStudio-x86_64.AppImage` | `chmod +x` then run |

Optional TeX toolchain (`xelatex` + `pdftocairo`).

## Features

### Content

* **Multi-font text.** Supports horizontal and vertical layout, per-character font and scale overrides, and automatic glyph fallback.
* **Handwriting perturbation.** Four presets plus full parameter control, independent hand-drawn rules for graphics and tables, and seed-based reproducibility.
* **Markdown and tables.** Renders headings, lists, and tables with hand-drawn table rules and offset cell text.
* **LaTeX and TikZ.** Formulas render with built-in `mathtext` without TeX. Full documents use a built-in subset engine without TeX and switch to `xelatex` plus `pdftocairo` when installed. TikZ requires TeX and can reflow node labels with your font chain.
* **SVG, PDF, and DXF import.** Interactive preview with optional hand-drawn jitter. PDF extracts vectors or reflows text into handwriting fonts, and DXF supports layer filtering, block expansion, and unit scaling.
* **Multi-page layout.** Supports multi-page documents, fixed line height, and linked fixed-height text boxes across pages or columns with synced styling, page-range batch export, and 180° odd/even duplex G-code rotation.
* **Custom canvas guides.** Offers grid, single-ruled, and double-ruled guides with adjustable spacing, margins, line width, and color for on-screen alignment only (never exported).

### Editing and layout
* Stroke editing tools: move/transform/bend/re-perturb/delete individual strokes
* Paper presets and **reference layers**: import image/SVG/PDF underlays for alignment
* **Export**: G-code (for the plotter), PNG (custom resolution, 300 DPI default), SVG (vector, 1 unit = 1 mm), PDF (1:1 mm vector), and CAD DXF

## Supported font formats

| Type | Extension | Notes |
|------|-----------|-------|
| Hershey single-stroke | `.jhf` | 32 built-in Latin/symbol fonts |
| Single-stroke JSON | `STRK-*.json` | Built-in Chinese Kai (20,976 glyphs) |
| TrueType/OpenType | `.ttf` `.otf` | Outlines converted to single strokes via fontTools |
| G-code glyph library | one file per glyph | Directory of per-character G-code |
| `.gfont` | `.gfont` | Single-stroke font package |

## AI layout (MCP)

MCP clients such as Claude Desktop and Cline can control a running WriterStudio window through a local bridge process. The client lays out handwritten text, Markdown tables, TikZ diagrams, and math formulas directly on the open page. Every edit stays in the app undo history.

WriterStudio embeds a local TCP service on `127.0.0.1` using default port `8765`. The bridge process has no GUI and requires an open WriterStudio window.

### Setup

1. Open WriterStudio. Open **AI Service Settings…** from the **AI Layout** menu, confirm that the service is enabled, and note the port number.
2. Locate the bridge command for your platform:

| Platform | Bridge location | `command` | `args` |
|----------|-----------------|-----------|--------|
| Windows | Download `WriterStudioMCP.exe` from Releases and store it in a fixed folder | `"C:\\Tools\\WriterStudioMCP.exe"` | `["--port", "8765"]` |
| Linux AppImage | Bundled inside the AppImage | `"/path/to/WriterStudio-x86_64.AppImage"` | `["--mcp", "--port", "8765"]` |
| macOS | `/Applications/WriterStudio.app/Contents/MacOS/WriterStudioMCP` | Full path above | `["--port", "8765"]` |
| From source | Run `pip install '.[ai]'` to install `writerstudio-mcp` | `"writerstudio-mcp"` or `"python"` | `["--port", "8765"]` or `["-m", "writerstudio.ai.bridge", "--port", "8765"]` |

3. Add the server entry to your MCP client configuration and restart the client. Windows example:

```json
{
  "mcpServers": {
    "writerstudio": {
      "command": "C:\\Tools\\WriterStudioMCP.exe",
      "args": ["--port", "8765"]
    }
  }
}
```

You can also set the port with the `WRITERSTUDIO_MCP_PORT` environment variable.

<details>
<summary><b>Available tools (39)</b></summary>

| Category | Tools | Summary |
|----------|-------|---------|
| Page and fonts | `get_page_info`, `list_pages`, `add_page`, `switch_page`, `remove_page`, `set_page`, `list_fonts`, `rescan_fonts`, `list_objects` | Read or update page size/guides and multi-page layout, filter fonts with glyph counts, hot-reload font directories, and list objects |
| Content creation | `add_text`, `paginate_text`, `add_markdown`, `add_tikz`, `add_equation`, `add_pdf`, `add_dxf` | Add handwritten text, auto-paginated long text, Markdown tables and paragraphs, TikZ diagrams, math formulas, PDF, and DXF with `anchor` alignment |
| Object editing | `update_text`, `move_object`, `transform_object`, `remove_object`, `clear_page` | Update text content or style, move, scale, rotate, remove objects, or clear the page |
| Reference layers | `list_references`, `add_reference_image`, `update_reference`, `remove_reference` | Manage non-printing underlay images for form alignment |
| Calibration, checks, and output | `measure_text`, `check_layout`, `check_tex`, `render_preview`, `pen_test`, `set_start_origin`, `get_machine_settings`, `set_machine_settings`, `open_project`, `save_project`, `export_gcode`, `export_pages_gcode`, `export_pdf`, `export_dxf` | Measure text and missing glyphs without editing the page, detect bounds/overlap errors, check TeX, render previews, run pen tests/origin calibration and machine settings, manage projects, and export G-code/PDF/DXF |

Notes:

* Pass `include_references=true` to `render_preview` to draw underlay images at their configured opacity for alignment checks.
* Connect the plotter over serial in WriterStudio before calling `pen_test` or `set_start_origin`.

</details>

<details>
<summary><b>Connection troubleshooting and self-check</b></summary>

Before the first tool call, the bridge verifies the port with a 3-second `__ping` probe. Regular tool calls time out after 25 seconds. If the configured port fails, the bridge reads the port from the WriterStudio settings file and tries once more.

Common errors and fixes:

* No listener on the port: confirm that WriterStudio is running and that the service is enabled in **AI Service Settings…** under the **AI Layout** menu.
* Port used by another program: the socket connects but sends no valid protocol response within 3 seconds. Change the port in **AI Service Settings…** and update the MCP configuration to match.
* Request timed out: the operation may have finished inside WriterStudio. Call `list_objects` to inspect the page before retrying so you do not duplicate objects.

Run the offline self-check to verify MCP dependencies and confirm that all 39 tools register:

```bash
python -m writerstudio.ai.bridge --self-check
```

</details>

## License

This software: GPL-3.0-or-later, see [LICENSE](LICENSE).

Third-party data in bundled fonts:

* `fonts/builtin/hershey/*.jhf` — Hershey Fonts. Originally created by Dr. A. V. Hershey (U.S. National Bureau of Standards); data format by James Hurt (Cognition, Inc.). Free to use, including commercially, provided the acknowledgement is kept with the data; see [`fonts/builtin/hershey/ACKNOWLEDGEMENT.txt`](writerstudio/fonts/builtin/hershey/ACKNOWLEDGEMENT.txt).
* `fonts/builtin/stroke-json/STRK-Kaiti.json` — Chinese single-stroke font generated from a TTF by [chinese-hershey-font](https://github.com/LingDong-/chinese-hershey-font) (MIT, Copyright (c) 2018 Lingdong Huang).

<details>
<summary><b>Run from source</b></summary>

```bash
pip install -r requirements.txt   # or pip install .
python -m writerstudio            # start the UI
python -m pytest -q               # run tests (no display needed)
```

</details>

<details>
<summary><b>Build</b></summary>

PyInstaller cannot cross-compile; build natively on each platform:

```bash
pip install ".[ai]" pyinstaller  # includes MCP bridge dependencies
pyinstaller writerstudio.spec    # single-file portable exe on Windows; directory build on Linux/macOS
python scripts/make_appimage.py  # Linux: assemble the directory build into an AppImage (zero-install distribution)
```

</details>

<details>
<summary><b>Project layout</b></summary>

```
├── writerstudio/
│   ├── core/       data layer (pure Python, no Qt)
│   ├── fonts/      font system (5 format parsers + layout engine + perturbation pipeline)
│   ├── perturb/    handwriting perturbation engine
│   ├── content/    Markdown / LaTeX / TikZ / SVG import
│   ├── machine/    G-code generation / GRBL protocol / serial link / path optimization
│   ├── ai/         AI layout (MCP service + stdio bridge)
│   └── ui/         PySide6 UI layer
├── native/         Rust native rendering & geometry library (optional build, pure-Python fallback)
├── tests/          unit tests (`python -m pytest -q`, offscreen)
├── tools/          helper scripts
└── scripts/        AppImage packaging, AI layout demo scripts
```

All tests run offscreen (`QT_QPA_PLATFORM=offscreen`), so they work on headless machines/CI.

</details>
