"""串口链接：与 GRBL 控制器通信（流式发送 + 状态轮询）。

设计要点：
    * 使用 GRBL 的**字符计数流控**：在途字节数（已发送 − 已确认）不超过
      ``RX_BUFFER_SIZE``（默认 128），避免控制器缓冲溢出丢步。
    * **后台线程**读串口，主线程通过回调接收事件（便于 Qt 使用）。
    * 支持暂停/继续/中止、实时状态轮询、Jog、回零、设零点。
    * 通过 :class:`SerialBackend` 协议隔离 pyserial，便于用虚拟串口或
      :class:`FakeSerial` 做单元测试。

线程模型：``connect()`` 启动读线程；写操作加锁，可跨线程调用。
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Sequence

from ..i18n import tr, trf
from . import grbl
from .checkpoint import JobCheckpoint, default_checkpoint_path
from .config import (
    GCodeConfig,
    PEN_CUSTOM,
    PEN_LASER,
    PEN_M3M5,
    PEN_M7M9,
    PEN_SERVO_ANGLE,
    PEN_Z,
    filter_forbidden_lines,
    is_effective_pen_lift_line,
    merge_forbidden_commands,
)
from .profile import MachineProfile

RX_BUFFER_SIZE = 128          # GRBL 默认接收缓冲字节数
STATUS_POLL_INTERVAL = 0.2    # 状态轮询间隔（秒），对齐 GRBL 上游推荐的 ≤ 5 Hz 上限
ACTIVE_STATUS_POLL_INTERVAL = 0.2  # 运行中/暂停排空期同样限频 ≤ 5 Hz，避免高频 ? 拥塞固件/串口
PROBE_MIN_SETTINGS = 4        # 收到这么多条 $N=… 才认定是一份 $$ 应答
SERIAL_FLUSH_TIMEOUT = 0.5    # 断开时最多等待串口发送队列排空（秒）
SERIAL_CLOSE_TIMEOUT = 0.5
SERIAL_READER_JOIN_TIMEOUT = 1.0
SERIAL_LOG_ENV = "WRITERSTUDIO_SERIAL_LOG"
DEFAULT_SERIAL_LOG_FILENAME = "serial_debug.log"


def _resolve_serial_log_env() -> Optional[Path]:
    """解析环境变量 WRITERSTUDIO_SERIAL_LOG，未启用时返回 None。"""
    raw = os.environ.get(SERIAL_LOG_ENV, "").strip()
    if not raw or raw.lower() in ("0", "false", "off", "no"):
        return None
    if raw.lower() in ("1", "true", "on", "yes"):
        return default_checkpoint_path().parent / DEFAULT_SERIAL_LOG_FILENAME
    return Path(raw).expanduser()


def _format_serial_bytes(data: bytes) -> str:
    """将串口原始字节格式化为可读文本，实时控制字符显式标记。"""
    if not data:
        return ""
    special = {
        b"?": "?",
        b"!": "!",
        b"~": "~",
        b"\x18": "<CTRL-X 0x18>",
        b"\x85": "<JOG-CANCEL 0x85>",
    }
    if data in special:
        return special[data]
    text = data.decode("ascii", "replace")
    return text.replace("\r", "\\r").replace("\n", "\\n")

# 注入队列来源标签：区分清偏移、暂停抬笔、继续恢复与手动保序操作，支持自由反复暂停/继续
_INJ_OFFSET = "offset"
_INJ_PAUSE = "pause"
_INJ_RESUME_MOVE = "resume_move"
_INJ_RESUME_DOWN = "resume_down"
_INJ_RESUME_MODAL = "resume_modal"
_INJ_MANUAL = "manual"

_GCODE_COMMENT_RE = re.compile(r"\([^)]*\)")
_GCODE_WORD_RE = re.compile(r"([A-Za-z])\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")


def _strip_gcode_comments(line: str) -> str:
    """去除 G-code 行内的括号注释与分号尾注，返回大写规范文本。"""
    s = _GCODE_COMMENT_RE.sub("", line)
    if ";" in s:
        s = s.split(";", 1)[0]
    return " ".join(s.strip().upper().split())


def _sanitize_job_line(line: str) -> str:
    """剥除作业行尾注释并清洗非 ASCII 字符，防止行尾 !/~/? 实时字符干扰 GRBL。"""
    s = _GCODE_COMMENT_RE.sub("", str(line or ""))
    semi = s.find(";")
    if semi >= 0:
        s = s[:semi]
    s = s.strip()
    if not s:
        return ""
    # 若仍存在非 ASCII 字符，去掉以免 encode("ascii", "replace") 转成 '?' 查询洪峰
    if not s.isascii():
        s = "".join(ch for ch in s if ord(ch) < 128).strip()
    return s


def _compact_gcode_line(line: str) -> str:
    """压缩单行 G-code 中的冗余空白，供超长行尝试缩减至 RX 缓冲上限内。"""
    s = _sanitize_job_line(line)
    if not s:
        return ""
    if s.startswith("$"):
        return s
    return "".join(s.split())


def _line_has_word(line: str, letter: str) -> bool:
    """判断单行 G-code 是否显式携带指定词字母（如 ``F``）。"""
    clean = _strip_gcode_comments(line)
    target = letter.upper()
    return any(w == target for w, _ in _GCODE_WORD_RE.findall(clean))


class _JobMotionTracker:
    """实时追踪已发送作业行的模态位置、进给与抬落笔状态。

    用于暂停时精确锁定「最后暂停的位置与笔状态」，确保恢复继续时：
    1. 暂停期间若手动移动过笔头，可先抬笔精准返回最后暂停的 ``(X, Y)``；
    2. 仅在暂停前确实处于落笔态时才落笔（精确还原斜坡 Z 高度），空程暂停绝不误落笔划纸；
    3. 被 Z 抬落笔改写的模态进给率 ``F`` 可按需恢复，避免后续省略 ``F`` 的行失速。
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.abs_mode: bool = True
        self.units_mm: bool = True
        self.motion: str = ""
        self.last_xy_motion: str = ""
        self.x: Optional[float] = None
        self.y: Optional[float] = None
        self.z: Optional[float] = None
        self.draw_feed: Optional[float] = None
        self.last_feed: Optional[float] = None
        self.spindle_on: Optional[bool] = None
        self.spindle_s: Optional[float] = None
        self.coolant_on: Optional[bool] = None

    @property
    def xy(self) -> Optional[tuple[float, float]]:
        if self.x is not None and self.y is not None:
            return (self.x, self.y)
        return None

    def feed(self, line: str) -> None:
        """解析一条已发出的作业 G-code 行，更新当前模态快照。"""
        clean = _strip_gcode_comments(line)
        if not clean or clean.startswith("$"):
            return
        words = [(ch, float(val)) for ch, val in _GCODE_WORD_RE.findall(clean)]
        if not words:
            return
        has_xy = False
        line_motion: Optional[str] = None
        line_f: Optional[float] = None
        for ch, val in words:
            if ch == "G":
                code = int(round(val))
                if abs(val - code) < 1e-6:
                    if code == 20:
                        self.units_mm = False
                    elif code == 21:
                        self.units_mm = True
                    elif code == 90:
                        self.abs_mode = True
                    elif code == 91:
                        self.abs_mode = False
                    elif code == 0:
                        line_motion = "G0"
                        self.motion = "G0"
                    elif code == 1:
                        line_motion = "G1"
                        self.motion = "G1"
                    elif code in (2, 3):
                        line_motion = f"G{code}"
                        self.motion = line_motion
            elif ch == "M":
                code = int(round(val))
                if abs(val - code) < 1e-6:
                    if code in (3, 4):
                        self.spindle_on = True
                    elif code == 5:
                        self.spindle_on = False
                    elif code in (7, 8):
                        self.coolant_on = True
                    elif code == 9:
                        self.coolant_on = False
            elif ch == "X":
                self.x = val if self.abs_mode else (self.x or 0.0) + val
                has_xy = True
            elif ch == "Y":
                self.y = val if self.abs_mode else (self.y or 0.0) + val
                has_xy = True
            elif ch == "Z":
                self.z = val if self.abs_mode else (self.z or 0.0) + val
            elif ch == "F":
                line_f = val
                self.last_feed = val
            elif ch == "S":
                self.spindle_s = val
        if has_xy:
            eff_motion = line_motion or self.motion
            if eff_motion:
                self.last_xy_motion = eff_motion
            if line_f is not None and eff_motion != "G0":
                self.draw_feed = line_f

    def pen_state(self, pen_cfg, sent_lines: list[str],
                  pen_hint: Optional[dict[str, Any]] = None) -> Optional[bool]:
        """依据笔控配置（并结合外部 G-code 提示）判定当前笔的显式状态。

        返回 ``True``（明确落笔）、``False``（明确抬笔）或 ``None``（作业中
        尚未出现该模式的显式抬落笔指令）。
        """
        hint_mode = pen_hint.get("pen_mode") if pen_hint else None
        if hint_mode == PEN_Z and pen_hint and pen_hint.get("pen_up_z") is not None:
            if self.z is None:
                return None
            return abs(self.z - float(pen_hint["pen_up_z"])) > 1e-3
        if (hint_mode == PEN_SERVO_ANGLE and pen_hint
                and pen_hint.get("pen_up_s") is not None):
            if self.spindle_on is False:
                return False
            if self.spindle_on is True and self.spindle_s is not None:
                return abs(self.spindle_s - float(pen_hint["pen_up_s"])) > 1e-3
            return None
        if pen_cfg is None:
            if hint_mode in (PEN_M3M5, PEN_LASER):
                if self.spindle_on is False:
                    return False
                if self.spindle_on is True:
                    return self.spindle_s is None or self.spindle_s > 1e-6
            elif hint_mode == PEN_M7M9:
                return self.coolant_on
            return None
        mode = getattr(pen_cfg, "pen_mode", PEN_Z)
        if mode == PEN_Z:
            if self.z is None:
                return None
            return abs(self.z - float(pen_cfg.pen_up_z)) > 1e-3
        if mode == PEN_SERVO_ANGLE:
            if self.spindle_on is False:
                return False
            if self.spindle_on is True and self.spindle_s is not None:
                return abs(self.spindle_s - float(pen_cfg.pen_up_s)) > 1e-3
            return None
        if mode in (PEN_M3M5, PEN_LASER):
            if self.spindle_on is False:
                return False
            if self.spindle_on is True:
                return self.spindle_s is None or self.spindle_s > 1e-6
            return None
        if mode == PEN_M7M9:
            return self.coolant_on
        if mode == PEN_CUSTOM:
            up_cmds = {_strip_gcode_comments(x) for x in pen_cfg.pen_up_lines()
                       if _strip_gcode_comments(x) and not _strip_gcode_comments(x).startswith("G4")}
            down_cmds = {_strip_gcode_comments(x) for x in pen_cfg.pen_down_lines()
                         if _strip_gcode_comments(x) and not _strip_gcode_comments(x).startswith("G4")}
            for raw in reversed(sent_lines):
                norm = _strip_gcode_comments(raw)
                if norm in down_cmds and norm not in up_cmds:
                    return True
                if norm in up_cmds and norm not in down_cmds:
                    return False
            return None
        return None

    def is_pen_down(self, pen_cfg, sent_lines: list[str],
                    pen_hint: Optional[dict[str, Any]] = None) -> bool:
        """判定暂停瞬间笔是否压在纸上（无显式抬落笔时按最后 XY 运动兜底）。"""
        explicit = self.pen_state(pen_cfg, sent_lines, pen_hint=pen_hint)
        if explicit is not None:
            return explicit
        # 作业未含显式抬落笔指令（如纯 G1 线段流）：正在执行直线插补视为落笔态
        return self.last_xy_motion in ("G1", "G2", "G3")


