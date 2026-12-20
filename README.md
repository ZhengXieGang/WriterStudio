# WriterStudio

**简体中文** | [English](README.en.md)

[![Release](https://img.shields.io/github/v/release/ZhengXieGang/WriterStudio?style=flat-square&logo=github&label=Release)](https://github.com/ZhengXieGang/WriterStudio/releases)
[![License](https://img.shields.io/github/license/ZhengXieGang/WriterStudio?style=flat-square&color=blue&label=License)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Rust](https://img.shields.io/badge/Rust-Native%20Accel-DEA584?style=flat-square&logo=rust&logoColor=black)
![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-555555?style=flat-square)
![MCP](https://img.shields.io/badge/AI-MCP%20Ready-7C3AED?style=flat-square)

GRBL 写字机上位机软件。文字、表格、LaTeX公式、TikZ、SVG矢量图，笔画编辑，手写模拟 一个软件全搞定：
可多字体混排、可调手写随机扰动、可纸张对齐参考层。

![WriterStudio 软件界面：AI (MCP) 自动排版生成的脱敏版《实验五：OTL 分立功率放大器实验》双栏手写笔记，纯白纸面无底图，启用完整三级手写扰动与多字体混排，包含 TikZ 手绘 OTL 电路原理图、性能指标单线公式与调试指标对比表](resources/preview.png)

## 下载与使用

到 [Releases](https://github.com/ZhengXieGang/WriterStudio/releases) 页面下载对应平台的文件：

| 平台 | 文件 | 用法 |
|------|------|------|
| Windows | `WriterStudio.exe` | 下载后双击运行，免安装 |
| Windows | `WriterStudioMCP.exe` | AI 智能排版（MCP）桥，无需运行；供 AI 应用的 MCP 配置引用，见[下文](#ai-智能排版mcp) |
| macOS | `WriterStudio-macos.zip` | 解压后将 WriterStudio.app 拖入「应用程序」 |
| Linux | `WriterStudio-x86_64.AppImage` | 下载后 `chmod +x` 直接运行 |

可选安装 TeX 工具链（ `xelatex` + `pdftocairo`）

## 功能特性

### 书写内容

* **多字体文本。** 支持横排、竖排与逐字指定字体和缩放，缺字按字体链自动回退。
* **手写扰动。** 提供四档预设和全参数调节，文字与线条可独立设定，同种子可复现。
* **Markdown 表格。** 支持标题、列表与表格，表格线带手绘起伏，单元格文字跟随行线对齐。
* **LaTeX 与 TikZ。** 公式用内置 `mathtext` 免 TeX 渲染，完整文档无 TeX 时走内置子集排版，装有 `xelatex` 和 `pdftocairo` 时自动忠实编译。TikZ 需外部 TeX，节点文字可用软件字体重排。
* **SVG、PDF 与 DXF 导入。** 支持导入预览与手绘抖动。PDF 可提取矢量或重排文字，DXF 支持图层过滤、块展开与单位换算。
* **多页排版。** 支持多页文档、固定行距与定高文本框跨页续写（也可同页分栏），整链样式联动；支持按页范围批量导出及双面奇偶页 180° 旋转 G-code。
* **自定义辅助线。** 画布支持网格、单横线与双横线样式，可调间距、四向留白、线宽与颜色，仅作排版参考不参与导出。

### 编辑与排版
* 笔画编辑工具：单笔画移动/变换/弯折/重扰动/删除
* 纸张预设与**参考层**：可导入图片/SVG/PDF 底图作为位置参考
* **导出**：G-code（发写字机）、PNG（位图，分辨率可自定义，默认 300 DPI）、
  SVG（矢量，1 单位 = 1 mm）、PDF（1:1 物理 mm 矢量）与 CAD DXF

## 支持的字体格式

| 类型 | 扩展名 | 说明 |
|------|--------|------|
| Hershey 单线 | `.jhf` | 内置 32 款拉丁/符号字体 |
| 单线笔画 JSON | `STRK-*.json` | 内置中文楷体（20976 字形） |
| TrueType/OpenType | `.ttf` `.otf` | 经 fontTools 解析轮廓转单线 |
| gcode 字符库 | 每字符一文件 | 每字符一段 G-code 的字库目录 |
| `.gfont` | `.gfont` | 单线笔画字体包 |

## AI 智能排版（MCP）

MCP 客户端（例如 Claude Desktop 和 Cline）可以通过本地桥接进程控制正在运行的 WriterStudio 窗口。客户端负责排版文字、Markdown 表格、TikZ 图形和数学公式，所有修改都会进入软件的撤销历史。

WriterStudio 内嵌一个仅监听 `127.0.0.1` 的本地 TCP 服务，默认端口为 `8765`。桥接进程没有界面，必须配合已打开的 WriterStudio 运行。

### 配置步骤

1. 打开 WriterStudio。在 **AI 排版** 菜单打开 **AI 服务设置…**，确认服务已开启并记下端口号。
2. 按当前平台获取桥接进程路径：

| 平台 | 桥接程序位置 | `command` 写法 | `args` 写法 |
|------|--------------|----------------|-------------|
| Windows | Releases 页面单独下载 `WriterStudioMCP.exe` 并放入固定目录 | `"C:\\Tools\\WriterStudioMCP.exe"` | `["--port", "8765"]` |
| Linux AppImage | 已内置在 AppImage 内 | `"/你的路径/WriterStudio-x86_64.AppImage"` | `["--mcp", "--port", "8765"]` |
| macOS | `/Applications/WriterStudio.app/Contents/MacOS/WriterStudioMCP` | 填写该完整路径 | `["--port", "8765"]` |
| 源码运行 | 执行 `pip install '.[ai]'` 后获得 `writerstudio-mcp` | `"writerstudio-mcp"` 或 `"python"` | `["--port", "8765"]` 或 `["-m", "writerstudio.ai.bridge", "--port", "8765"]` |

3. 将配置写入 MCP 客户端的配置文件并重启客户端。以下为 Windows 示例：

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

也可以通过环境变量 `WRITERSTUDIO_MCP_PORT` 指定端口。

<details>
<summary><b>可用工具列表（39 个）</b></summary>

| 类别 | 工具名 | 说明 |
|------|--------|------|
| 页面与字库 | `get_page_info`, `list_pages`, `add_page`, `switch_page`, `remove_page`, `set_page`, `list_fonts`, `rescan_fonts`, `list_objects` | 读写页面尺寸/辅助线与多页管理，按名称或类型过滤字体并返回字形数，热重载外部字库，列出当前页对象 |
| 内容添加 | `add_text`, `paginate_text`, `add_markdown`, `add_tikz`, `add_equation`, `add_pdf`, `add_dxf` | 添加手写文本、长文自动分页、Markdown 表格与段落、TikZ 图形、数学公式、PDF 和 DXF，支持 `anchor` 对齐格线 |
| 对象编辑 | `update_text`, `move_object`, `transform_object`, `remove_object`, `clear_page` | 修改文本内容与样式，移动、缩放、旋转、删除对象或清空当前页 |
| 参考底图 | `list_references`, `add_reference_image`, `update_reference`, `remove_reference` | 管理不参与输出的参考图层，用于表单套打对齐 |
| 标定、检查与输出 | `measure_text`, `check_layout`, `check_tex`, `render_preview`, `pen_test`, `set_start_origin`, `get_machine_settings`, `set_machine_settings`, `open_project`, `save_project`, `export_gcode`, `export_pages_gcode`, `export_pdf`, `export_dxf` | 无副作用测量文本尺寸与缺字，检查越界与重叠，检测 TeX 环境，渲染预览图，串口落笔测试/起点校准与机器参数读写，读写项目并导出 G-code/PDF/DXF |

补充说明：

* 传入 `render_preview(include_references=true)` 可按设定透明度叠画参考底图，便于核对套打位置。
* `pen_test` 和 `set_start_origin` 需要先在软件中连接写字机串口。

</details>

<details>
<summary><b>连接排查与自检</b></summary>

桥接进程首次调用工具前会发送 3 秒探针（`__ping`）验证端口，正式调用超时时间为 25 秒。如果配置的端口不可达，桥接进程会自动读取软件配置文件中的端口再尝试一次。

常见报错与处理方式：

* 提示没有程序在监听：确认 WriterStudio 已打开，并在 **AI 排版** 菜单的 **AI 服务设置…** 中勾选开启服务。
* 提示端口被其他程序占用：3 秒内连上但无协议应答，说明该端口被其他进程占用。在 **AI 服务设置…** 更换端口，并同步更新 MCP 配置。
* 提示回话超时：调用可能已在软件内执行完成。先调用 `list_objects` 核对当前文档，不要盲目重试以免重复添加内容。

源码或打包环境下可运行离线自检，验证 MCP 依赖与 39 个工具注册状态：

```bash
python -m writerstudio.ai.bridge --self-check
```

</details>

## 许可

本软件：GPL-3.0-or-later，详见 [LICENSE](LICENSE)。

内置字库的第三方数据：

* `fonts/builtin/hershey/*.jhf` —— Hershey Fonts。原始创建者 Dr. A. V. Hershey
  （U.S. National Bureau of Standards），字体数据格式来自 James Hurt（Cognition,
  Inc.）。可自由使用（含商业），须随数据保留致谢文本，见
  [`fonts/builtin/hershey/ACKNOWLEDGEMENT.txt`](writerstudio/fonts/builtin/hershey/ACKNOWLEDGEMENT.txt)。
* `fonts/builtin/stroke-json/STRK-Kaiti.json` —— 中文单线字库，由
  [chinese-hershey-font](https://github.com/LingDong-/chinese-hershey-font)（MIT，
  Copyright (c) 2018 Lingdong Huang）从 TTF 生成。

<details>
<summary><b>从源码运行</b></summary>

```bash
pip install -r requirements.txt   # 或 pip install .
python -m writerstudio            # 启动界面
python -m pytest -q               # 运行测试（无需显示器）
```

</details>

<details>
<summary><b>构建</b></summary>

PyInstaller 不能交叉编译，三个平台各自原生构建：

```bash
pip install ".[ai]" pyinstaller  # 含 AI 排版桥（MCP）依赖
pyinstaller writerstudio.spec    # Windows 出单文件便携 exe；Linux/macOS 出目录版
python scripts/make_appimage.py  # Linux：把目录版组装成 AppImage（零安装分发）
```

</details>

<details>
<summary><b>目录结构</b></summary>

```
├── writerstudio/
│   ├── core/       数据层（纯 Python，无 Qt 依赖）
│   ├── fonts/      字体系统（5 种格式解析 + 排版引擎 + 扰动管道）
│   ├── perturb/    手写扰动引擎
│   ├── content/    Markdown / LaTeX / TikZ / SVG 导入
│   ├── machine/    G-code 生成 / GRBL 协议 / 串口链路 / 路径优化
│   ├── ai/         AI 智能排版（MCP 服务 + stdio 桥）
│   └── ui/         PySide6 界面层
├── native/         Rust 原生渲染与几何加速库（可选编译，缺失时自动降级纯 Python）
├── tests/          单元测试（`python -m pytest -q`，离屏运行）
├── tools/          辅助脚本
└── scripts/        AppImage 组装、AI 排版演示脚本
```

测试全部离屏可跑（`QT_QPA_PLATFORM=offscreen`），无显示器环境/CI 直接执行。

</details>
