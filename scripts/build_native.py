#!/usr/bin/env python3
"""构建 WriterStudio Rust 原生动态库并安装到 ``writerstudio/_native/``。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NATIVE_DIR = ROOT / "native"
OUT_DIR = ROOT / "writerstudio" / "_native"


def _lib_filename() -> str:
    if sys.platform == "win32":
        return "writerstudio_native.dll"
    if sys.platform == "darwin":
        return "libwriterstudio_native.dylib"
    return "libwriterstudio_native.so"


def _configure_stdio() -> None:
    """在非 UTF-8 控制台下尽量将标准流切为 UTF-8，避免输出异常。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def build() -> Path:
    _configure_stdio()
    manifest = NATIVE_DIR / "Cargo.toml"
    if not manifest.is_file():
        raise FileNotFoundError(f"Rust manifest not found: {manifest}")

    cmd = ["cargo", "build", "--release", "--manifest-path", str(manifest)]
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, check=True)

    lib_name = _lib_filename()
    built = NATIVE_DIR / "target" / "release" / lib_name
    if not built.is_file():
        raise FileNotFoundError(f"Built library not found: {built}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    dest = OUT_DIR / lib_name
    shutil.copy2(built, dest)
    print(f"Installed native library: {dest} ({dest.stat().st_size} bytes)")
    return dest


if __name__ == "__main__":
    build()