@dataclass
class _PauseSnapshot:
    """暂停瞬间的精确断点状态快照，用于自由恢复并从最后暂停处续写。"""

    line_index: int
    xy: Optional[tuple[float, float]]
    z: Optional[float]
    abs_mode: bool
    pen_down: bool
    feed: Optional[float]
    pen_cfg: object
    used_hold: bool
    motion: str = ""
    units_mm: bool = True
    spindle_s: Optional[float] = None
    moved_while_paused: bool = False


class State(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    ALARM = "alarm"


# 控制器状态串 → 软件状态。GRBL 可能在软件之外进入 Hold/Alarm
# （上一会话残留、物理暂停、限位/报警），必须同步显示，否则界面会误报
# 「空闲」并把作业发给一台保持中的机器（收到 ok 但不执行）。
_CONTROLLER_STATE = {
    "idle": State.IDLE,
    "run": State.RUNNING,
    "jog": State.RUNNING,
    "hold": State.PAUSED,
    "door": State.PAUSED,
    "check": State.PAUSED,
    "alarm": State.ALARM,
    "sleep": State.IDLE,
}


@dataclass
class LinkEvent:
    """从控制器收到/发出的事件。"""

    kind: str                 # line / status / ok / error / alarm / state / sent / profile / checkpoint / checkpoint_cleared
    text: str = ""
    status: Optional[grbl.MachineStatus] = None
    profile: Optional[MachineProfile] = None
    checkpoint: Optional[JobCheckpoint] = None


class SerialBackend(Protocol):
    """pyserial 的最小接口（便于测试替换）。"""

    def write(self, data: bytes) -> int: ...
    def read(self, size: int = 1) -> bytes: ...
    @property
    def in_waiting(self) -> int: ...
    def close(self) -> None: ...


def apply_serial_params(backend: object, dtr: Optional[bool] = None,
                        rts: Optional[bool] = None) -> None:
    """连接后设置 DTR/RTS 电平（若后端支持）。

    ESP32 等 dev-board 串口芯片会把 DTR/RTS 接到 EN/IO0 上，
    电平不对会导致打开串口即复位固件（开发板通病，故提供开关）。
    （dataBits/stopBits/parity/setRTS/setDTR）。
    """
    try:
        if dtr is not None and hasattr(backend, "setDTR"):
            backend.setDTR(dtr)
        if rts is not None and hasattr(backend, "setRTS"):
            backend.setRTS(rts)
    except Exception:
        pass


def list_ports() -> list[tuple[str, str]]:
    """列出可用串口 [(设备, 描述)]。"""
    try:
        from serial.tools import list_ports as lp
    except Exception:
        return []
    out = []
    for p in lp.comports():
        desc = p.description or ""
        if desc in ("n/a", "N/A"):
            desc = p.device
        out.append((p.device, desc))
    return out


class GrblLink:
    """GRBL 串口链接与流式发送器。"""

    def __init__(self, on_event: Optional[Callable[[LinkEvent], None]] = None) -> None:
        self._serial: Optional[SerialBackend] = None
        self._on_event = on_event or (lambda e: None)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.RLock()      # 保护队列与流控状态
        self._write_lock = threading.Lock()  # 独立串口写锁，防 Windows 并发 write 与 AB-BA 死锁

        self._line_buffer = bytearray()     # 未完成的行
        self._tag_buffer = bytearray()      # 未完成的状态串

        # 流控队列：在途行 (字节数, 是否注入行)；注入行不参与作业计数
        self._pending: deque[tuple[int, bool]] = deque()
        # 优先发送的注入行：(来源标签, 指令文本)，区分清偏移/暂停抬笔/继续恢复/手动保序
        self._injected: deque[tuple[str, str]] = deque()
        self._extra_inflight = 0
        self._job_lines_cache: list[str] = []
        self._job_full_lines: list[str] = []
        self._job_line_map: Optional[list[int]] = None
        self._job_base_offset = 0
        self._forbidden_spec: str = ""
        self._job_orig_total = 0
        self._job_source_name = ""
        self._job_draw_length = 0.0
        self._job_pen_hint: Optional[dict[str, Any]] = None
        self._last_checkpoint: Optional[JobCheckpoint] = None
        # 流控计数在 __init__ 即就位：connect 之前调用 progress()/load_job
        # 不会撞 AttributeError
        self._job_total = 0
        self._job_acked = 0
        self._job_lines = 0
        self._all_acked_at = 0.0     # 全部 ack 的时刻（等机械停稳用）

        # 自适应前瞻控制：压低 GRBL 规划缓冲余量，消除点击暂停时的滞后感
        self.lookahead_seconds: float = 0.25
        self.max_planner_queued: int = 4
        self._planner_capacity: int = 0
        self._est_planner_used: int = 0
        self._bf_reported_used: int = 0
        self._motion_since_status: int = 0
        self._motion_queue_end_at: float = 0.0
        # 追踪最近发出运动行的保守耗时，供 Bf 上报时按实际剩槽校准前瞻时间窗
        self._recent_motion_dts: deque[float] = deque(maxlen=256)
        # 当前作业开始时已存在于控制器规划器内的外部未知占槽数
        self._initial_unknown_slots: int = 0
        # 串口原始收发调试日志（默认关闭，可通过 WRITERSTUDIO_SERIAL_LOG 开启）
        self._serial_log_lock = threading.Lock()
        self._serial_log_path: Optional[Path] = _resolve_serial_log_env()

        self.state = State.DISCONNECTED
        self.status: Optional[grbl.MachineStatus] = None
        self.version: str = ""
        self.grbl_version: Optional[float] = None   # 1.1 / 0.9 ...
        self._last_poll = 0.0
        self._paused = False
        self._finish_announced = False
        # 作业模态与暂停断点追踪：支持自由多次暂停/继续，并从最后暂停位置精准续写
        self._tracker = _JobMotionTracker()
        self._pause_snap: Optional[_PauseSnapshot] = None
        self._resume_pending_snap: Optional[_PauseSnapshot] = None
        self._pause_lift_sent = False
        self._resume_move_needed = False
        # --- 扩展能力 ---
        self.single_step = False        # 单步模式：在途行确认后才发下一行
        self.stale_seconds = 5.0        # 状态看门狗：N 秒无状态报告 → stale 事件
        self._last_status_time = 0.0
        self._stale_emitted = False
        self._pen_cfg = None            # 抬笔暂停用的笔控配置
        self._greeting = True           # 连接后发 $I 查询固件信息
        self._job_home: Optional[tuple[float, float]] = None  # 作业书写起点
        # 能力探测：连接后发 $$ 收集固件设置，凑齐一份应答后产出 profile
        self._settings_buf: dict[float, float] = {}
        self.profile: Optional[MachineProfile] = None

    # ------------------------------------------------------------ 连接
    def connect(self, port: str, baudrate: int = 115200,
                backend: Optional[SerialBackend] = None,
                dtr: Optional[bool] = None, rts: Optional[bool] = None) -> None:
        if self._serial is not None:
            self.disconnect()
        self._set_state(State.CONNECTING)
        try:
            if backend is None:
                # write_timeout 必须设：USB 串口假死时 write 会无限阻塞，
                # 把界面线程一起卡成「未响应」
                import serial
                backend = serial.Serial(port, baudrate,
                                        timeout=0.05, write_timeout=1.0)
            apply_serial_params(backend, dtr=dtr, rts=rts)
        except Exception:
            # 打开失败（占用/权限等）：不能把状态留在「连接中」
            self._set_state(State.DISCONNECTED)
            raise
        self._serial = backend
        stop_event = threading.Event()
        self._stop = stop_event
        self._reset_flow()
        self._thread = threading.Thread(target=self._reader_loop,
                                        args=(backend, stop_event), daemon=True,
                                        name="grbl-reader")
        self._thread.start()
        self._set_state(State.IDLE)
        self._log_serial("EVT", f"connect port={port!r} baudrate={baudrate}")
        self._emit("line", f"已连接 {port} @ {baudrate}")
        if self._greeting:
            # 连接成功后即发 ``$I`` 触发固件回版本信息（Grbl x.xx）
            try:
                self.send_line(grbl.build_info_command())
            except Exception:
                pass
            # 能力探测：读全部设置（加速度/速率上限/轴数）。不回 $$ 的固件
            # 只是没有档案而已，一切功能按「未报告 = 不具备」降级
            try:
                self.query_settings()
            except Exception:
                pass

    def connect_backend(self, backend: SerialBackend) -> None:
        """直接注入后端（测试/虚拟串口用）。"""
        self.connect("", backend=backend)

    @property
    def connected(self) -> bool:
        return self._serial is not None

    @property
    def is_paused(self) -> bool:
        """当前是否处于暂停态（软件主动暂停或控制器外部保持 Hold/Door）。"""
        with self._lock:
            return self._paused or self.state is State.PAUSED

    @property
    def job_active(self) -> bool:
        """当前是否存在尚未完成的已装载作业（运行中或暂停中均为 True）。"""
        with self._lock:
            return (self._serial is not None
                    and self.state not in (State.DISCONNECTED, State.ALARM)
                    and self._job_lines > 0
                    and not self._finish_announced)

    @property
    def is_draining_pause(self) -> bool:
        """当前是否处于暂停排空阶段（暂停抬笔指令或前序缓冲尚在发出）。"""
        with self._lock:
            if not self._paused:
                return False
            has_pause_inj = any(k == _INJ_PAUSE for k, _ in self._injected)
            return has_pause_inj or bool(self._pending)

    @property
    def pause_point(self) -> Optional[tuple[int, Optional[tuple[float, float]]]]:
        """暂停时的断点信息 ``(已发作业全局行数, 最后暂停 XY 坐标)``；未暂停返回 None。"""
        with self._lock:
            if not self._paused or self._pause_snap is None:
                return None
            return (self._map_job_index_to_global(self._pause_snap.line_index),
                    self._pause_snap.xy)

    @property
    def last_checkpoint(self) -> Optional[JobCheckpoint]:
        """最近一次保存的内存断点快照。"""
        with self._lock:
            return self._last_checkpoint

    def disconnect(self) -> None:
        cp = self.build_checkpoint()
        if cp is not None:
            with self._lock:
                self._last_checkpoint = cp
            self._emit("checkpoint", cp.source_name, checkpoint=cp)
        self._stop.set()
        if self._thread is not None:
            # 可能从读线程自身调用（如 pump 写失败）：join 自己会抛 RuntimeError
            if self._thread is not threading.current_thread():
                self._thread.join(timeout=SERIAL_READER_JOIN_TIMEOUT)
            self._thread = None
        ser, self._serial = self._serial, None
        if ser is not None:
            try:
                flush = getattr(ser, "flush", None)
                if callable(flush):
                    def flush_serial() -> None:
                        try:
                            flush()
                        except Exception:
                            pass

                    flush_thread = threading.Thread(
                        target=flush_serial, daemon=True,
                        name="grbl-serial-flush",
                    )
                    flush_thread.start()
                    flush_thread.join(timeout=SERIAL_FLUSH_TIMEOUT)
            except Exception:
                pass
            try:
                def close_serial() -> None:
                    try:
                        ser.close()
                    except Exception:
                        pass

                close_thread = threading.Thread(
                    target=close_serial, daemon=True,
                    name="grbl-serial-close",
                )
                close_thread.start()
                close_thread.join(timeout=SERIAL_CLOSE_TIMEOUT)
            except Exception:
                pass
        with self._lock:
            self._paused = False
            self._pending.clear()
            self._injected.clear()
            self._finish_announced = True
            self._pause_snap = None
            self._resume_pending_snap = None
            self._pause_lift_sent = False
            self._resume_move_needed = False
        self._set_state(State.DISCONNECTED)
        self._log_serial("EVT", "disconnect")

    # ------------------------------------------------------------ 调试日志
    def set_serial_log_path(self, path: Optional[str | Path]) -> None:
        """设置或关闭串口原始收发调试日志（传 None 或空串即关闭）。"""
        resolved = Path(path).expanduser() if path else None
        with self._serial_log_lock:
            self._serial_log_path = resolved

    def _log_serial(self, direction: str, text: str) -> None:
        """将一条串口调试记录追加写入日志文件；未开启时零开销返回。"""
        with self._serial_log_lock:
            log_path = self._serial_log_path
            if log_path is None:
                return
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                now = time.time()
                ms = int((now - int(now)) * 1000)
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
                mono = time.monotonic()
                with log_path.open("a", encoding="utf-8") as fp:
                    fp.write(f"{stamp}.{ms:03d} [{mono:.3f}] {direction} {text}\n")
            except Exception:
                pass

    # ------------------------------------------------------------ 读线程
    def _reader_loop(self, ser: SerialBackend,
                     stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                if self._serial is not ser:
                    break
                n = ser.in_waiting
                if stop_event.is_set() or self._serial is not ser:
                    break
                if n:
                    data = ser.read(n)
                    if stop_event.is_set() or self._serial is not ser:
                        break
                    if data:
                        self._on_bytes(data)
                else:
                    time.sleep(0.002)
                if stop_event.is_set() or self._serial is not ser:
                    break
                self._maybe_poll()
                self._pump()
            except Exception as exc:
                if not stop_event.is_set() and self._serial is ser:
                    self._log_serial("ERR", repr(exc))
                    self._emit("line", trf("串口错误：{v0}", v0=exc))
                    # 读线程死亡后必须完整收尾（关串口、复位状态），
                    # 否则 connected 仍为 True 而链接已不可用
                    self.disconnect()
                break

    def _on_bytes(self, data: bytes) -> None:
        for byte in data:
            if byte == 10:  # b"\n"
                if self._tag_buffer:
                    # 状态串没等到 '>' 就来了换行：残片作废，回到行模式，
                    # 否则后续正常行会被继续堆进 tag 缓冲而丢失
                    self._log_serial(
                        "RX-DROP", bytes(self._tag_buffer).decode("utf-8", "replace"))
                    self._tag_buffer.clear()
                line = bytes(self._line_buffer).decode("utf-8", "replace").strip()
                self._line_buffer.clear()
                if line:
                    self._handle_line(line)
            elif byte == 62:  # b">"
                # 状态串结束
                body = bytes(self._tag_buffer) + b">"
                self._tag_buffer.clear()
                raw_status = body.decode("utf-8", "replace")
                st = grbl.parse_status(raw_status)
                if st:
                    self._log_serial("RX", raw_status)
                    self.status = st
                    self._last_status_time = time.monotonic()
                    self._stale_emitted = False
                    # 以控制器上报状态为准（外部 Hold/Alarm 可见）。
                    # 例外：
                    # 1. 软件主动暂停中：控制器排空在途缓冲报 Run、停稳报 Idle、
                    #    或暂停期间手动点动报 Jog 都不得把 PAUSED 冲回 RUNNING/IDLE
                    #    （否则界面「继续」按钮会被覆写成「暂停」，作业死锁）；
                    #    仅 ALARM 具有最高优先级，可打断暂停。
                    # 2. 作业进行中的行间瞬时 Idle 不得把 RUNNING 打回空闲。
                    name = (st.state or "").strip().lower().split(":")[0]
                    alarm_cp: Optional[JobCheckpoint] = None
                    mapped = _CONTROLLER_STATE.get(name)
                    if mapped is State.ALARM:
                        alarm_cp = self.build_checkpoint()
                    with self._lock:
                        self._motion_since_status = 0
                        if st.planner_avail is not None:
                            self._planner_capacity = max(
                                self._planner_capacity, int(st.planner_avail))
                            used = max(
                                0, self._planner_capacity - int(st.planner_avail))
                            self._bf_reported_used = used
                            self._est_planner_used = used
                            if used == 0:
                                self._motion_queue_end_at = 0.0
                                self._recent_motion_dts.clear()
                                self._initial_unknown_slots = 0
                            else:
                                # _initial_unknown_slots 仅在 load_job 时初始化；运行期收到 Bf
                                # 只允许衰减或清零，绝不从 0 凭空涨出正值（避免大槽位或续写序言误锁）
                                if self._initial_unknown_slots > 0:
                                    if len(self._recent_motion_dts) > 0 and used <= len(self._recent_motion_dts):
                                        self._initial_unknown_slots = 0
                                    else:
                                        self._initial_unknown_slots = min(self._initial_unknown_slots, used)
                                if self._initial_unknown_slots == 0 and self._recent_motion_dts:
                                    n_use = min(used, len(self._recent_motion_dts))
                                    bf_sec = sum(list(self._recent_motion_dts)[-n_use:])
                                    self._motion_queue_end_at = time.monotonic() + bf_sec
                        if name == "idle":
                            self._motion_queue_end_at = 0.0
                            self._est_planner_used = 0
                            self._bf_reported_used = 0
                            self._recent_motion_dts.clear()
                            self._initial_unknown_slots = 0
                        paused = self._paused
                        job_active = (self._job_lines > 0
                                      and not self._finish_announced)
                        if mapped is State.ALARM:
                            if alarm_cp is not None:
                                self._last_checkpoint = alarm_cp
                            self._job_total = self._job_lines
                            self._pending.clear()
                            self._injected.clear()
                            self._paused = False
                            self._pause_snap = None
                            self._resume_pending_snap = None
                            self._pause_lift_sent = False
                            self._resume_move_needed = False
                            self._pen_cfg = None
                            self._est_planner_used = 0
                            self._bf_reported_used = 0
                            self._motion_queue_end_at = 0.0
                            self._recent_motion_dts.clear()
                            self._initial_unknown_slots = 0
                    if mapped is not None:
                        if mapped is State.ALARM:
                            self._set_state(State.ALARM)
                            if alarm_cp is not None:
                                self._emit("checkpoint", alarm_cp.source_name,
                                           checkpoint=alarm_cp)
                        elif paused:
                            pass
                        elif mapped is State.IDLE and job_active:
                            pass
                        else:
                            self._set_state(mapped)
                    self._emit("status", raw_status, st)
                else:
                    self._log_serial("RX-BAD", raw_status)
            else:
                if self._tag_buffer or byte == 60:  # b"<"
                    if byte == 60:
                        self._tag_buffer.clear()
                    self._tag_buffer.append(byte)
                else:
                    self._line_buffer.append(byte)

    def _handle_line(self, line: str) -> None:
        self._log_serial("RX", line)
        kind = grbl.classify(line)
        if kind is grbl.ResponseKind.OK:
            self._on_ack()
            self._finish_probe()
            self._emit("ok", "ok")
        elif kind is grbl.ResponseKind.ERROR:
            self._emit("error", grbl.error_message(line))
            self._on_ack()
        elif kind is grbl.ResponseKind.SETTING:
            # $$ 应答体：$N=value 行收集进探测缓冲，凑齐一份（以 ok 结尾）
            # 就产出 MachineProfile。其余 $ 开头的行（如未知的 $X）落不到
            # 解析里就留在缓冲，无碍——下一条 ok 会把它们一并清掉
            try:
                parsed = grbl.parse_settings([line])
                for code, val in parsed.items():
                    self._settings_buf[float(code)] = float(val)
            except ValueError:
                pass
            self._emit("line", line)
        elif kind is grbl.ResponseKind.ALARM:
            self._emit("alarm", grbl.alarm_message(line))
            # 报警前保存断点快照，方便用户解锁后一键从断点无缝续写
            cp = self.build_checkpoint()
            with self._lock:
                if cp is not None:
                    self._last_checkpoint = cp
                self._job_total = self._job_lines
                self._pending.clear()
                self._injected.clear()
                self._paused = False
                self._pause_snap = None
                self._resume_pending_snap = None
                self._pause_lift_sent = False
                self._resume_move_needed = False
                self._pen_cfg = None
                self._est_planner_used = 0
                self._bf_reported_used = 0
                self._motion_since_status = 0
                self._motion_queue_end_at = 0.0
                self._recent_motion_dts.clear()
                self._initial_unknown_slots = 0
            self._set_state(State.ALARM)
            self._on_ack()
            if cp is not None:
                self._emit("checkpoint", cp.source_name, checkpoint=cp)
        elif kind is grbl.ResponseKind.VERSION:
            self.version = line
            self.grbl_version = grbl.parse_version(line)
            self._emit("version", line)
            self._emit("line", line)
        elif kind is grbl.ResponseKind.ESP:
            self._emit("esp", line)
            self._emit("line", line)
        else:
            self._emit("line", line)

    def _on_ack(self) -> None:
        """收到 ok：释放在途字节配额。"""
        with self._lock:
            if self._pending:
                _, is_extra = self._pending.popleft()
                if not is_extra:
                    self._job_acked += 1

    def _finish_probe(self) -> None:
        """ok 结束了一份应答：若缓冲里攒够了设置行则产出能力档案。

        ``$I`` 的应答同样以 ok 结尾但不带设置行——此时缓冲不足，直接清空，
        不会误产出。探测结果同时留在 :attr:`profile` 供同步读取。
        """
        with self._lock:
            buf = dict(self._settings_buf)
            self._settings_buf.clear()
        if len(buf) < PROBE_MIN_SETTINGS:
            return
        prof = MachineProfile.from_settings(
            buf, version=self.version, grbl_version=self.grbl_version)
        self.profile = prof
        self._emit("profile", prof.summary(), profile=prof)

    # ------------------------------------------------------------ 写/发送
    def _reset_flow(self) -> None:
        with self._lock:
            self._pending.clear()
            self._injected.clear()
            self._job_total = 0
            self._job_acked = 0
            self._job_lines = 0
            self._job_base_offset = 0
            self._job_line_map = None
            self._job_orig_total = 0
            self._job_full_lines = []
            self._job_source_name = ""
            self._job_draw_length = 0.0
            self._job_pen_hint = None
            self._finish_announced = False
            self._last_status_time = 0.0
            self._stale_emitted = False
            self._settings_buf.clear()
            self._paused = False
            self._tracker.reset()
            self._pause_snap = None
            self._resume_pending_snap = None
            self._pause_lift_sent = False
            self._resume_move_needed = False
            self._pen_cfg = None
            self._planner_capacity = 0
            self._est_planner_used = 0
            self._bf_reported_used = 0
            self._motion_since_status = 0
            self._last_poll = 0.0
            self._motion_queue_end_at = 0.0
            self._recent_motion_dts.clear()
            self._initial_unknown_slots = 0
        self._job_home = None
        self.profile = None

    def _claim_status_poll_locked(self, now: float,
                                  interval: float = STATUS_POLL_INTERVAL) -> bool:
        """在持锁状态下申请一次状态查询 `?` 配额，统一限频对齐 GRBL ≤ 5 Hz。"""
        if self._serial is None:
            return False
        if now - self._last_poll < interval:
            return False
        self._last_poll = now
        return True

    def _write_raw(self, data: bytes) -> None:
        ser = self._serial
        if ser is None:
            raise ConnectionError(tr("未连接"))
        with self._write_lock:
            ser.write(data)
        self._log_serial("TX", _format_serial_bytes(data))

    def set_forbidden_commands(self, spec: str) -> None:
        """同步机器级禁用指令黑名单，统一保护所有串口输出路径。"""
        norm = merge_forbidden_commands(str(spec or ""))
        with self._lock:
            self._forbidden_spec = norm

    def _effective_forbidden_spec(self, pen_cfg=None) -> str:
        """合并链接级与传入配置中的禁用指令黑名单。"""
        with self._lock:
            link_spec = self._forbidden_spec
        cfg_spec = (
            str(getattr(pen_cfg, "forbidden_commands", "") or "").strip()
            if pen_cfg is not None
            else ""
        )
        if link_spec and cfg_spec:
            return merge_forbidden_commands(link_spec, cfg_spec)
        return link_spec or merge_forbidden_commands(cfg_spec)

    def _emit_forbidden_blocked(self, removed: list[tuple[int, str, str]]) -> None:
        """记录并上报被禁用指令黑名单拦截的串口输出（严禁在持有 _lock 时调用）。"""
        cmds: list[str] = []
        for _, _, cmd in removed:
            if cmd not in cmds:
                cmds.append(cmd)
        msg = trf("已拦截禁用指令：{v0}（共 {v1} 行）", v0=", ".join(cmds), v1=len(removed))
        self._log_serial("BLK", msg)
        self._emit("blocked", msg)

    def _filter_lines_pure(
        self, lines: Sequence[str], pen_cfg=None
    ) -> tuple[list[str], list[tuple[int, str, str]]]:
        """纯函数版黑名单过滤（无事件副作用，可安全在持锁路径调用）。"""
        raw = [str(ln).strip() for ln in lines if str(ln).strip()]
        if not raw:
            return [], []
        spec = self._effective_forbidden_spec(pen_cfg)
        if not spec:
            return raw, []
        return filter_forbidden_lines(raw, spec)

    def _filter_tagged_pure(
        self, tagged: Sequence[tuple[str, str]], pen_cfg=None
    ) -> tuple[list[tuple[str, str]], list[tuple[int, str, str]]]:
        """纯函数版带标签行黑名单过滤（无事件副作用，可安全在持锁路径调用）。"""
        if not tagged:
            return [], []
        spec = self._effective_forbidden_spec(pen_cfg)
        if not spec:
            return list(tagged), []
        raw_cmds = [cmd for _, cmd in tagged]
        _, removed = filter_forbidden_lines(raw_cmds, spec)
        if not removed:
            return list(tagged), []
        removed_idx = {idx1 - 1 for idx1, _, _ in removed}
        kept = [item for i, item in enumerate(tagged) if i not in removed_idx]
        return kept, removed

    def _filter_lines_for_send(
        self, lines: Sequence[str], pen_cfg=None
    ) -> list[str]:
        """按当前禁用指令黑名单过滤纯文本 G-code 行列表（仅限未持锁调用）。"""
        kept, removed = self._filter_lines_pure(lines, pen_cfg)
        if removed:
            self._emit_forbidden_blocked(removed)
        return kept

    def _filter_tagged_lines(
        self, tagged: Sequence[tuple[str, str]], pen_cfg=None
    ) -> list[tuple[str, str]]:
        """按当前禁用指令黑名单过滤带来源标签的注入行序列（仅限未持锁调用）。"""
        kept, removed = self._filter_tagged_pure(tagged, pen_cfg)
        if removed:
            self._emit_forbidden_blocked(removed)
        return kept

    def _map_job_index_to_global(self, local_idx: int) -> int:
        """将当前队列相对行号精准映射回原始作业全局行号。"""
        line_map = self._job_line_map
        if line_map is None:
            return self._job_base_offset + max(0, int(local_idx))
        idx = int(local_idx)
        if idx <= 0:
            return self._job_base_offset
        if idx < len(line_map):
            return line_map[idx]
        if self._job_full_lines:
            return len(self._job_full_lines)
        return self._job_orig_total

    def send_line(self, line: str) -> bool:
        """立即发送一行（用于查询/设置类命令，不参与流控）。

        仅使用轻量 ``_write_lock`` 串行化底层 ``ser.write``，避免持 ``_lock``
        阻塞流控或与读线程产生 AB-BA 死锁。若传入含内嵌换行的字符串，按子行
        拆分并逐行执行禁令过滤。返回是否实际发出。
        """
        raw = str(line or "")
        subs = [s.strip() for s in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n") if s.strip()]
        if not subs:
            return False
        kept = self._filter_lines_for_send(subs)
        if not kept:
            return False
        sent_any = False
        for s in kept:
            data = (s + "\n").encode("ascii", "replace")
            self._write_raw(data)
            self._emit("sent", s)
            sent_any = True
        return sent_any

    def realtime(self, cmd: bytes) -> None:
        self._write_raw(cmd)

    def zero_offset_lines(self) -> list[str]:
        """清零工件坐标偏移的指令（无条件，作业/绝对移动前都注入）。

        本软件把写字起点烘焙进**绝对**坐标，要求「工件坐标 ≡ 机械坐标」。
        固件 EEPROM 里持久化的 G54 偏移、残留或手工设置的 G92 会让每个绝对
        坐标整体偏移——笔头
        跑到错误点位，而校准读的是 MPos（机械坐标，不受 G92 影响），重新
        校准也救不回来，只能表现为「画布正常、写出来整体错位」。任何绝对
        移动前都先清一次；手工 G92 对本软件的作业模型
        没有合法用途，不例外。
        """
        return [grbl.clear_work_offset_command(), grbl.clear_origin_command()]

    # -- 作业发送（带字符计数流控） -----------------------------------------
    def _estimate_line_duration(self, line: str) -> tuple[bool, float]:
        """判定是否运动行并保守估算最短耗时（秒），防止前瞻高估导致真机停顿。"""
        clean = _strip_gcode_comments(line)
        if not clean or clean.startswith("$"):
            return (False, 0.0)
        words = [(ch, float(val)) for ch, val in _GCODE_WORD_RE.findall(clean)]
        if not words:
            return (False, 0.0)
        abs_m = self._tracker.abs_mode
        scale = 1.0 if self._tracker.units_mm else 25.4
        ox = self._tracker.x or 0.0
        oy = self._tracker.y or 0.0
        oz = self._tracker.z or 0.0
        nx, ny, nz = ox, oy, oz
        motion = self._tracker.motion or "G0"
        f_val = self._tracker.last_feed
        dwell = 0.0
        has_g4 = False
        has_xy = False
        has_z = False
        for ch, val in words:
            if ch == "G":
                code = int(round(val))
                if abs(val - code) < 1e-6:
                    if code == 90:
                        abs_m = True
                    elif code == 91:
                        abs_m = False
                    elif code == 20:
                        scale = 25.4
                    elif code == 21:
                        scale = 1.0
                    elif code in (0, 1, 2, 3):
                        motion = f"G{code}"
                    elif code == 4:
                        has_g4 = True
            elif ch == "X":
                nx = val * scale if abs_m else ox + val * scale
                has_xy = True
            elif ch == "Y":
                ny = val * scale if abs_m else oy + val * scale
                has_xy = True
            elif ch == "Z":
                nz = val * scale if abs_m else oz + val * scale
                has_z = True
            elif ch == "F":
                f_val = val * scale
            elif ch == "P":
                dwell = val
        if has_g4 and dwell > 0:
            return (True, dwell)
        max_xy = float(getattr(self.profile, "max_rate_xy", 0.0) or 0.0) if self.profile else 0.0
        if has_xy:
            dist = math.hypot(nx - ox, ny - oy)
            if motion == "G0":
                feed = max(12000.0, max_xy)
                est = dist / (feed / 60.0)
            else:
                feed = f_val if f_val and f_val > 0 else 4400.0
                # 连续插补微线段不做独立起停加速惩罚，避免将 0.025mm 段高估数十倍导致饥饿停机
                est = dist / (feed / 60.0) * 0.85
            return (True, est)
        if has_z:
            dz = abs(nz - oz)
            zf = f_val if f_val and f_val > 0 else 12000.0
            return (True, dz / (zf / 60.0) if dz > 0 else 0.0)
        return (False, 0.0)

    def load_job(
        self,
        lines: list[str],
        *,
        source_name: str = "",
        draw_length: float = 0.0,
        pen_hint: Optional[dict[str, Any]] = None,
        pre_lines: Sequence[str] = (),
    ) -> int:
        """装载 G-code 作业并开始发送（过滤空行与纯注释行），返回实际入队有效行数。

        发送前注入清零指令（见 :meth:`zero_offset_lines`），避免固件里
        残留的 G54/G92 偏移让烘焙绝对坐标的作业整体错位。``pre_lines`` 为
        可选前置指令（如抬笔与回机械原点），同样进入 ``_injected`` 受流控管辖，
        避免 ``send_line`` 迟到的 ``ok`` 串台弹出作业的 ``_pending``。
        """
        cleaned = []
        for ln in lines:
            for sub in str(ln).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                s = _sanitize_job_line(sub)
                if not s:
                    continue
                cleaned.append(s)
        cleaned = self._filter_lines_for_send(cleaned)
        if not cleaned:
            self._job_lines_cache = []
            self._job_full_lines = []
            self._job_line_map = None
            self._job_base_offset = 0
            self._job_orig_total = 0
            self._job_home = None
            with self._lock:
                self._injected.clear()
                self._job_lines = 0
                self._job_total = 0
                self._job_acked = 0
                self._pending.clear()
                self._finish_announced = True
                self._paused = False
            self._set_state(State.IDLE)
            self._emit("line", tr("作业为空（或全部指令被禁用规则拦截），未发送"))
            return 0
        self._job_lines_cache = cleaned
        self._job_full_lines = list(cleaned)
        self._job_line_map = None
        self._job_base_offset = 0
        self._job_orig_total = len(cleaned)
        self._job_source_name = str(source_name or "")
        self._job_draw_length = float(draw_length or 0.0)
        self._job_pen_hint = dict(pen_hint) if pen_hint else None
        self._job_home = _first_positioning(cleaned)
        raw_init = [(_INJ_OFFSET, ln) for ln in self.zero_offset_lines()]
        for pl in pre_lines:
            for sub in str(pl).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                sp = _sanitize_job_line(sub)
                if sp:
                    raw_init.append((_INJ_OFFSET, sp))
        init_injected = self._filter_tagged_lines(raw_init)
        with self._lock:
            self._injected.clear()
            self._injected.extend(init_injected)
            self._job_lines = len(cleaned)
            self._job_total = 0
            self._job_acked = 0
            self._pending.clear()
            self._finish_announced = False
            self._all_acked_at = 0.0
            self._motion_queue_end_at = 0.0
            self._recent_motion_dts.clear()
            if (self._planner_capacity > 0 and self.status is not None
                    and self.status.planner_avail is not None):
                used = max(
                    0, self._planner_capacity - int(self.status.planner_avail))
                self._bf_reported_used = used
                self._est_planner_used = used
                self._initial_unknown_slots = used
            else:
                self._est_planner_used = 0
                self._bf_reported_used = 0
                self._initial_unknown_slots = 0
            self._motion_since_status = 0
            self._paused = False
            self._tracker.reset()
            self._pause_snap = None
            self._resume_pending_snap = None
            self._pause_lift_sent = False
            self._resume_move_needed = False
            self._pen_cfg = None
            self._last_checkpoint = None
        self._emit("checkpoint_cleared", "")
        self._emit("line", f"已装载作业：{len(cleaned)} 行")
        self._pump()
        return len(cleaned)

    def _pump(self) -> None:
        """在缓冲允许范围内发送队列中的行。

        暂停时**注入行**（抬笔、手动保序指令等）仍会按流控继续发送：
        暂停 = 停止补充作业行 + 把抬笔指令排在在途缓冲之后执行。

        「选行 → 记账」在 ``_lock`` 内完成，实际 ``_write_raw`` 经独立
        ``_write_lock`` 执行，所有 ``_emit`` / ``_set_state`` / ``disconnect``
        一律移出 ``_lock``，彻底杜绝 AB-BA 死锁与持锁回调。
        """
        if self._serial is None:
            return
        if self.state is State.ALARM:
            return
        while True:
            line: Optional[str] = None
            ask_status = False
            emit_done = False
            emit_error_msg = ""
            set_running = False
            set_idle = False
            with self._lock:
                # 注入行优先（不受暂停限制，且按顺序排队，禁止手动测试插队到暂停抬笔前）
                if self._injected:
                    if self.single_step and self._pending:
                        return
                    kind, line = self._injected[0]
                    need = len(line) + 1
                    if need > RX_BUFFER_SIZE:
                        comp = _compact_gcode_line(line)
                        if comp and len(comp) + 1 <= RX_BUFFER_SIZE:
                            line = comp
                            need = len(line) + 1
                        else:
                            self._injected.popleft()
                            emit_error_msg = trf("已跳过超过 {v0} 字节的非法指令：{v1}", v0=RX_BUFFER_SIZE, v1=line[:40])
                            line = None
                    if line is not None:
                        if self._in_flight() + need > RX_BUFFER_SIZE:
                            return
                        self._injected.popleft()
                        self._pending.append((need, True))
                        if kind == _INJ_PAUSE:
                            self._pause_lift_sent = True
                        elif kind == _INJ_RESUME_DOWN:
                            self._pause_lift_sent = False
                        elif kind == _INJ_RESUME_MOVE:
                            if not any(k == _INJ_RESUME_MOVE
                                       for k, _ in self._injected):
                                self._resume_move_needed = False
                else:
                    if self._paused or self.state is State.PAUSED:
                        return
                    if self._job_total >= self._job_lines:
                        if (not self._finish_announced
                                and self._job_lines > 0
                                and self._job_acked >= self._job_lines
                                and not self._pending
                                and self.state is not State.ALARM):
                            # ack 完 ≠ 机械停了：GRBL 收到行就回 ok，最后几笔
                            # 可能还在走。等状态离开 Run/Hold/Door/Jog/Home 再宣布完成；
                            # 必须剥离 GRBL 1.1 子状态码（如 Hold:0 / Door:1）。
                            st = self.status
                            st_base = (
                                (st.state or "").strip().lower().split(":")[0]
                                if st is not None else ""
                            )
                            if (st is None
                                    or st_base in ("run", "hold", "door", "jog", "home")):
                                now = time.monotonic()
                                if not self._all_acked_at:
                                    self._all_acked_at = now
                                if now - self._all_acked_at < 30.0:
                                    return
                            self._finish_announced = True
                            self._all_acked_at = 0.0
                            self._motion_queue_end_at = 0.0
                            self._recent_motion_dts.clear()
                            self._initial_unknown_slots = 0
                            self._est_planner_used = 0
                            self._bf_reported_used = 0
                            self._motion_since_status = 0
                            self._resume_pending_snap = None
                            self._pause_lift_sent = False
                            self._resume_move_needed = False
                            self._last_checkpoint = None
                            set_idle = True
                            emit_done = True
                        else:
                            return
                    else:
                        # 单步模式：在途行全部确认后才发下一行
                        if self.single_step and self._pending:
                            return
                        line = self._get_job_line(self._job_total)
                        if line is None:
                            return
                        is_motion, dt = self._estimate_line_duration(line)
                        now = time.monotonic()
                        if is_motion:
                            queued_sec = max(0.0, self._motion_queue_end_at - now)
                            if self._planner_capacity > 0:
                                if ((self._initial_unknown_slots > 0
                                     and self._est_planner_used >= self.max_planner_queued)
                                        or (self.lookahead_seconds > 0
                                            and queued_sec >= self.lookahead_seconds)):
                                    if self._claim_status_poll_locked(
                                            now, ACTIVE_STATUS_POLL_INTERVAL):
                                        ask_status = True
                                    line = None
                            elif self.lookahead_seconds > 0:
                                if queued_sec >= self.lookahead_seconds:
                                    return
                        if line is not None:
                            need = len(line) + 1
                            if need > RX_BUFFER_SIZE:
                                comp = _compact_gcode_line(line)
                                if comp and len(comp) + 1 <= RX_BUFFER_SIZE:
                                    line = comp
                                    need = len(line) + 1
                                else:
                                    # 超长行无法放入 128B GRBL 缓冲：告警并跳过以免永久死锁
                                    self._job_total += 1
                                    self._job_acked += 1
                                    emit_error_msg = trf(
                                        "已跳过超过 {v0} 字节的非法指令：{v1}",
                                        v0=RX_BUFFER_SIZE, v1=line[:40],
                                    )
                                    line = None
                        if line is not None:
                            if self._in_flight() + need > RX_BUFFER_SIZE:
                                return
                            if is_motion:
                                self._est_planner_used += 1
                                self._motion_since_status += 1
                                self._motion_queue_end_at = max(now, self._motion_queue_end_at) + dt
                                self._recent_motion_dts.append(dt)
                            self._pending.append((need, False))
                            self._job_total += 1
                            self._tracker.feed(line)
                            self._pause_lift_sent = False
                            self._resume_move_needed = False
                            self._resume_pending_snap = None
                            set_running = True
            if emit_done:
                if set_idle:
                    self._set_state(State.IDLE)
                self._emit("checkpoint_cleared", "")
                self._emit("line", "作业发送完成")
                self._emit("job_done", "")
                return
            if emit_error_msg:
                self._emit("error", emit_error_msg)
                continue
            if ask_status:
                try:
                    self.realtime(grbl.CMD_STATUS)
                except Exception:
                    pass
                return
            if line is None:
                return
            if set_running:
                self._set_state(State.RUNNING)
            try:
                self._write_raw((line + "\n").encode("ascii", "replace"))
            except Exception as exc:
                self._emit("line", f"发送失败：{exc}")
                self.disconnect()
                return
            self._emit("sent", line)

    def _in_flight(self) -> int:
        return sum(size for size, _ in self._pending)

    def _get_job_line(self, index: int) -> Optional[str]:
        cache = self._job_lines_cache
        if 0 <= index < len(cache):
            return cache[index]
        return None

    def load_job_lines(
        self,
        lines: list[str],
        *,
        source_name: str = "",
        draw_length: float = 0.0,
        pen_hint: Optional[dict[str, Any]] = None,
    ) -> int:
        """装载并缓存作业（推荐入口），返回实际入队有效行数。"""
        return self.load_job(
            lines,
            source_name=source_name,
            draw_length=draw_length,
            pen_hint=pen_hint,
        )

    # ------------------------------------------------------------ 控制
    def _drop_injected_kinds_locked(self, kinds: set[str]) -> list[tuple[str, str]]:
        """在持锁状态下移除指定来源标签的尚未发出注入行，并返回被移除列表。"""
        kept: deque[tuple[str, str]] = deque()
        removed: list[tuple[str, str]] = []
        for item in self._injected:
            if item[0] in kinds:
                removed.append(item)
            else:
                kept.append(item)
        self._injected = kept
        return removed

    def _effective_pen_cfg(
        self,
        pen_cfg,
        pen_hint: Optional[dict[str, Any]],
        *,
        old_cfg=None,
    ):
        """合并外部 G-code 自动推断的笔控参数（如传统 CNC Z抬>Z落），不污染面板配置。"""
        if not pen_hint or not pen_hint.get("pen_mode"):
            return pen_cfg
        cfg = (pen_cfg.clone()
               if (pen_cfg is not None and hasattr(pen_cfg, "clone"))
               else GCodeConfig())
        mode = pen_hint.get("pen_mode")
        cfg.pen_mode = mode
        if mode == PEN_Z:
            if pen_hint.get("pen_up_z") is not None:
                cfg.pen_up_z = float(pen_hint["pen_up_z"])
            if pen_hint.get("pen_down_z") is not None:
                # 若用户在暂停期间主动修改了面板 pen_down_z，保留用户的新深度
                user_tuned = (
                    pen_cfg is not None
                    and old_cfg is not None
                    and abs(float(pen_cfg.pen_down_z) - float(old_cfg.pen_down_z)) > 1e-3
                )
                if not user_tuned:
                    cfg.pen_down_z = float(pen_hint["pen_down_z"])
        elif mode == PEN_SERVO_ANGLE:
            if pen_hint.get("pen_up_s") is not None:
                cfg.pen_up_s = int(round(float(pen_hint["pen_up_s"])))
            if pen_hint.get("pen_down_s") is not None:
                val_s = int(round(float(pen_hint["pen_down_s"])))
                cfg.pen_down_s = val_s
                # 舵机模式 pen_down_lines 读取 pen_down_angle，必须同步赋值
                cfg.pen_down_angle = val_s
        return cfg

    @staticmethod
    def _wrap_mm_lines(lines: list[str], units_mm: bool) -> list[str]:
        """若作业当前处于 G20（英寸）模式，临时切 G21 执行 mm 抬落笔后再切回 G20。"""
        if units_mm or not lines:
            return list(lines)
        return ["G21", *lines, "G20"]

    def pause(self, pen_cfg=None, use_hold: bool = True) -> None:
        """暂停作业，记录精确断点位置与笔状态，供后续自由恢复继续。

        ``pen_cfg`` 传入笔控配置时，停止补充后续作业行，并在必要时把**抬笔指令**
        排到在途缓冲之后执行——笔尖离开纸面，避免暂停期间墨水洇纸；
        否则仅发送实时进给保持 ``!``。

        空闲/未连接时是**误操作**：直接忽略（否则继续时会把落笔指令
        注入一台没在写字的机器，激光模式等于点亮光束且状态卡在运行中）。
        """
        used_hold = False
        need_pump = False
        cp: Optional[JobCheckpoint] = None
        blocked_removed: list[tuple[int, str, str]] = []
        lift_blocked_cmds: list[str] = []
        with self._lock:
            if self._serial is None or self._paused:
                return
            job_active = (self._job_lines > 0 and not self._finish_announced)
            if self.state is not State.RUNNING and not (
                    job_active and self.state is not State.ALARM):
                return
            self._paused = True
            self._all_acked_at = 0.0

            # 极速 resume -> pause：先撤销尚未发出的旧恢复指令，避免落笔滞后发出
            self._drop_injected_kinds_locked(
                {_INJ_RESUME_MOVE, _INJ_RESUME_DOWN, _INJ_RESUME_MODAL}
            )
            prev_snap = self._resume_pending_snap
            re_paused_before_job = (
                prev_snap is not None
                and self._job_total == prev_snap.line_index
            )
            self._resume_pending_snap = None

            cfg_copy = (pen_cfg.clone()
                        if (pen_cfg is not None and hasattr(pen_cfg, "clone"))
                        else pen_cfg)
            eff_cfg = self._effective_pen_cfg(pen_cfg, self._job_pen_hint)

            if re_paused_before_job and prev_snap is not None:
                # 刚恢复但一行新作业还没发出就再次暂停：完整保留原始断点与笔状态
                snap_xy = prev_snap.xy
                snap_z = prev_snap.z
                snap_abs = prev_snap.abs_mode
                snap_units = prev_snap.units_mm
                snap_motion = prev_snap.motion
                snap_feed = prev_snap.feed
                snap_spindle_s = prev_snap.spindle_s
                pen_down = prev_snap.pen_down
                moved_flag = bool(self._resume_move_needed)
                if eff_cfg is not None:
                    self._pen_cfg = cfg_copy
                    # 若上次恢复已经把笔落回纸上（或笔未抬起），再次注入抬笔
                    if not self._pause_lift_sent and pen_down:
                        raw_up = self._wrap_mm_lines(eff_cfg.pen_up_lines(), snap_units)
                        pause_lines, rem_up = self._filter_lines_pure(
                            raw_up, eff_cfg or pen_cfg
                        )
                        if rem_up:
                            blocked_removed.extend(rem_up)
                        # 检查有效抬笔/关光指令（排除 G4/G20/G21）是否被拦截，防只剩 G4 误判安全
                        raw_eff_up = [ln for ln in raw_up if is_effective_pen_lift_line(ln)]
                        kept_eff_up = [ln for ln in pause_lines if is_effective_pen_lift_line(ln)]
                        if raw_eff_up and not kept_eff_up:
                            for _, _, cmd in rem_up:
                                if cmd not in lift_blocked_cmds:
                                    lift_blocked_cmds.append(cmd)
                            # 抬笔被拦截时无论 use_hold 为何值都必须兜底发实时进给保持 '!'
                            used_hold = True
                        else:
                            for ln in pause_lines:
                                self._injected.append((_INJ_PAUSE, ln))
                            if pause_lines:
                                need_pump = True
                    else:
                        need_pump = True
                elif use_hold:
                    used_hold = True
            else:
                sent_lines = self._job_lines_cache[:self._job_total]
                snap_xy = self._tracker.xy
                snap_z = self._tracker.z
                snap_abs = self._tracker.abs_mode
                snap_units = self._tracker.units_mm
                snap_motion = self._tracker.motion
                snap_feed = self._tracker.draw_feed or self._tracker.last_feed
                snap_spindle_s = self._tracker.spindle_s
                explicit_pen = (
                    self._tracker.pen_state(
                        pen_cfg, sent_lines, pen_hint=self._job_pen_hint)
                    if (pen_cfg is not None or self._job_pen_hint is not None)
                    else None
                )
                pen_down = (
                    self._tracker.is_pen_down(
                        pen_cfg, sent_lines, pen_hint=self._job_pen_hint)
                    if (pen_cfg is not None or self._job_pen_hint is not None)
                    else False
                )
                moved_flag = False
                self._pause_lift_sent = False
                self._resume_move_needed = False
                if eff_cfg is not None:
                    self._pen_cfg = cfg_copy
                    # 除非已明确处于抬笔状态（如刚抬笔或在空程 G0 处），一律抬笔确保安全
                    if explicit_pen is not False:
                        raw_up = self._wrap_mm_lines(eff_cfg.pen_up_lines(), snap_units)
                        pause_lines, rem_up = self._filter_lines_pure(
                            raw_up, eff_cfg or pen_cfg
                        )
                        if rem_up:
                            blocked_removed.extend(rem_up)
                        raw_eff_up = [ln for ln in raw_up if is_effective_pen_lift_line(ln)]
                        kept_eff_up = [ln for ln in pause_lines if is_effective_pen_lift_line(ln)]
                        if raw_eff_up and not kept_eff_up:
                            for _, _, cmd in rem_up:
                                if cmd not in lift_blocked_cmds:
                                    lift_blocked_cmds.append(cmd)
                            # 抬笔被拦截时无论 use_hold 为何值都必须兜底发实时进给保持 '!'
                            used_hold = True
                        else:
                            for ln in pause_lines:
                                self._injected.append((_INJ_PAUSE, ln))
                            if pause_lines:
                                need_pump = True
                    else:
                        need_pump = True
                elif use_hold:
                    used_hold = True

            self._pause_snap = _PauseSnapshot(
                line_index=self._job_total,
                xy=snap_xy,
                z=snap_z,
                abs_mode=snap_abs,
                pen_down=pen_down,
                feed=snap_feed,
                pen_cfg=cfg_copy,
                used_hold=used_hold,
                motion=snap_motion,
                units_mm=snap_units,
                spindle_s=snap_spindle_s,
                moved_while_paused=moved_flag,
            )
            cp = self._build_checkpoint_from_snap_locked(self._pause_snap)
            if cp is not None:
                self._last_checkpoint = cp
        if need_pump:
            self._pump()
        elif used_hold:
            self.realtime(grbl.CMD_HOLD)
        self._set_state(State.PAUSED)
        if blocked_removed:
            self._emit_forbidden_blocked(blocked_removed)
        if lift_blocked_cmds:
            self._emit(
                "error",
                trf(
                    "警告：抬笔/关光指令被禁用规则拦截（{v0}），请检查禁用指令并手动确认笔位或激光状态",
                    v0=", ".join(lift_blocked_cmds),
                ),
            )
        if cp is not None:
            self._emit("checkpoint", cp.source_name, checkpoint=cp)

    def hold_now(self) -> None:
        """极端超长线段排空时立即向控制器发送实时进给保持 ``!``。"""
        with self._lock:
            if self._serial is None or not self._paused:
                return
            if self._pause_snap is not None:
                self._pause_snap.used_hold = True
        self.realtime(grbl.CMD_HOLD)

    def _build_checkpoint_from_snap_locked(
        self, snap: _PauseSnapshot
    ) -> Optional[JobCheckpoint]:
        if self._job_total >= self._job_lines and self._job_lines <= 0:
            return None
        full = self._job_full_lines or self._job_lines_cache
        global_idx = self._map_job_index_to_global(snap.line_index)
        total = self._job_orig_total or len(full)
        if not full or global_idx >= total:
            return None
        return JobCheckpoint(
            source_name=self._job_source_name,
            lines=list(full),
            next_index=global_idx,
            total_lines=total,
            xy=snap.xy,
            z=snap.z,
            abs_mode=snap.abs_mode,
            units_mm=snap.units_mm,
            pen_down=snap.pen_down,
            motion=snap.motion,
            feed=snap.feed,
            draw_length=self._job_draw_length,
            pen_hint=dict(self._job_pen_hint) if self._job_pen_hint else None,
            orig_pen_down_z=(
                float(snap.pen_cfg.pen_down_z)
                if (snap.pen_cfg is not None
                    and getattr(snap.pen_cfg, "pen_mode", None) == PEN_Z)
                else None
            ),
            spindle_s=snap.spindle_s,
            saved_at=time.time(),
        )

    def build_checkpoint(self, pen_cfg=None) -> Optional[JobCheckpoint]:
        """构造当前作业的断点快照（可用于暂停持久化或意外中断后续写）。"""
        with self._lock:
            if self._finish_announced or self._job_lines <= 0:
                return None
            if self._pause_snap is not None:
                return self._build_checkpoint_from_snap_locked(self._pause_snap)
            idx = min(self._job_acked, self._job_lines)
            full = self._job_full_lines or self._job_lines_cache
            global_idx = self._map_job_index_to_global(idx)
            total = self._job_orig_total or len(full)
            if not full or global_idx >= total:
                return None
            tr_replay = _JobMotionTracker()
            for ln in full[:global_idx]:
                tr_replay.feed(ln)
            cfg = pen_cfg if pen_cfg is not None else self._pen_cfg
            sent_slice = full[:global_idx]
            pen_down = (
                tr_replay.is_pen_down(
                    cfg, sent_slice, pen_hint=self._job_pen_hint)
                if (cfg is not None or self._job_pen_hint is not None)
                else (tr_replay.last_xy_motion in ("G1", "G2", "G3"))
            )
            return JobCheckpoint(
                source_name=self._job_source_name,
                lines=list(full),
                next_index=global_idx,
                total_lines=total,
                xy=tr_replay.xy,
                z=tr_replay.z,
                abs_mode=tr_replay.abs_mode,
                units_mm=tr_replay.units_mm,
                pen_down=pen_down,
                motion=tr_replay.motion,
                feed=tr_replay.draw_feed or tr_replay.last_feed,
                draw_length=self._job_draw_length,
                pen_hint=dict(self._job_pen_hint) if self._job_pen_hint else None,
                orig_pen_down_z=(
                    float(cfg.pen_down_z)
                    if (cfg is not None
                        and getattr(cfg, "pen_mode", None) == PEN_Z)
                    else None
                ),
                spindle_s=tr_replay.spindle_s,
                saved_at=time.time(),
            )

    def resume(self, pen_cfg=None) -> None:
        """恢复作业：从最后暂停的位置与笔状态无缝继续。

        * 若暂停期间手动移动过笔头（Jog/Goto/Home），自动先确保抬笔、清偏移、
          快速精准移回最后暂停坐标；
        * 仅当暂停前笔处于落笔态时才落笔（精确还原斜坡 Z 高度，也支持暂停期间
          微调落笔深度）；空程暂停绝不误落笔划纸；
        * 若 Z 抬落笔改写了模态进给率 ``F`` 且下一行未显式带 ``F``，自动恢复原速度。
        """
        if self._serial is None:
            return
        blocked_removed: list[tuple[int, str, str]] = []
        with self._lock:
            if not self._paused:
                # 外部保持（Hold/Door）：软件没主动暂停过，仍允许发 ~ 恢复运行
                name = ""
                if self.status is not None:
                    name = (self.status.state or "").strip().lower().split(":")[0]
                if name in ("hold", "door"):
                    self.realtime(grbl.CMD_RESUME)
                return

            snap = self._pause_snap
            self._pause_snap = None
            raw_cfg = (pen_cfg if pen_cfg is not None
                       else (self._pen_cfg or (snap.pen_cfg if snap else None)))
            eff_cfg = self._effective_pen_cfg(
                raw_cfg,
                self._job_pen_hint,
                old_cfg=(snap.pen_cfg if snap else None),
            )
            self._pen_cfg = None

            # 清理尚未发出的暂停抬笔行
            removed_pause = self._drop_injected_kinds_locked({_INJ_PAUSE})
            has_remaining = (self._job_total < self._job_lines)

            # 情况 1：刚点暂停、抬笔一行都未发出且未移动笔头 → 直接无痕取消暂停
            no_lift_and_still = (
                bool(removed_pause)
                and not self._pause_lift_sent
                and (snap is None or not snap.moved_while_paused)
            )

            resume_items: list[tuple[str, str]] = []
            if not no_lift_and_still and eff_cfg is not None and snap is not None and has_remaining:
                moved = snap.moved_while_paused
                # 1) 暂停期间挪动过笔头：确保抬笔 → 清偏移 → 精准回到最后暂停的 XY
                if moved:
                    for ln in self._wrap_mm_lines(eff_cfg.pen_up_lines(), snap.units_mm):
                        resume_items.append((_INJ_RESUME_MOVE, ln))
                    if snap.xy is not None:
                        for ln in self.zero_offset_lines():
                            resume_items.append((_INJ_RESUME_MOVE, ln))
                        resume_items.append(
                            (_INJ_RESUME_MOVE,
                             f"G90 G0 {eff_cfg.fmt_xy(snap.xy[0], snap.xy[1])}")
                        )
                    self._resume_move_needed = True

                # 2) 仅在暂停前笔处于落笔态时才落笔（空程暂停绝不误落笔划纸）
                need_pen_down = snap.pen_down and (self._pause_lift_sent or moved)
                if need_pen_down:
                    to_z: Optional[float] = None
                    if (getattr(eff_cfg, "pen_mode", None) == PEN_Z
                            and snap.z is not None):
                        snap_z_mm = snap.z if snap.units_mm else snap.z * 25.4
                        old_cfg = self._effective_pen_cfg(
                            snap.pen_cfg, self._job_pen_hint)
                        # 若暂停在入/收笔斜坡过渡高度，精准落回该高度；
                        # 若暂停在满压深度，使用当前配置的 pen_down_z（支持暂停中微调压深）
                        if (old_cfg is not None
                                and getattr(old_cfg, "pen_mode", None) == PEN_Z
                                and abs(snap_z_mm - float(old_cfg.pen_down_z)) > 1e-3):
                            to_z = snap_z_mm
                    # 激光/主轴外部 G-code 恢复时保留原 S 功率，避免误用默认满功率灼烧
                    down_cfg = eff_cfg
                    if (getattr(eff_cfg, "pen_mode", None) in (PEN_M3M5, PEN_LASER)
                            and snap.spindle_s is not None
                            and snap.spindle_s > 0
                            and self._job_pen_hint is not None):
                        down_cfg = eff_cfg.clone()
                        if down_cfg.pen_mode == PEN_LASER:
                            down_cfg.laser_power = int(round(snap.spindle_s))
                        else:
                            down_cfg.pen_down_s = int(round(snap.spindle_s))
                    for ln in self._wrap_mm_lines(
                            down_cfg.pen_down_lines(to_z=to_z), snap.units_mm):
                        resume_items.append((_INJ_RESUME_DOWN, ln))

                # 3) 恢复坐标模式（若原作业是 G91 且回位用了 G90）
                if moved and snap.xy is not None and not snap.abs_mode:
                    resume_items.append((_INJ_RESUME_MODAL, "G91"))

                # 4) 恢复被抬落笔/回位覆盖的模态运动码（G0/G1/G2/G3）与进给速度 F
                next_line = self._get_job_line(self._job_total)
                changed_motion = (
                    (moved and snap.xy is not None)
                    or self._pause_lift_sent
                    or need_pen_down
                )
                need_motion_restore = (
                    bool(next_line)
                    and changed_motion
                    and snap.motion in ("G0", "G1", "G2", "G3")
                    and not _line_has_word(next_line, "G")
                    and (_line_has_word(next_line, "X") or _line_has_word(next_line, "Y"))
                )
                need_feed_restore = (
                    getattr(eff_cfg, "pen_mode", None) == PEN_Z
                    and snap.feed is not None and snap.feed > 0
                    and (not snap.units_mm or abs(snap.feed - float(eff_cfg.pen_z_feed)) > 1e-3)
                    and (self._pause_lift_sent or need_pen_down or moved)
                    and bool(next_line)
                    and not _line_has_word(next_line, "F")
                )
                feed_fmt = eff_cfg._ff(snap.feed) if snap.feed is not None else ""
                if need_motion_restore and need_feed_restore:
                    resume_items.append(
                        (_INJ_RESUME_MODAL, f"{snap.motion} F{feed_fmt}")
                    )
                elif need_motion_restore:
                    resume_items.append((_INJ_RESUME_MODAL, snap.motion))
                elif need_feed_restore:
                    resume_items.append(
                        (_INJ_RESUME_MODAL, f"F{feed_fmt}")
                    )

            resume_items, rem_resume = self._filter_tagged_pure(
                resume_items, eff_cfg or raw_cfg
            )
            if rem_resume:
                blocked_removed.extend(rem_resume)
            if resume_items:
                self._injected.extend(resume_items)
                self._resume_pending_snap = snap
            else:
                self._resume_pending_snap = None
                if not has_remaining:
                    self._pause_lift_sent = False
                    self._resume_move_needed = False

            self._motion_queue_end_at = 0.0
            self._recent_motion_dts.clear()
            self._initial_unknown_slots = 0
            self._est_planner_used = 0
            self._bf_reported_used = 0
            self._motion_since_status = 0
            self._paused = False

        if blocked_removed:
            self._emit_forbidden_blocked(blocked_removed)
        self.realtime(grbl.CMD_RESUME)
        self._set_state(State.RUNNING)
        self._pump()

    def resume_from_checkpoint(self, cp: JobCheckpoint, pen_cfg=None) -> int:
        """从已保存的断点快照恢复作业（即使经历过中止、断电重连或重启软件）。

        返回实际入队的剩余有效指令行数；无剩余指令或全部被禁用规则拦截时返回 ``0``。
        """
        if self._serial is None:
            raise ConnectionError(tr("未连接"))
        if not cp.has_remaining:
            return 0
        full = list(cp.lines)
        start_idx = int(cp.next_index)
        raw_rem = full[start_idx:]
        if not raw_rem:
            return 0
        # 断点续写同样遵守当前机器级禁用指令黑名单，并保留过滤后行到原始 full 的精确索引映射
        forbidden_spec = self._effective_forbidden_spec(pen_cfg)
        if forbidden_spec:
            rem, removed = filter_forbidden_lines(raw_rem, forbidden_spec)
            if removed:
                self._emit_forbidden_blocked(removed)
            if not rem:
                self._emit("line", tr("断点剩余指令已全部被禁用规则拦截，无需续写"))
                return 0
            removed_rel = {idx1 - 1 for idx1, _, _ in removed}
            line_map: Optional[list[int]] = [
                start_idx + i for i in range(len(raw_rem)) if i not in removed_rel
            ]
        else:
            rem = list(raw_rem)
            line_map = None

        raw_cfg = pen_cfg
        eff_cfg = self._effective_pen_cfg(raw_cfg, cp.pen_hint)
        tr_replay = _JobMotionTracker()
        for ln in full[:start_idx]:
            tr_replay.feed(ln)

        # 构建绝对安全的恢复序言：
        # 先在 mm 下完成清偏移与抬笔 → 回到断点所属单位定位 XY → 再安全落笔 → 恢复 G91/运动码/F
        prologue: list[tuple[str, str]] = [
            (_INJ_RESUME_MODAL, "G21"),
            (_INJ_RESUME_MODAL, "G90"),
        ]
        for ln in self.zero_offset_lines():
            prologue.append((_INJ_OFFSET, ln))
        if eff_cfg is not None:
            raw_up = list(eff_cfg.pen_up_lines())
            kept_up = self._filter_lines_for_send(raw_up, eff_cfg)
            raw_eff_up = [ln for ln in raw_up if is_effective_pen_lift_line(ln)]
            kept_eff_up = [ln for ln in kept_up if is_effective_pen_lift_line(ln)]
            if raw_eff_up and not kept_eff_up:
                self._emit(
                    "error",
                    tr("警告：续写前抬笔指令被禁用规则拦截，已取消续写定位移动以免拖笔划纸"),
                )
                return 0
            for ln in kept_up:
                prologue.append((_INJ_RESUME_MOVE, ln))
        if not cp.units_mm:
            prologue.append((_INJ_RESUME_MOVE, "G20"))
        if cp.xy is not None:
            if eff_cfg is not None:
                xy_cmd = f"G90 G0 {eff_cfg.fmt_xy(cp.xy[0], cp.xy[1])}"
            else:
                xy_cmd = f"G90 G0 X{cp.xy[0]:.3f} Y{cp.xy[1]:.3f}"
            prologue.append((_INJ_RESUME_MOVE, xy_cmd))
        if cp.pen_down and eff_cfg is not None:
            to_z: Optional[float] = None
            if (getattr(eff_cfg, "pen_mode", None) == PEN_Z
                    and cp.z is not None
                    and cp.orig_pen_down_z is not None):
                cp_z_mm = cp.z if cp.units_mm else cp.z * 25.4
                # 仅当断点确实停在斜坡过渡深度（非满压）时保留原 Z；否则采用当前面板标定的 pen_down_z
                if abs(cp_z_mm - float(cp.orig_pen_down_z)) > 1e-3:
                    to_z = cp_z_mm
            down_cfg = eff_cfg
            if (getattr(eff_cfg, "pen_mode", None) in (PEN_M3M5, PEN_LASER)
                    and cp.spindle_s is not None
                    and cp.spindle_s > 0
                    and cp.pen_hint is not None):
                down_cfg = eff_cfg.clone()
                if down_cfg.pen_mode == PEN_LASER:
                    down_cfg.laser_power = int(round(cp.spindle_s))
                else:
                    down_cfg.pen_down_s = int(round(cp.spindle_s))
            for ln in self._wrap_mm_lines(
                    down_cfg.pen_down_lines(to_z=to_z), cp.units_mm):
                prologue.append((_INJ_RESUME_DOWN, ln))
        if not cp.abs_mode:
            prologue.append((_INJ_RESUME_MODAL, "G91"))

        next_line = rem[0]
        need_motion = (
            cp.motion in ("G0", "G1", "G2", "G3")
            and not _line_has_word(next_line, "G")
            and (_line_has_word(next_line, "X") or _line_has_word(next_line, "Y"))
        )
        need_feed = (
            cp.feed is not None and cp.feed > 0
            and not _line_has_word(next_line, "F")
        )
        feed_str = (
            eff_cfg._ff(cp.feed)
            if (eff_cfg is not None and hasattr(eff_cfg, "_ff") and cp.feed is not None)
            else (f"{cp.feed:g}" if cp.feed is not None else "")
        )
        if need_motion and need_feed:
            prologue.append((_INJ_RESUME_MODAL, f"{cp.motion} F{feed_str}"))
        elif need_motion:
            prologue.append((_INJ_RESUME_MODAL, cp.motion))
        elif need_feed:
            prologue.append((_INJ_RESUME_MODAL, f"F{feed_str}"))

        prologue = self._filter_tagged_lines(prologue, eff_cfg or raw_cfg)
        self._job_lines_cache = rem
        self._job_full_lines = full
        self._job_line_map = line_map
        self._job_base_offset = start_idx
        self._job_orig_total = cp.total_lines or len(full)
        self._job_source_name = cp.source_name
        self._job_draw_length = cp.draw_length
        self._job_pen_hint = dict(cp.pen_hint) if cp.pen_hint else None
        self._job_home = _first_positioning(full)

        with self._lock:
            self._injected.clear()
            self._injected.extend(prologue)
            self._job_lines = len(rem)
            self._job_total = 0
            self._job_acked = 0
            self._pending.clear()
            self._finish_announced = False
            self._all_acked_at = 0.0
            self._motion_queue_end_at = 0.0
            self._recent_motion_dts.clear()
            self._initial_unknown_slots = 0
            self._est_planner_used = 0
            self._bf_reported_used = 0
            self._motion_since_status = 0
            self._paused = False
            self._tracker = tr_replay
            self._pause_snap = None
            self._resume_pending_snap = None
            self._pause_lift_sent = False
            self._resume_move_needed = False
            self._pen_cfg = (raw_cfg.clone()
                             if (raw_cfg is not None and hasattr(raw_cfg, "clone"))
                             else raw_cfg)
            self._last_checkpoint = cp
        self._emit("line", f"从断点续写：第 {start_idx}/{self._job_orig_total} 行")
        self._set_state(State.RUNNING)
        self._pump()
        return len(rem)

    def abort(self, pen_cfg=None, return_start: bool = False,
              feed: float = 3000.0) -> None:
        """中止作业：软复位清空控制器缓冲，再抬笔（可选回起点）。

        先发实时软复位 ``\\x18`` 清空缓冲与动作，
        再补抬笔；``return_start`` 为 True 时回到**本次作业的书写起点**。
        """
        cp = self.build_checkpoint(pen_cfg=pen_cfg)
        eff_cfg = self._effective_pen_cfg(pen_cfg, self._job_pen_hint)
        with self._lock:
            if cp is not None:
                self._last_checkpoint = cp
            self._job_total = self._job_lines  # 丢弃剩余
            self._finish_announced = True
            self._pending.clear()
            self._injected.clear()
            self._paused = False
            self._pause_snap = None
            self._resume_pending_snap = None
            self._pause_lift_sent = False
            self._resume_move_needed = False
            self._est_planner_used = 0
            self._bf_reported_used = 0
            self._motion_since_status = 0
            self._motion_queue_end_at = 0.0
            self._recent_motion_dts.clear()
            self._initial_unknown_slots = 0
            self._tracker.reset()
            self._pen_cfg = None
        self.realtime(grbl.CMD_SOFT_RESET)
        self._set_state(State.IDLE)
        lift_blocked = False
        if eff_cfg is not None:
            raw_up = list(eff_cfg.pen_up_lines())
            kept_up = self._filter_lines_for_send(raw_up, eff_cfg)
            raw_eff_up = [ln for ln in raw_up if is_effective_pen_lift_line(ln)]
            kept_eff_up = [ln for ln in kept_up if is_effective_pen_lift_line(ln)]
            if raw_eff_up and not kept_eff_up:
                lift_blocked = True
                self._emit(
                    "error",
                    tr("警告：中止后抬笔指令被禁用规则拦截，已取消回起点移动以免拖笔划纸"),
                )
            else:
                for ln in kept_up:
                    self.send_line(ln)
        if return_start and not lift_blocked:
            # 软复位已从 EEPROM 还原 G54/G92，回起点（绝对坐标）前须再清一次
            hx, hy = self._job_home or (0.0, 0.0)
            cmds = self._filter_lines_for_send(
                [*self.zero_offset_lines(), grbl.return_to_start_command(feed, hx, hy)],
                eff_cfg or pen_cfg,
            )
            for ln in cmds:
                self.send_line(ln)
        self._job_home = None
        if cp is not None:
            self._emit("checkpoint", cp.source_name, checkpoint=cp)
        self._emit("line", "已中止")

    def finish(self, pen_cfg=None, return_start: bool = False,
               sleep_after: bool = False, feed: float = 3000.0) -> None:
        """作业完成后收尾：抬笔 → 回起点 → （可选）休眠。

        对应「完成后自动回零」「完成后自动休眠」开关。
        """
        if pen_cfg is not None:
            for ln in self._filter_lines_for_send(pen_cfg.pen_up_lines(), pen_cfg):
                self.send_line(ln)
        if return_start:
            hx, hy = self._job_home or (0.0, 0.0)
            cmds = self._filter_lines_for_send(
                [*self.zero_offset_lines(), grbl.return_to_start_command(feed, hx, hy)],
                pen_cfg,
            )
            for ln in cmds:
                self.send_line(ln)
        if sleep_after:
            # 给回起点动作留出执行时间后再休眠
            for ln in self._filter_lines_for_send([grbl.sleep_command()], pen_cfg):
                self.send_line(ln)
        self._job_home = None
        self._emit("job_done", "")

    def stop_jog(self) -> None:
        """取消进行中的 Jog（实时 ``0x85``）。"""
        self.realtime(grbl.CMD_JOG_CANCEL)

    def request_status(self) -> None:
        with self._lock:
            self._last_poll = time.monotonic()
        self.realtime(grbl.CMD_STATUS)

    def _mark_moved_while_paused(self) -> None:
        """暂停期间发生手动移动/笔控操作时标记：恢复继续前自动抬笔回最后暂停点。"""
        with self._lock:
            if self._paused and self._pause_snap is not None:
                self._pause_snap.moved_while_paused = True

    def _send_or_queue_manual(
        self, lines: list[str], pen_cfg=None
    ) -> list[str]:
        """发送手动操作指令；若暂停排空尚未结束则排入注入队列，禁止插队到抬笔之前。"""
        filtered = self._filter_lines_for_send(lines, pen_cfg)
        if not filtered:
            return []
        need_pump = False
        with self._lock:
            if self._paused and (self._injected or self._pending):
                for ln in filtered:
                    self._injected.append((_INJ_MANUAL, ln))
                need_pump = True
        if need_pump:
            self._pump()
            return filtered
        for ln in filtered:
            self.send_line(ln)
        return filtered

    def jog(self, dx: float = 0.0, dy: float = 0.0, feed: float = 1000.0) -> None:
        # 版本感知：grbl <1.1 不支持 $J=
        self._mark_moved_while_paused()
        cmd = grbl.jog_command(dx, dy, feed=feed, grbl_version=self.grbl_version)
        self._send_or_queue_manual([cmd])

    def goto(self, x: float, y: float, feed: float = 3000.0) -> None:
        """抬笔快速定位到绝对坐标（G90 G0）。

        发送前先清固件里的工件偏移：绝对坐标只有在「工件坐标 ≡ 机械坐标」
        时才等于用户设定的机器点位，否则会整体偏移到错误位置。
        """
        self._mark_moved_while_paused()
        cmds = list(self.zero_offset_lines())
        cmds.append(grbl.goto_command(x, y, feed=feed))
        self._send_or_queue_manual(cmds)

    def pen_down(self, pen_cfg, to_z: Optional[float] = None) -> list[str]:
        """执行单次落笔测试（排空期自动保序），返回实际发出的指令行。"""
        self._mark_moved_while_paused()
        lines = list(pen_cfg.pen_test_down_lines(to_z=to_z))
        return self._send_or_queue_manual(lines, pen_cfg=pen_cfg)

    def pen_up(self, pen_cfg) -> list[str]:
        """执行单次抬笔（排空期自动保序），返回实际发出的指令行。"""
        lines = list(pen_cfg.pen_test_up_lines())
        return self._send_or_queue_manual(lines, pen_cfg=pen_cfg)

    def home(self) -> None:
        self._mark_moved_while_paused()
        self.send_line(grbl.home_command())

    def unlock(self) -> None:
        if not self.send_line(grbl.unlock_command()):
            return
        if self.state is State.ALARM:
            with self._lock:
                if self._job_total >= self._job_lines:
                    self._finish_announced = True
            self._set_state(State.IDLE)

    def set_origin(self, axes: str = "XY") -> None:
        """手工设工件零点（``G92 X0 Y0``）。

        仅用于互操作/调试：本软件的作业烘焙绝对坐标且发送前**无条件**清
        工件偏移（:meth:`zero_offset_lines`），手工零点不影响书写。
        """
        self.send_line(grbl.set_origin_command(axes))

    def set_start_point(self, offset_x: float = 0.0, offset_y: float = 0.0) -> None:
        """设置写字起点：``G92 X<ox> Y<oy> Z0``。

        同 :meth:`set_origin`：协议入口保留，作业发送前一律清掉。
        """
        self.send_line(grbl.set_origin_offset_command(offset_x, offset_y))

    def sleep_now(self) -> None:
        self.send_line(grbl.sleep_command())

    def query_settings(self) -> None:
        self.send_line(grbl.CMD_SETTINGS)

    def query_info(self) -> None:
        self.send_line(grbl.CMD_BUILD_INFO)

    def _maybe_poll(self) -> None:
        now = time.monotonic()
        with self._lock:
            active_poll = (
                self.state is State.RUNNING
                or (self._paused and (bool(self._pending) or any(
                    k == _INJ_PAUSE for k, _ in self._injected)))
            )
            interval = (ACTIVE_STATUS_POLL_INTERVAL if active_poll
                        else STATUS_POLL_INTERVAL)
            should_poll = self._claim_status_poll_locked(now, interval)
        if should_poll:
            try:
                self.realtime(grbl.CMD_STATUS)
            except Exception:
                pass
        # 状态看门狗：连续 N 次轮询无响应则报 stale：
        # 这里仅发事件，由界面决定提示/重连。
        if (self._serial is not None and self._last_status_time > 0
                and now - self._last_status_time >= self.stale_seconds
                and not self._stale_emitted):
            self._stale_emitted = True
            msg = f"{self.stale_seconds:g} 秒未收到状态报告"
            self._log_serial("EVT", f"stale {msg}")
            self._emit("stale", msg)

    # ------------------------------------------------------------ 事件
    def _set_state(self, st: State) -> None:
        if st is not self.state:
            self.state = st
            self._emit("state", st.value)

    def _emit(self, kind: str, text: str = "",
              status: Optional[grbl.MachineStatus] = None,
              profile: Optional[MachineProfile] = None,
              checkpoint: Optional[JobCheckpoint] = None) -> None:
        try:
            self._on_event(LinkEvent(kind=kind, text=text, status=status,
                                     profile=profile, checkpoint=checkpoint))
        except Exception:
            pass

    def set_event_handler(self, handler: Callable[[LinkEvent], None]) -> None:
        self._on_event = handler

    # -- 进度 -----------------------------------------------------------
    def progress(self) -> tuple[int, int]:
        with self._lock:
            total = self._job_orig_total or self._job_lines
            return (self._map_job_index_to_global(self._job_acked), total)

    def in_flight_bytes(self) -> int:
        with self._lock:
            return self._in_flight()


# ---------------------------------------------------------------------------
# 测试用假串口：模拟 GRBL 行为
# ---------------------------------------------------------------------------
def _first_positioning(lines: list[str]) -> Optional[tuple[float, float]]:
    """取作业里第一条 ``G0 X.. Y..`` 定位行作为书写起点（供中止后回归）。"""
    for ln in lines:
        words = ln.split()
        if not words or words[0] not in ("G0", "G00"):
            continue
        x = y = None
        for w in words[1:]:
            if w[:1] == "X" and x is None:
                try:
                    x = float(w[1:])
                except ValueError:
                    pass
            elif w[:1] == "Y" and y is None:
                try:
                    y = float(w[1:])
                except ValueError:
                    pass
        if x is not None and y is not None:
            return (x, y)
    return None


class FakeSerial:
    """内存串口，模拟 GRBL：每行命令回 ``ok``，``?`` 回状态串。

    * ``responses``：按行内容注入自定义响应（如 ``{"G1 ...": "error:9"}``）
    * ``out_lines``：记录已写入的完整行
    * :meth:`feed` 注入下行数据
    """

    def __init__(self, responses: Optional[dict[str, str]] = None,
                 initial_pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
                 simulate_full: bool = False) -> None:
        self.responses = responses or {}
        self.out_lines: list[str] = []
        self._in = bytearray()
        self.pos = list(initial_pos)
        self.state = "Idle"
        self.simulate_full = simulate_full      # 模拟缓冲满（不回 ok）
        self.closed = False
        self._partial = ""

    def write(self, data: bytes) -> int:
        text = data.decode("ascii", "replace")
        # 拆分实时字符与普通行
        i = 0
        while i < len(text):
            ch = text[i]
            if ch == "\n":
                line, self._partial = self._partial, ""
                if line.strip():
                    self._on_command(line.strip())
            elif ch in "?~!\x18\x85\x84":
                self._on_realtime(ch)
            else:
                self._partial += ch
            i += 1
        return len(data)

    def _on_realtime(self, ch: str) -> None:
        if ch == "?":
            self._in.extend(self._status_bytes())

    def _on_command(self, line: str) -> None:
        self.out_lines.append(line)
        if self.simulate_full:
            return
        if line in self.responses:
            self._in.extend((self.responses[line] + "\n").encode())
            return
        self._in.extend(b"ok\n")

    def _status_bytes(self) -> bytes:
        p = self.pos
        return (f"<{self.state}|MPos:{p[0]:.3f},{p[1]:.3f},{p[2]:.3f}"
                f"|FS:0,0>").encode()

    def read(self, size: int = 1) -> bytes:
        out = bytes(self._in[:size])
        self._in = self._in[size:]
        return out

    @property
    def in_waiting(self) -> int:
        return len(self._in)

    def close(self) -> None:
        self.closed = True

    def feed(self, data: str) -> None:
        self._in.extend(data.encode())
