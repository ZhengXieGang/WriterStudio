"""作业断点快照与磁盘持久化，支持暂停/中断/重连后无缝续写。"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

DEFAULT_CHECKPOINT_FILENAME = "last_job_checkpoint.json"


def default_checkpoint_path() -> Path:
    """返回默认断点文件路径（跟随 ``WRITERSTUDIO_HOME`` / ``~/.writerstudio``）。"""
    # 延迟导入避免 machine -> recovery -> project -> machine 循环依赖
    override = os.environ.get("WRITERSTUDIO_HOME")
    if override:
        return Path(override) / DEFAULT_CHECKPOINT_FILENAME
    return Path.home() / ".writerstudio" / DEFAULT_CHECKPOINT_FILENAME


@dataclass
class JobCheckpoint:
    """一次发送作业的断点状态快照。"""

    source_name: str = ""
    lines: list[str] = field(default_factory=list)
    next_index: int = 0
    total_lines: int = 0
    xy: Optional[tuple[float, float]] = None
    z: Optional[float] = None
    abs_mode: bool = True
    units_mm: bool = True
    pen_down: bool = False
    motion: str = ""
    feed: Optional[float] = None
    draw_length: float = 0.0
    pen_hint: Optional[dict[str, Any]] = None
    orig_pen_down_z: Optional[float] = None
    spindle_s: Optional[float] = None
    saved_at: float = 0.0

    @property
    def has_remaining(self) -> bool:
        """是否还存在待续写的剩余指令行。"""
        total = self.total_lines or len(self.lines)
        return bool(self.lines) and 0 <= self.next_index < min(total, len(self.lines))

    @property
    def progress_percent(self) -> float:
        """当前断点进度百分比（0~100）。"""
        total = self.total_lines or len(self.lines)
        if total <= 0:
            return 0.0
        return max(0.0, min(100.0, self.next_index / total * 100.0))

    def to_data(self) -> dict[str, Any]:
        return {
            "version": 1,
            "source_name": self.source_name,
            "lines": list(self.lines),
            "next_index": int(self.next_index),
            "total_lines": int(self.total_lines or len(self.lines)),
            "xy": [float(self.xy[0]), float(self.xy[1])] if self.xy is not None else None,
            "z": float(self.z) if self.z is not None else None,
            "abs_mode": bool(self.abs_mode),
            "units_mm": bool(self.units_mm),
            "pen_down": bool(self.pen_down),
            "motion": str(self.motion or ""),
            "feed": float(self.feed) if self.feed is not None else None,
            "draw_length": float(self.draw_length),
            "pen_hint": dict(self.pen_hint) if self.pen_hint is not None else None,
            "orig_pen_down_z": (
                float(self.orig_pen_down_z)
                if self.orig_pen_down_z is not None else None
            ),
            "spindle_s": (
                float(self.spindle_s)
                if self.spindle_s is not None else None
            ),
            "saved_at": float(self.saved_at or time.time()),
        }

    @classmethod
    def from_data(cls, data: dict[str, Any] | None) -> Optional["JobCheckpoint"]:
        if not isinstance(data, dict):
            return None
        lines = [str(ln) for ln in (data.get("lines") or []) if str(ln).strip()]
        if not lines:
            return None
        try:
            next_index = int(data.get("next_index", 0))
            total_lines = int(data.get("total_lines", len(lines)))
        except (TypeError, ValueError):
            return None
        xy_raw = data.get("xy")
        xy: Optional[tuple[float, float]] = None
        if isinstance(xy_raw, (list, tuple)) and len(xy_raw) >= 2:
            try:
                xy = (float(xy_raw[0]), float(xy_raw[1]))
            except (TypeError, ValueError):
                xy = None
        z_raw = data.get("z")
        z_val: Optional[float] = None
        if z_raw is not None:
            try:
                z_val = float(z_raw)
            except (TypeError, ValueError):
                z_val = None
        feed_raw = data.get("feed")
        feed_val: Optional[float] = None
        if feed_raw is not None:
            try:
                feed_val = float(feed_raw)
            except (TypeError, ValueError):
                feed_val = None
        hint_raw = data.get("pen_hint")
        hint = dict(hint_raw) if isinstance(hint_raw, dict) else None
        try:
            draw_len = float(data.get("draw_length", 0.0) or 0.0)
        except (TypeError, ValueError):
            draw_len = 0.0
        orig_z_raw = data.get("orig_pen_down_z")
        orig_z_val: Optional[float] = None
        if orig_z_raw is not None:
            try:
                orig_z_val = float(orig_z_raw)
            except (TypeError, ValueError):
                orig_z_val = None
        s_raw = data.get("spindle_s")
        s_val: Optional[float] = None
        if s_raw is not None:
            try:
                s_val = float(s_raw)
            except (TypeError, ValueError):
                s_val = None
        try:
            saved_at = float(data.get("saved_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            saved_at = 0.0

        cp = cls(
            source_name=str(data.get("source_name", "") or ""),
            lines=lines,
            next_index=next_index,
            total_lines=total_lines,
            xy=xy,
            z=z_val,
            abs_mode=bool(data.get("abs_mode", True)),
            units_mm=bool(data.get("units_mm", True)),
            pen_down=bool(data.get("pen_down", False)),
            motion=str(data.get("motion", "") or ""),
            feed=feed_val,
            draw_length=draw_len,
            pen_hint=hint,
            orig_pen_down_z=orig_z_val,
            spindle_s=s_val,
            saved_at=saved_at,
        )
        return cp if cp.has_remaining else None


def save_checkpoint(cp: JobCheckpoint, path: Optional[Path] = None) -> None:
    """原子保存断点快照到磁盘。"""
    dst = Path(path) if path is not None else default_checkpoint_path()
    dst.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(cp.to_data(), ensure_ascii=False, separators=(",", ":"))
    tmp = dst.with_name(dst.name + ".part")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, dst)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def load_checkpoint(path: Optional[Path] = None) -> Optional[JobCheckpoint]:
    """从磁盘加载断点快照；不存在或无效返回 None。"""
    src = Path(path) if path is not None else default_checkpoint_path()
    if not src.is_file():
        return None
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except Exception:
        return None
    return JobCheckpoint.from_data(raw)


def clear_checkpoint(path: Optional[Path] = None) -> None:
    """清除磁盘上的断点文件。"""
    dst = Path(path) if path is not None else default_checkpoint_path()
    try:
        if dst.exists():
            dst.unlink()
    except OSError:
        pass
