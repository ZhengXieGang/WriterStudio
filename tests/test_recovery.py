"""未保存内容的自动快照与异常退出恢复。"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from writerstudio import recovery  # noqa: E402
from writerstudio.ai.tools import AiTools  # noqa: E402
from writerstudio.settings import K_AI_ENABLED, Settings  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """恢复文件写到临时目录，别碰真实的 ~/.writerstudio。"""
    monkeypatch.setenv("WRITERSTUDIO_HOME", str(tmp_path))
    yield


@pytest.fixture()
def win(qapp):
    from writerstudio.ui.main_window import MainWindow
    st = Settings()
    st.set(K_AI_ENABLED, False)
    w = MainWindow(st)
    w.confirm_on_close = False
    yield w
    w._recovery_timer.stop()
    w.close()


def test_recovery_deferred_during_job(win, monkeypatch):
    from writerstudio.machine.serial_link import State

    AiTools(win).call("add_text", {"text": "AB", "size": 8.0,
                                   "font_names": ["futural"]})
    monkeypatch.setattr(win.machine_panel.link, "state", State.RUNNING)
    win._autosave_recovery()
    assert not recovery.exists()
    assert win._recovery_timer.isActive()
    win.machine_panel.link.state = State.IDLE
    win._autosave_recovery()
    assert recovery.exists()


def test_snapshot_written_only_when_dirty(win):
    assert not recovery.exists()
    AiTools(win).call("add_text", {"text": "AB", "size": 8.0,
                                   "font_names": ["futural"]})
    assert win._dirty
    win._autosave_recovery()
    assert recovery.exists()
    # 快照内容能被正常读回（与 .wsproj 同格式）
    project = recovery.load()
    assert len(project.document.objects) == 1


def test_snapshot_cleared_when_clean(win, tmp_path):
    AiTools(win).call("add_text", {"text": "AB", "size": 8.0,
                                   "font_names": ["futural"]})
    win._autosave_recovery()
    assert recovery.exists()
    win._mark_clean()                     # 保存/撤销回保存态
    assert not recovery.exists()


def test_offer_recovery_restores_content(win, monkeypatch):
    AiTools(win).call("add_text", {"text": "AB", "size": 8.0,
                                   "font_names": ["futural"]})
    win._autosave_recovery()
    # 新窗口：模拟异常退出后的重启
    from writerstudio.ui.main_window import MainWindow
    st = Settings()
    st.set(K_AI_ENABLED, False)
    win2 = MainWindow(st)
    win2.confirm_on_close = False
    # 恢复询问是真·模态框，测试里必须替它作答，否则整个测试进程卡在
    # 事件循环里等点击（曾把全量测试挂在 85% 一直不动）
    monkeypatch.setattr("writerstudio.ui.main_window.ask_yes_no",
                        lambda *a, **k: True)
    try:
        assert recovery.exists()
        assert win2.maybe_offer_recovery() is True
        assert len(win2.controller.doc.objects) == 1
        assert win2._dirty                    # 恢复出来仍是未保存状态
        assert win2.project_path is None      # 未绑定到任何项目文件
    finally:
        win2._recovery_timer.stop()
        win2.close()


def test_offer_recovery_can_decline(win, monkeypatch):
    AiTools(win).call("add_text", {"text": "AB", "size": 8.0,
                                   "font_names": ["futural"]})
    win._autosave_recovery()
    from writerstudio.ui.main_window import MainWindow
    st = Settings()
    st.set(K_AI_ENABLED, False)
    win2 = MainWindow(st)
    win2.confirm_on_close = False
    monkeypatch.setattr("writerstudio.ui.main_window.ask_yes_no",
                        lambda *a, **k: False)
    try:
        assert win2.maybe_offer_recovery() is False
        assert not recovery.exists()          # 拒绝即丢弃快照
        assert len(win2.controller.doc.objects) == 0
    finally:
        win2._recovery_timer.stop()
        win2.close()


def test_offer_recovery_noop_without_snapshot(win):
    assert win.maybe_offer_recovery() is False


# ------------------------------------------------- 保存保护（外部修改冲突）
def _save_other_content(path, text="别人"):
    """模拟另一个实例：把不同内容整份写进同一个项目文件。"""
    from writerstudio.core.document import Document, make_static_object
    from writerstudio.core.sample import make_rect
    from writerstudio.project import ProjectData, save_project

    doc = Document()
    doc.add(make_static_object([make_rect(0, 0, 5, 5)], name=text))
    save_project(str(path), ProjectData(document=doc))


def test_save_conflict_cancel_overwrite_reload(win, tmp_path, monkeypatch):
    """保存时发现文件被外部改过：取消/覆盖/重新载入三条路各走一遍。"""
    from writerstudio.project import FILE_SUFFIX, load_project, save_project

    p = tmp_path / f"lab{FILE_SUFFIX}"
    save_project(str(p), win._collect_project())
    assert win._load_project_path(str(p))
    AiTools(win).call("add_text", {"text": "AB", "size": 8.0,
                                   "font_names": ["futural"]})
    assert win._dirty and len(win.controller.doc.objects) == 1

    _save_other_content(p)                       # 另一实例抢先保存
    assert load_project(p).document.objects[0].name == "别人"

    monkeypatch.setattr(win, "_ask_external_change", lambda exc: "cancel")
    assert win._save_project() is False          # 取消：什么都不写
    assert load_project(p).document.objects[0].name == "别人"
    assert win._dirty                            # 仍是未保存状态

    monkeypatch.setattr(win, "_ask_external_change", lambda exc: "overwrite")
    assert win._save_project() is True           # 覆盖：我方内容落盘
    assert load_project(p).document.objects[0].name != "别人"
    assert not win._dirty

    # 再来一次：这次选「重新载入磁盘版本」，界面应换成磁盘上那份
    AiTools(win).call("add_text", {"text": "CD", "size": 8.0,
                                   "font_names": ["futural"]})
    _save_other_content(p, "又一份")
    monkeypatch.setattr(win, "_ask_external_change", lambda exc: "reload")
    assert win._save_project() is True
    assert win.controller.doc.objects[0].name == "又一份"


def test_save_without_conflict_does_not_prompt(win, tmp_path, monkeypatch):
    """没人动过文件时照常静默保存。"""
    from writerstudio.project import FILE_SUFFIX, save_project

    p = tmp_path / f"quiet{FILE_SUFFIX}"
    save_project(str(p), win._collect_project())
    assert win._load_project_path(str(p))
    AiTools(win).call("add_text", {"text": "AB", "size": 8.0,
                                   "font_names": ["futural"]})

    def _boom(exc):
        raise AssertionError("不该弹冲突对话框")

    monkeypatch.setattr(win, "_ask_external_change", _boom)
    assert win._save_project() is True
    assert win._file_stamp is not None           # 指纹已刷新


# ----------------------------------------------- 多实例：快照各写各的
def test_snapshot_is_per_instance(win, tmp_path):
    """两个实例各写一份快照，互不覆盖；恢复取最新那份。"""
    import os
    import time
    from writerstudio.project import ProjectData

    # 假装另一个进程（PID 与本次不同）先写了一版
    other = tmp_path / "recovery-999999.wsproj"
    doc_a = win.controller.doc
    from writerstudio.project import save_project
    save_project(str(other), ProjectData(document=doc_a))
    old = other.stat().st_mtime_ns

    # 本实例写自己的那份（不碰别人的）
    AiTools(win).call("add_text", {"text": "AB", "size": 8.0,
                                   "font_names": ["futural"]})
    win._autosave_recovery()
    mine = recovery.instance_path()
    assert mine.exists() and mine.name == f"recovery-{os.getpid()}.wsproj"
    assert other.exists()
    assert other.stat().st_mtime_ns == old          # 一个字节都没动

    # 两份都在时取最新的：本实例这份刚写，内容带 1 个对象
    if other.stat().st_mtime_ns > mine.stat().st_mtime_ns:
        time.sleep(0.01)
        win._autosave_recovery()
    assert recovery.newest() == mine
    assert len(recovery.load().document.objects) == 1

    # clear() 只清自己 + 属主已退出的遗留，活实例那份留着……这里
    # 999999 明显不存在 → 两份都该被清掉
    recovery.clear()
    assert not mine.exists() and not other.exists()


def test_snapshot_keeps_other_live_instance(tmp_path, monkeypatch):
    """属主还活着的快照不能被别的实例清掉（两实例共用 HOME 时的保护）。"""
    import subprocess
    import sys
    import time

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "writerstudio"])
    try:
        path = tmp_path / f"recovery-{child.pid}.wsproj"
        path.write_text("{}", encoding="utf-8")
        # 刚 Popen 出来的进程，/proc/<pid>/cmdline 可能还没写好：等它就绪
        deadline = time.time() + 5.0
        while not recovery._owner_alive(path) and time.time() < deadline:
            time.sleep(0.02)
        assert recovery._owner_alive(path)
        recovery.clear()
        assert path.exists()                    # 活实例的快照保留
    finally:
        child.terminate()
        child.wait(timeout=10)
    assert not recovery._owner_alive(path)      # 退出后即可清
    recovery.clear()
    assert not path.exists()


def test_filelock_detects_other_instance(tmp_path, monkeypatch):
    """同一文件被另一活实例打开时能查到；陈旧登记（进程已退出）不误报。"""
    import json
    import subprocess
    import sys

    from writerstudio import filelock

    target = tmp_path / "shared.wsproj"
    target.write_text("{}", encoding="utf-8")
    filelock.claim(target)
    assert filelock.others(target) == []        # 只有自己不算

    d = filelock._dir()
    d.mkdir(parents=True, exist_ok=True)
    reg = d / f"{filelock._key(target)}.json"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "writerstudio"])
    try:
        reg.write_text(json.dumps({"pid": child.pid, "start": None,
                                   "path": str(target)}), encoding="utf-8")
        who = filelock.others(target)
        assert [w["pid"] for w in who] == [child.pid]
    finally:
        child.terminate()
        child.wait(timeout=10)
    assert filelock.others(target) == []        # 进程没了 → 不再提醒

    # 别人留下的登记不会被 release 动（只删自己那份）；claim 覆盖后可删
    assert reg.exists()
    filelock.claim(target)
    filelock.release(target)
    assert not reg.exists()


def test_win_pid_alive_checks_exit_code_and_access_denied(monkeypatch):
    """Windows 探活逻辑：STILL_ACTIVE 判活、已退出判死、拒绝访问保守判活。"""
    import ctypes

    state = {"handle": 0x1234, "exit_code": 259, "last_error": 0, "closed": []}

    class _Fn:
        def __init__(self, impl):
            self._impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._impl(*args)

    class _FakeKernel32:
        def __init__(self):
            self.OpenProcess = _Fn(lambda access, inherit, pid: state["handle"])

            def _get_exit(handle, ptr):
                ptr._obj.value = state["exit_code"]
                return 1

            self.GetExitCodeProcess = _Fn(_get_exit)
            self.CloseHandle = _Fn(lambda h: state["closed"].append(h) or 1)

    fake_k32 = _FakeKernel32()
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: fake_k32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: state["last_error"],
                        raising=False)

    # STILL_ACTIVE (259) -> 活着，且关闭句柄
    assert recovery._win_pid_alive(4321) is True
    assert state["closed"] == [0x1234]

    # 进程已退出（exit_code=0，即便句柄未立即回收）-> 已退出
    state["exit_code"] = 0
    assert recovery._win_pid_alive(4321) is False
    assert len(state["closed"]) == 2

    # OpenProcess 失败且 ERROR_ACCESS_DENIED (5) -> 保守判活着
    state["handle"] = 0
    state["last_error"] = 5
    assert recovery._win_pid_alive(4321) is True

    # OpenProcess 失败且 ERROR_INVALID_PARAMETER (87) -> 已退出
    state["last_error"] = 87
    assert recovery._win_pid_alive(4321) is False

    # 非法 PID 直接判死
    assert recovery.pid_alive(0) is False
    assert recovery.pid_alive(-1) is False


def test_crash_recovery_restores_machine_params_even_in_last_used_mode(win, monkeypatch):
    """崩溃恢复即便处于默认 last_used 模式，也必须还原快照中修改过的机器参数。"""
    from writerstudio.machine.config import GCodeConfig
    from writerstudio.project import ProjectData, save_project

    assert win.machine_panel.param_load_mode() == "last_used"
    win.machine_panel.draw_feed.setValue(4100.0)
    snap = ProjectData(
        document=win.controller.doc,
        machine_config=GCodeConfig(pen_mode="z", pen_down_z=7.4, draw_feed=1777.0),
    )
    save_project(str(recovery.instance_path()), snap)
    monkeypatch.setattr("writerstudio.ui.main_window.ask_yes_no", lambda *a, **k: True)
    assert win.maybe_offer_recovery() is True
    assert win.machine_panel.current_config().pen_down_z == pytest.approx(7.4)
    assert win.machine_panel.current_config().draw_feed == pytest.approx(1777.0)
