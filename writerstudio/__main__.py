"""应用入口：``python -m writerstudio`` 或安装后的 ``writerstudio``。"""

from __future__ import annotations


def _install_crash_log() -> None:
    """把致命信号（段错误/abort）时的 Python 栈写进 ``~/.writerstudio/crash.log``。

    Qt 内部崩溃的 core 里只有 C++ 帧（0.2.0 的四次 SIGSEGV 就是这样，栈上
    全是 libQt6Widgets 的地址，连不上 Python 侧发生了什么）；faulthandler
    在信号发生时 dump 所有线程的 Python 栈，是唯一能留下「当时在跑什么」
    的手段。写失败（只读 HOME 等）时静默跳过，不影响启动。
    """
    try:
        import faulthandler
        import os
        import time

        from .recovery import home_dir

        path = home_dir() / "crash.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a", buffering=1, encoding="utf-8")  # noqa: SIM115
        faulthandler.enable(file=handle, all_threads=True)
        handle.write(f"\n=== 会话开始 {time.strftime('%Y-%m-%d %H:%M:%S')} "
                     f"pid={os.getpid()} ===\n")
    except Exception:
        pass


def _apply_desktop_identity(app) -> None:
    """绑定应用桌面标识与图标（Wayland/X11 任务栏与窗口标题栏图标）。

    * ``setDesktopFileName("writerstudio")``：在 Linux Wayland 下决定
      ``xdg_toplevel.app_id``，与 ``writerstudio.desktop`` / ``StartupWMClass``
      严格对齐；
    * ``setWindowIcon(app_icon())``：在支持 ``xdg-toplevel-icon-v1`` 的
      Wayland 合成器（如 KDE Plasma 6 / KWin 6.2+）、X11、Windows 与 macOS
      上直接把应用多档位图图标送给窗口管理器，避免退化成通用 Wayland 图标。
    """
    import sys

    app.setApplicationName("WriterStudio")
    app.setApplicationDisplayName("WriterStudio")
    app.setOrganizationName("WriterStudio")
    app.setDesktopFileName("writerstudio")

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "WriterStudio.App")
        except Exception:
            pass

    try:
        from .ui.icons import app_icon
        ic = app_icon()
        if not ic.isNull():
            app.setWindowIcon(ic)
    except Exception:
        pass


def _self_check(require_native: bool = False) -> int:
    """无桌面环境的最小启动自检（打包产物冒烟用）。

    用 offscreen 平台插件完整构造一次主窗口再关闭，覆盖 Qt 库、平台插件、
    bundled 资源与各面板的构造链。返回 0 即通过。CI 在**干净**容器里对
    AppImage 跑这一步，能抓住「没打 Qt 插件/系统库」这类漏打包问题。
    传入 ``require_native=True``（``--require-native``）时，额外强制要求
    Rust 原生动态库与 ``PySide6.QtPdf`` 均成功加载，防止打包产物静默降级。
    """
    import os
    import sys
    import traceback

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        from PySide6.QtWidgets import QApplication

        from . import _native
        from .i18n import update as _i18n_update
        from .settings import Settings

        app = QApplication(sys.argv[:1])
        _apply_desktop_identity(app)
        settings = Settings()
        # 先定语言再导入/构造任何界面（模块级/构造时的 tr() 都取当前值）
        _i18n_update(settings.ui_language())
        from .ui.main_window import MainWindow
        from .ui.theme import apply_theme

        apply_theme(app, settings.ui_theme())
        win = MainWindow(settings=settings)
        win.show()
        app.processEvents()
        ok = win.isVisible()
        win.close()
        app.processEvents()
        native_ok = _native.is_available()
        try:
            from PySide6.QtPdf import QPdfDocument
            qtpdf_ok = QPdfDocument is not None
        except Exception:
            qtpdf_ok = False
        try:
            from .fonts import ttf_stroke
            ttf_stroke_ok = ttf_stroke.is_available()
        except Exception:
            ttf_stroke_ok = False
        from .i18n import current_language
        print(f"self-check: {'ok' if ok else 'window not visible'} "
              f"(language={current_language()}, "
              f"native={'ok' if native_ok else 'off'}, "
              f"qtpdf={'ok' if qtpdf_ok else 'off'}, "
              f"ttf_stroke={'ok' if ttf_stroke_ok else 'off'})")
        if not ok:
            return 1
        if require_native and (not native_ok or not qtpdf_ok or not ttf_stroke_ok):
            missing = []
            if not native_ok:
                missing.append("native lib")
            if not qtpdf_ok:
                missing.append("PySide6.QtPdf")
            if not ttf_stroke_ok:
                missing.append("ttf_stroke (opencv-contrib-python-headless/scipy/Pillow)")
            print("self-check failed: --require-native missing: "
                  + ", ".join(missing), file=sys.stderr)
            return 1
        return 0
    except Exception:
        traceback.print_exc()
        return 1


def main() -> int:
    import sys

    _install_crash_log()

    # 打包冒烟（CI 用）：不进入事件循环，构造完窗口即退出
    if "--self-check" in sys.argv:
        return _self_check(require_native="--require-native" in sys.argv)

    from PySide6.QtWidgets import QApplication

    from .i18n import update as _i18n_update
    from .settings import Settings

    app = QApplication(sys.argv)
    _apply_desktop_identity(app)

    settings = Settings()
    # 语言要在导入/构造任何窗口之前定下来（tr() 在构造时取值）
    _i18n_update(settings.ui_language())
    from .ui.main_window import MainWindow

    # 主题在创建任何窗口前套用（QApplication 级样式表全局生效）；
    # 主题库缺失时返回 False，退化为系统原生样式
    from .ui.theme import apply_theme
    apply_theme(app, settings.ui_theme())

    win = MainWindow(settings=settings)

    # 命令行可带一个项目或 G-code 文件直接打开
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    if args:
        from .machine.gcode_parser import is_gcode_path
        if is_gcode_path(args[0]):
            win._open_gcode_path(args[0])
        else:
            win._load_project_path(args[0])

    win.show()
    # 异常退出留下的未保存内容：问一句是否恢复（正常启动无该文件则跳过）
    try:
        win.maybe_offer_recovery()
    except Exception:
        pass
    try:
        return app.exec()
    finally:
        # 任何异常退出路径都走一次正常关窗：closeEvent 里会停掉字体
        # 后台线程、断开串口——带着活线程解释器退出会段错误闪退
        try:
            win.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
