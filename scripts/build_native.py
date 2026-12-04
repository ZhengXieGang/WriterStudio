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


def build() -> Path:
    manifest = NATIVE_DIR / "Cargo.toml"
    if not manifest.is_file():
        raise FileNotFoundError(f"未找到 Rust 工程文件: {manifest}")

    cmd = ["cargo", "build", "--release", "--manifest-path", str(manifest)]
    print("运行:", " ".join(cmd))
    subprocess.run(cmd, check=True)

    lib_name = _lib_filename()
    built = NATIVE_DIR / "target" / "release" / lib_name
    if not built.is_file():
        raise FileNotFoundError(f"未找到编译产物: {built}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    dest = OUT_DIR / lib_name
    shutil.copy2(built, dest)
    print(f"已安装原生库到: {dest} ({dest.stat().st_size} bytes)")
    return dest


if __name__ == "__main__":
    build()
