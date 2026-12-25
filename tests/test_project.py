"""P6 项目存档与设置持久化测试。"""

from __future__ import annotations

import json
import os

import pytest

from writerstudio.core.document import Document, PageSpec, make_static_object
from writerstudio.core.geometry import AffineTransform
from writerstudio.core.sample import make_rect, make_star
from writerstudio.core.strokes import Stroke
from writerstudio.fonts.builder import TextSpec, make_text_object
from writerstudio.fonts.manager import FontManager
from writerstudio.machine.config import GCodeConfig
from writerstudio.machine.start_point import StartPoint
from writerstudio.project import (
    FILE_SUFFIX,
    FORMAT_ID,
    ProjectData,
    history_entry_doc,
    load_project,
    object_from_data,
    object_to_data,
    project_from_data,
    project_to_data,
    regenerate_all,
    save_project,
)
from writerstudio.settings import (
    Settings,
    _MemoryBackend,
)


# ============================================================ 序列化单元
def test_stroke_roundtrip():
    from writerstudio.project import stroke_from_data, stroke_to_data
    s = Stroke([(1.5, -2.25), (3.0, 4.125)], closed=True)
    back = stroke_from_data(stroke_to_data(s))
    assert back.closed
    assert back.points == [(1.5, -2.25), (3.0, 4.125)]


def test_object_roundtrip_static():
    obj = make_static_object([make_rect(0, 0, 10, 5)], name="矩形",
                             transform=AffineTransform.translate(3, 4))
    back = object_from_data(object_to_data(obj))
    assert back.name == "矩形"
    assert back.transform.as_tuple() == (1.0, 0.0, 0.0, 1.0, 3.0, 4.0)
    assert [s.points for s in back.local_strokes] == \
           [s.points for s in obj.local_strokes]
    assert back.source.kind == "static"


def test_object_roundtrip_preserves_source_data():
    from writerstudio.core.document import SourceSpec
    obj = make_static_object([make_star(0, 0, 5)])
    obj.source = SourceSpec("text", {"text": "AB", "font_names": ["futural"],
                                     "size": 12.0, "perturb": {"enabled": True}})
    back = object_from_data(object_to_data(obj))
    assert back.source.kind == "text"
    assert back.source.data["text"] == "AB"
    assert back.source.data["perturb"]["enabled"] is True


def test_project_roundtrip_page_and_machine():
    doc = Document(page=PageSpec(180.0, 120.0, 7.0))
    doc.add(make_static_object([make_rect(0, 0, 5, 5)]))
    cfg = GCodeConfig(pen_mode="m3m5", draw_feed=2200, origin_offset=(1.5, 2.5))
    proj = ProjectData(document=doc, machine_config=cfg,
                       start_point=StartPoint("canvas", (11.0, 22.0)),
                       search_dirs=["/a/b"], preferred_fonts=["futural"])
    data = project_to_data(proj)
    assert data["format"] == FORMAT_ID
    back = project_from_data(data)
    assert back.document.page.width == 180.0
    assert back.document.page.margin == 7.0
    assert len(back.document.objects) == 1
    assert back.machine_config.pen_mode == "m3m5"
    assert back.machine_config.draw_feed == 2200
    assert back.machine_config.origin_offset == (1.5, 2.5)
    assert back.start_point.mode == "canvas"
    assert back.start_point.point == (11.0, 22.0)
    assert back.search_dirs == ["/a/b"]


def test_save_load_file(tmp_path):
    doc = Document()
    doc.add(make_static_object([make_star(0, 0, 10)], name="星"))
    proj = ProjectData(document=doc)
    p = tmp_path / "my"
    save_project(p, proj)          # 自动补后缀
    out = tmp_path / f"my{FILE_SUFFIX}"
    assert out.exists()
    back = load_project(out)
    assert len(back.document.objects) == 1
    assert back.document.objects[0].name == "星"


# ------------------------------------------------- 外部修改检测（保存保护）
def test_save_project_guard_blocks_external_overwrite(tmp_path):
    """打开后文件被别的实例改过：带指纹保存必须报错，而不是静默覆盖。"""
    from writerstudio.project import ExternalChangeError, FileStamp

    p = tmp_path / f"a{FILE_SUFFIX}"
    doc = Document()
    doc.add(make_static_object([make_star(0, 0, 10)], name="我"))
    save_project(p, ProjectData(document=doc))
    stamp = FileStamp.of(p)
    assert stamp is not None

    # 另一个实例写了不同的内容
    other = Document()
    other.add(make_static_object([make_rect(0, 0, 4, 4)], name="别人"))
    save_project(p, ProjectData(document=other))

    with pytest.raises(ExternalChangeError) as err:
        save_project(p, ProjectData(document=doc), expect=stamp)
    assert err.value.path == p
    # 磁盘上那份没被我们的保存动过
    assert load_project(p).document.objects[0].name == "别人"

    # 明确覆盖（expect=None）才写进去
    save_project(p, ProjectData(document=doc))
    assert load_project(p).document.objects[0].name == "我"


def test_save_project_guard_allows_own_resave(tmp_path):
    """自己连续保存不算外部修改（指纹每次保存后刷新）。"""
    from writerstudio.project import FileStamp

    p = tmp_path / f"b{FILE_SUFFIX}"
    doc = Document()
    doc.add(make_static_object([make_star(0, 0, 10)], name="星"))
    save_project(p, ProjectData(document=doc))
    stamp = FileStamp.of(p)
    doc.add(make_static_object([make_rect(0, 0, 3, 3)], name="方"))
    save_project(p, ProjectData(document=doc), expect=stamp)   # 不该抛
    assert len(load_project(p).document.objects) == 2


def test_save_project_guard_tolerates_deleted_file(tmp_path):
    """文件被外部删除不算冲突：重新写出来即可。"""
    from writerstudio.project import FileStamp

    p = tmp_path / f"c{FILE_SUFFIX}"
    save_project(p, ProjectData(document=Document()))
    stamp = FileStamp.of(p)
    p.unlink()
    save_project(p, ProjectData(document=Document()), expect=stamp)
    assert p.exists()


def test_save_project_leaves_no_partial_file_on_failure(tmp_path):
    """写失败（这里用不可序列化的对象制造）不留半份 .part 文件。"""
    p = tmp_path / f"d{FILE_SUFFIX}"
    proj = ProjectData(document=Document())

    class _Boom:
        def __repr__(self) -> str:
            raise RuntimeError("boom")

    proj.metadata["bad"] = _Boom()
    with pytest.raises(Exception):
        save_project(p, proj)
    assert not p.exists()
    assert not (tmp_path / f"d{FILE_SUFFIX}.part").exists()


def test_corrupt_object_is_skipped_not_fatal():
    """单个对象损坏（坏点/transform 长度不对）只跳过它，项目仍能打开。"""
    good = object_to_data(make_static_object([make_rect(0, 0, 5, 5)], name="好"))
    bad_pts = dict(good)
    bad_pts["name"] = "坏点"
    bad_pts["strokes"] = [{"pts": [[1, 2], [3]], "closed": False}]  # 点缺 y
    bad_tf = dict(good)
    bad_tf["name"] = "坏transform"
    bad_tf["transform"] = [1, 0, 0, 1]     # 只有 4 个分量
    data = {
        "format": FORMAT_ID, "version": 1,
        "page": {"width": 297.0, "height": 210.0},
        "objects": [bad_pts, good, bad_tf],
    }
    back = project_from_data(data)
    names = [o.name for o in back.document.objects]
    assert names == ["好"]


def test_saved_file_is_valid_json(tmp_path):
    proj = ProjectData(document=Document())
    p = tmp_path / "x.wsproj"
    save_project(p, proj)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["format"] == FORMAT_ID
    assert data["version"] == 1


def test_load_rejects_wrong_format(tmp_path):
    p = tmp_path / "bad.wsproj"
    p.write_text(json.dumps({"format": "other", "version": 1}))
    with pytest.raises(ValueError):
        load_project(p)


def test_load_rejects_future_version(tmp_path):
    p = tmp_path / "future.wsproj"
    p.write_text(json.dumps({"format": FORMAT_ID, "version": 999}))
    with pytest.raises(ValueError):
        load_project(p)


def test_coordinate_precision_within_tolerance(tmp_path):
    obj = make_static_object([make_star(0.123456, 0.654321, 7.5)])
    doc = Document()
    doc.add(obj)
    p = tmp_path / "prec.wsproj"
    save_project(p, ProjectData(document=doc))
    back = load_project(p)
    a = obj.local_strokes[0].points
    b = back.document.objects[0].local_strokes[0].points
    max_err = max(max(abs(x1 - x2), abs(y1 - y2))
                  for (x1, y1), (x2, y2) in zip(a, b))
    assert max_err < 1e-3   # 4 位小数舍入，远小于书写精度


# ------------------------------------------------ 打开后重新生成
def test_regenerate_all_text_object():
    m = FontManager(user_font_dir="/nonexistent-xyz")
    doc = Document()
    obj = make_text_object(TextSpec(text="AB", font_names=["futural"], size=10), m)
    doc.add(obj)
    proj = ProjectData(document=doc)
    data = project_from_data(project_to_data(proj))
    n = regenerate_all(data, m)
    assert n == 1
    assert data.document.objects[0].local_strokes


def test_regenerate_keeps_strokes_when_font_missing():
    """字体缺失时应保留已存笔画，不破坏内容。"""
    from writerstudio.core.document import SourceSpec
    doc = Document()
    obj = make_static_object([make_rect(0, 0, 10, 10)], name="文本")
    obj.source = SourceSpec("text", {"text": "AB", "font_names": ["不存在的字体"],
                                     "size": 10})
    saved = [s.points for s in obj.local_strokes]
    doc.add(obj)
    m = FontManager(user_font_dir="/nonexistent-xyz")
    proj = project_from_data(project_to_data(ProjectData(document=doc)))
    regenerate_all(proj, m)
    assert [s.points for s in proj.document.objects[0].local_strokes] == saved


def test_regenerate_ignores_unknown_kind():
    doc = Document()
    doc.add(make_static_object([make_rect(0, 0, 1, 1)]))  # static
    proj = ProjectData(document=doc)
    m = FontManager(user_font_dir="/nonexistent-xyz")
    assert regenerate_all(proj, m) == 0


# ============================================================ 设置
def test_settings_basic_types():
    s = Settings(_MemoryBackend())
    s.set("a", 5)
    assert s.get_int("a") == 5
    s.set("b", "3.5")
    assert s.get_float("b") == 3.5
    s.set("c", True)
    assert s.get_bool("c") is True
    assert s.get_bool("missing", True) is True


def test_settings_font_dirs():
    s = Settings(_MemoryBackend())
    s.add_font_search_dir("/x")
    s.add_font_search_dir("/y")
    s.add_font_search_dir("/x")      # 去重
    assert s.font_search_dirs() == ["/x", "/y"]
    s.remove_font_search_dir("/x")
    assert s.font_search_dirs() == ["/y"]


def test_settings_last_font_chain_roundtrip():
    """上次使用的字体链可持久化（新建文本/内容时自动恢复，免重复选择）。"""
    s = Settings(_MemoryBackend())
    assert s.last_font_chain() == []          # 缺省为空
    s.set_last_font_chain(["手写真迹", "futural"])
    assert s.last_font_chain() == ["手写真迹", "futural"]
    # 空串被过滤，避免写入无效字体名
    s.set_last_font_chain(["", "futural", ""])
    assert s.last_font_chain() == ["futural"]


def test_settings_panel_state_roundtrip():
    """面板散项（点动步长/速度、连接选项、单步、休眠）可持久化。

    这些不属于 GCodeConfig，此前从不保存——用户每次重开都要重调点动步长/速度。
    """
    s = Settings(_MemoryBackend())
    s.set_panel_state(jog_step=7.5, jog_feed=3333, single_step=True,
                      sleep_after=True, dtr=False, rts=False)
    st = s.panel_state()
    assert st == {"jog_step": 7.5, "jog_feed": 3333, "single_step": True,
                  "sleep_after": True, "auto_register_on_send": False,
                  "dtr": False, "rts": False}
    s.set_panel_state(jog_step=7.5, jog_feed=3333, single_step=True,
                      sleep_after=True, dtr=False, rts=False,
                      auto_register_on_send=True)
    assert s.panel_state()["auto_register_on_send"] is True
    # 缺省值合理
    s2 = Settings(_MemoryBackend())
    d = s2.panel_state()
    assert d["jog_step"] == 10.0 and d["jog_feed"] == 2500
    assert d["auto_register_on_send"] is False
    assert d["dtr"] is True and d["rts"] is True


def test_pen_defaults_migration_from_legacy():
    """出厂遗留默认（m3m5 + 抬2/落0）一次性迁移到本机步进 Z 轴标定。"""
    s = Settings(_MemoryBackend())
    cfg = GCodeConfig(pen_mode="m3m5", pen_up_z=2.0, pen_down_z=0.0,
                      pen_z_feed=500.0)
    assert s.apply_machine_pen_defaults(cfg) is True
    assert cfg.pen_mode == "z"
    assert cfg.pen_up_z == 0.0
    assert cfg.pen_down_z == 6.0
    assert cfg.pen_z_feed == 3000.0


def test_pen_defaults_migration_fixes_inverted_z():
    """Z 模式但方向写反（抬6/落0、抬2/落0）也要迁移为正确的落6/抬0。"""
    for up in (6.0, 2.0):
        s = Settings(_MemoryBackend())
        cfg = GCodeConfig(pen_mode="z", pen_up_z=up, pen_down_z=0.0)
        assert s.apply_machine_pen_defaults(cfg) is True, up
        assert cfg.pen_up_z == 0.0 and cfg.pen_down_z == 6.0, up


def test_p40_write_defaults_migration():
    """P40 推荐书写参数一次性写入（Z 速/书写速度/斜抬/斜落），之后幂等。"""
    s = Settings(_MemoryBackend())
    cfg = GCodeConfig(pen_mode="z", pen_z_feed=3000.0, draw_feed=10100.0,
                      stroke_taper_mm=0.0, entry_taper_mm=0.0)
    assert s.apply_p40_write_defaults(cfg) is True
    assert cfg.pen_z_feed == 12000.0
    assert cfg.draw_feed == 4400.0
    assert cfg.stroke_taper_mm == 1.5
    assert cfg.entry_taper_mm == 0.5
    # 一次性：之后用户改成什么都不再覆盖
    cfg.pen_z_feed = 2000.0
    assert s.apply_p40_write_defaults(cfg) is False
    assert cfg.pen_z_feed == 2000.0


def test_pen_defaults_migration_is_one_shot():
    """迁移只做一次：用户主动选回 m3m5 不会再被覆盖。"""
    s = Settings(_MemoryBackend())
    cfg = GCodeConfig(pen_mode="m3m5", pen_up_z=2.0, pen_down_z=0.0)
    assert s.apply_machine_pen_defaults(cfg) is True      # 第一次迁移
    cfg2 = GCodeConfig(pen_mode="m3m5", pen_up_z=2.0, pen_down_z=0.0)
    assert s.apply_machine_pen_defaults(cfg2) is False    # 已迁移过，不再动
    assert cfg2.pen_mode == "m3m5"


def test_pen_defaults_migration_skips_custom_config():
    """用户已自定义（非遗留、方向正确）时不得改写。"""
    s = Settings(_MemoryBackend())
    cfg = GCodeConfig(pen_mode="z", pen_up_z=1.0, pen_down_z=3.0)
    assert s.apply_machine_pen_defaults(cfg) is False
    assert cfg.pen_down_z == 3.0
    # 遗留模式但 Z 值不同（用户已调过）同样不动
    s2 = Settings(_MemoryBackend())
    cfg2 = GCodeConfig(pen_mode="m3m5", pen_up_z=5.0, pen_down_z=1.0)
    assert s2.apply_machine_pen_defaults(cfg2) is False
    assert cfg2.pen_up_z == 5.0
    # Z 模式方向正确（落 > 抬）的自定义值不动
    s3 = Settings(_MemoryBackend())
    cfg3 = GCodeConfig(pen_mode="z", pen_up_z=0.0, pen_down_z=4.0)
    assert s3.apply_machine_pen_defaults(cfg3) is False
    assert cfg3.pen_down_z == 4.0


def test_settings_recent_files_order_and_limit():
    s = Settings(_MemoryBackend())
    for i in range(12):
        s.add_recent_file(f"/f{i}")
    recents = s.recent_files()
    assert len(recents) == 10            # 上限
    assert recents[0] == "/f11"          # 最新在前
    s.add_recent_file("/f5")             # 再次打开去重并置顶
    assert s.recent_files()[0] == "/f5"
    assert s.recent_files().count("/f5") == 1
    s.clear_recent_files()
    assert s.recent_files() == []


def test_settings_machine_roundtrip():
    s = Settings(_MemoryBackend())
    cfg = GCodeConfig(pen_mode="m7m9", pen_up_z=3.0, pen_down_z=-0.5,
                      pen_down_s=750, draw_feed=1800, travel_feed=4000)
    sp = StartPoint("canvas", (12.5, 34.5))
    s.save_machine(cfg, sp)
    cfg2 = GCodeConfig()
    sp2 = StartPoint()
    s.load_machine_into(cfg2, sp2)
    assert cfg2.pen_mode == "m7m9"
    assert cfg2.pen_up_z == 3.0
    assert cfg2.pen_down_s == 750
    assert cfg2.draw_feed == 1800
    assert sp2.mode == "canvas"
    assert sp2.point == (12.5, 34.5)


def test_settings_full_config_overrides_legacy_keys():
    """有 config_json 时散键不得反向覆盖。

    散键只是保存时同步写的旧版可读镜像；若加载时让它生效，后改的
    config_json（如抬落笔方式/深度）会被陈旧散键悄悄覆盖回去。
    """
    s = Settings(_MemoryBackend())
    s.set("machine/config_json", json.dumps(
        GCodeConfig(pen_mode="z", pen_up_z=0.0, pen_down_z=2.0).to_data()))
    s.set("machine/pen_mode", "m3m5")       # 旧版散键停留在过时值
    s.set("machine/pen_up_z", 2.0)
    s.set("machine/pen_down_z", 0.0)
    cfg = GCodeConfig()
    s.load_machine_into(cfg, StartPoint())
    assert cfg.pen_mode == "z"
    assert cfg.pen_up_z == 0.0
    assert cfg.pen_down_z == 2.0


def test_settings_legacy_keys_used_without_full_config():
    """无 config_json 的旧版数据仍走散键回退。"""
    s = Settings(_MemoryBackend())
    s.set("machine/pen_mode", "m7m9")
    s.set("machine/pen_up_z", 4.0)
    s.set("machine/pen_down_z", -1.0)
    cfg = GCodeConfig()
    s.load_machine_into(cfg, StartPoint())
    assert cfg.pen_mode == "m7m9"
    assert cfg.pen_up_z == 4.0
    assert cfg.pen_down_z == -1.0


def test_settings_machine_full_config_roundtrip():
    """模式专属参数与轴映射也必须持久化（此前只存 6 个散键）。"""
    s = Settings(_MemoryBackend())
    cfg = GCodeConfig(pen_mode="servo-angle", pen_up_s=50, pen_down_angle=30,
                      laser_power=800, swap_xy=True, invert_x=True,
                      origin_corner="left-top",
                      custom_start_gcode="G28; M3 S10")
    s.save_machine(cfg, StartPoint())
    cfg2 = GCodeConfig()
    s.load_machine_into(cfg2, StartPoint())
    assert cfg2.pen_mode == "servo-angle"
    assert cfg2.pen_up_s == 50
    assert cfg2.pen_down_angle == 30
    assert cfg2.laser_power == 800
    assert cfg2.swap_xy is True
    assert cfg2.invert_x is True
    assert cfg2.origin_corner == "left-top"
    assert cfg2.custom_start_gcode == "G28; M3 S10"


def test_settings_page_size():
    s = Settings(_MemoryBackend())
    s.set_page_size(320.0, 240.0)
    assert s.page_size() == (320.0, 240.0)


def test_memory_backend_isolation():
    s1 = Settings(_MemoryBackend())
    s2 = Settings(_MemoryBackend())
    s1.set("k", 1)
    assert s2.get("k") is None


# ============================================================ UI 集成
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


def _mem_settings():
    return Settings(_MemoryBackend())


def _make_window(settings=None):
    """构造主窗口并关闭关闭确认（无头测试避免模态框阻塞）。"""
    from writerstudio.ui.main_window import MainWindow
    win = MainWindow(settings=settings or _mem_settings())
    win.confirm_on_close = False
    win.resize(900, 600)
    win.show()
    return win



def test_main_window_new_and_save(qapp, tmp_path):
    win = _make_window()
    qapp.processEvents()

    # 新建清空文档
    win._new_project()
    assert len(win.controller.doc) == 0

    # 加个对象 → 应标记为脏
    win.controller.add_object(make_static_object([make_rect(0, 0, 10, 10)]))
    qapp.processEvents()
    assert win._dirty

    # 保存到指定路径
    path = str(tmp_path / "proj.wsproj")
    win.project_path = path
    assert win._save_project()
    assert not win._dirty
    from pathlib import Path
    assert Path(path).exists()
    win.close()


def test_main_window_open_restores(qapp, tmp_path):
    # 先造一个项目文件
    doc = Document(page=PageSpec(150.0, 100.0))
    doc.add(make_static_object([make_star(0, 0, 8)], name="星星",
                               transform=AffineTransform.translate(20, 20)))
    proj = ProjectData(document=doc,
                       machine_config=GCodeConfig(pen_mode="m3m5", draw_feed=1234),
                       start_point=StartPoint("origin", (0, 0)))
    p = tmp_path / "open.wsproj"
    save_project(p, proj)

    win = _make_window()
    qapp.processEvents()
    # 默认保留上次使用的参数：文件内参数不会自动覆盖当前面板，需点「从当前文件载入参数」或切换模式
    win.machine_panel.draw_feed.setValue(3333.0)
    assert win._load_project_path(str(p))
    assert len(win.controller.doc) == 1
    assert win.controller.doc.objects[0].name == "星星"
    assert win.controller.doc.page.width == 150.0
    assert win.machine_panel.current_config().pen_mode == "z"
    assert win.machine_panel.current_config().draw_feed == pytest.approx(3333.0)
    assert not win._dirty
    # 最近文件已记录
    assert str(p) in win.settings.recent_files()
    # 主动载入当前项目文件里保存的参数后立即生效
    win.machine_panel.load_file_params_btn.click()
    assert win.machine_panel.current_config().pen_mode == "m3m5"
    assert win.machine_panel.current_config().draw_feed == pytest.approx(1234.0)
    win.close()

    # 切换为「从项目文件读取参数」模式后打开文件自动读取文件内参数
    win2 = _make_window()
    win2.machine_panel.param_mode_file_radio.setChecked(True)
    qapp.processEvents()
    assert win2._load_project_path(str(p))
    assert win2.machine_panel.current_config().pen_mode == "m3m5"
    assert win2.machine_panel.current_config().draw_feed == pytest.approx(1234.0)
    win2.close()


def test_main_window_persists_settings(qapp, tmp_path):
    backend = _MemoryBackend()
    s = Settings(backend)
    win = _make_window(s)
    qapp.processEvents()
    win.machine_panel.draw_feed.setValue(1666.0)
    win.machine_panel.pen_mode.setCurrentIndex(
        win.machine_panel.pen_mode.findData("m7m9"))
    win._persist_settings()
    # 新窗口读取同一后端
    s2 = Settings(backend)
    assert s2.get_float("machine/draw_feed") == 1666.0
    assert s2.get("machine/pen_mode") == "m7m9"
    win.close()


def test_main_window_restores_font_dirs(qapp, tmp_path):
    # 造一个含 gfont 的目录（用一个内置 jhf 冒充，测目录扫描）
    import shutil
    from writerstudio.fonts.manager import BUILTIN_DIR
    d = tmp_path / "fonts"
    d.mkdir()
    src = BUILTIN_DIR / "hershey" / "futural.jhf"
    shutil.copy(src, d / "myfont.jhf")

    backend = _MemoryBackend()
    s = Settings(backend)
    s.add_font_search_dir(str(d))
    win = _make_window(s)
    qapp.processEvents()
    names = win.font_manager.names()
    assert "myfont" in names
    win.close()


# ============================================================ P6-e 易用性
def test_edit_object_routes_static(qapp, monkeypatch):
    """双击静态图形应提示无可编辑源，而非崩溃。"""
    win = _make_window()
    qapp.processEvents()
    infos = []
    monkeypatch.setattr("writerstudio.ui.main_window.QMessageBox.information",
                        lambda *a, **k: infos.append(a))
    obj = make_static_object([make_rect(0, 0, 5, 5)], name="图形")
    win._edit_object(obj)
    assert infos
    win.close()


def test_edit_object_text_flow(qapp, monkeypatch):
    from writerstudio.ui.text_dialog import TextEditDialog
    win = _make_window()
    qapp.processEvents()
    obj = make_text_object(TextSpec(text="AB", font_names=["futural"], size=10),
                           win.font_manager)
    w0 = obj.local_bbox().width

    def fake_exec(self):
        self.text_edit.setPlainText("ABCDEFG")
        return TextEditDialog.Accepted

    monkeypatch.setattr(TextEditDialog, "exec", fake_exec)
    win._edit_object(obj)
    assert obj.local_bbox().width > w0
    assert obj.source.data["text"] == "ABCDEFG"
    win.close()


def test_object_activated_callback(qapp, monkeypatch):
    """双击信号应触发主窗口的编辑路由。"""
    win = _make_window()
    qapp.processEvents()
    called = []
    monkeypatch.setattr(win, "_edit_object", lambda o: called.append(o))
    obj = make_static_object([make_rect(0, 0, 5, 5)], name="图形")
    win.controller.add_object(obj)
    win.controller.on_object_activated(obj)
    assert called and called[0] is obj
    win.close()


def test_undo_panel_reflects_stack(qapp):
    win = _make_window()
    qapp.processEvents()
    win._new_project()
    win.controller.add_object(make_static_object([make_rect(0, 0, 10, 10)]))
    qapp.processEvents()
    # 初始状态 + 1 步
    assert win.undo_panel.list.count() == 2
    assert win.controller.undo_stack.index() == 1
    win.close()


def test_content_dialog_load_from_object(qapp):
    from writerstudio.ui.content_dialog import ContentDialog, KIND_MARKDOWN
    from writerstudio.content.builder import make_markdown_object
    win = _make_window()
    qapp.processEvents()
    obj = make_markdown_object("# 标题\n\n内容 $x^2$", win.font_manager,
                               font_names=["futural"])
    dlg = ContentDialog(win.font_manager, initial_kind=KIND_MARKDOWN)
    dlg.load_from_object(obj)
    assert "# 标题" in dlg.md_edit.toPlainText()
    assert dlg.payload().data["text"].startswith("# 标题")
    dlg.close()
    win.close()


def test_frame_geometry_persisted_for_reopen():
    """框几何持久化：重开文档且重新生成产出空笔画时，框不被冲掉。

    回归：文本框/表格框存在不序列化的 meta 里，只有重生成成功才回填；
    字体链解析不出字形时笔画回滚保留（内容正常）而框几何丢失，画布把
    调整框画成 10×4mm 兜底——「内容正常、调整框大小不正常」。
    """
    from writerstudio.content.builder import make_markdown_object
    from writerstudio.core.document import SourceSpec
    from writerstudio.project import (
        ProjectData,
        project_from_data,
        project_to_data,
        regenerate_all,
    )

    m = FontManager(user_font_dir="/nonexistent-xyz")
    doc = Document()
    # 静态笔画 + 文本源：字形（中文）超出字体覆盖 → 重生成产出空笔画
    t = make_static_object([make_rect(0, 0, 30, 10)], name="文本")
    t.source = SourceSpec("text", {"text": "你好", "font_names": ["futural"],
                                   "size": 10,
                                   "layout_box": [0.0, 12.0, 40.0, 0.0]})
    md = make_markdown_object("| 甲 | 乙 |\n|---|---|\n| 1 | 2 |\n",
                              m, font_names=["futural"])
    assert md.source.data.get("table_box"), "渲染后应持久化表格外框"
    doc.add(t)
    doc.add(md)

    proj = project_from_data(project_to_data(ProjectData(document=doc)))
    # 文本对象重生成产出空笔画被回滚（不计数），Markdown 正常重生成
    assert regenerate_all(proj, m) == 1
    t2 = proj.document.objects[0]
    md2 = proj.document.objects[1]
    # 内容保留
    assert len(t2.local_strokes) == 1          # make_rect 的闭合方形笔画
    assert md2.local_strokes
    # 框几何在源数据里原样保留（未被失败尝试覆盖/清除）
    assert t2.source.data.get("layout_box") == [0.0, 12.0, 40.0, 0.0]
    assert md2.source.data.get("table_box") == \
        md.source.data["table_box"]
    # 回滚不得留下失败尝试的空排版
    assert t2.meta.get("layout") is None


def test_frame_geometry_survives_success_regen(qapp):
    from writerstudio.project import (
        ProjectData,
        project_from_data,
        project_to_data,
        regenerate_all,
    )

    m = FontManager(user_font_dir="/nonexistent-xyz")
    doc = Document()
    doc.add(make_text_object(TextSpec(text="Hello", font_names=["futural"],
                                      size=12, frame_width=50.0), m))
    obj = doc.objects[0]
    box0 = list(obj.source.data["layout_box"])
    proj = project_from_data(project_to_data(ProjectData(document=doc)))
    assert regenerate_all(proj, m) == 1
    obj2 = proj.document.objects[0]
    assert [float(v) for v in obj2.source.data["layout_box"]] == \
        pytest.approx(box0)
    assert obj2.meta.get("layout") is not None


# ============================================================ 撤销历史去重
def _snapshot(doc: Document) -> dict:
    from writerstudio.project import doc_to_data
    return doc_to_data(doc)


def _history_project(tmp_path):
    """构造 3 步撤销历史：添加 A/B → 移动 B → 再移动 B（相邻快照大量重复）。"""
    doc = Document()
    a = make_static_object([Stroke([(0, 0), (10, 10)])], name="A")
    b = make_static_object([Stroke([(5, 5), (15, 5)])], name="B")
    doc.add(a)
    doc.add(b)
    s0 = _snapshot(doc)
    b.translate(3.0, 0.0)
    s1 = _snapshot(doc)
    b.translate(0.0, 2.0)
    s2 = _snapshot(doc)
    entries = [{"text": t, "doc": s}
               for t, s in (("添加图形", s0), ("移动", s1), ("再移动", s2))]
    project = ProjectData(document=doc, history=entries)
    path = tmp_path / "pooled.wsproj"
    save_project(path, project)
    return path, entries


def test_history_pool_dedup_and_roundtrip(tmp_path):
    path, entries = _history_project(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    # 池化键存在，旧的全量键不再写出
    assert "history_refs" in raw and "history_pool" in raw
    assert "history" not in raw
    # 3 条快照 × 2 对象 = 6 个对象实例，但对象 A 三条快照内容相同、
    # B 有 3 个版本 → 池里应只有 4 份唯一数据（A + B0 + B1 + B2）
    assert len(raw["history_pool"]) == 4
    assert [len(e["objects"]) for e in raw["history_refs"]] == [2, 2, 2]
    # 引用序列逐条指向正确的池条目（text/页面对象齐全）
    assert [e["text"] for e in raw["history_refs"]] == \
        [e["text"] for e in entries]

    loaded = load_project(path)
    assert [e["text"] for e in loaded.history] == \
        [e["text"] for e in entries]
    # 内存里保持池化：条目只存下标，不展开成整份文档（展开是取用时的事）
    assert all("doc" not in e and "objects" in e for e in loaded.history)
    assert len(loaded.history_pool) == 4
    for got, want in zip(loaded.history, entries):
        doc = history_entry_doc(got, loaded.history_pool)
        assert doc["objects"] == want["doc"]["objects"]
        assert doc["page"] == want["doc"]["page"]
    # 每次展开都是全新对象：改一份不会串染另一条（池里是不可变文本）
    d1 = history_entry_doc(loaded.history[1], loaded.history_pool)
    d1["objects"][1]["transform"] = ["tampered"]
    d2 = history_entry_doc(loaded.history[2], loaded.history_pool)
    assert d2["objects"][1]["transform"] != ["tampered"]


def test_history_pool_load_then_undo_restores_state(tmp_path):
    path, entries = _history_project(tmp_path)
    loaded = load_project(path)

    from writerstudio.ui.controller import DocumentController
    ctrl = DocumentController(loaded.document)
    ctrl.rebuild_history(loaded.history, loaded.history_pool)
    assert ctrl.can_undo
    # 日志第 k 条是第 k 条命令执行前的快照：撤销一次回到最后一条快照
    # （内容与最终状态相同），撤销两次才回到「移动」前的状态
    ctrl.undo()
    ctrl.undo()
    names = [(o.name, tuple(o.transform.as_tuple()))
             for o in ctrl.doc.objects]
    prev = entries[1]["doc"]["objects"]
    assert names == [(o["name"], tuple(o["transform"]))
                     for o in prev]


def test_history_old_full_snapshot_format_still_loads(tmp_path):
    path, entries = _history_project(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    # 改写回旧版格式：history = 全量快照
    raw.pop("history_refs")
    raw.pop("history_pool")
    raw["history"] = entries
    old = tmp_path / "old.wsproj"
    old.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    loaded = load_project(old)
    assert len(loaded.history) == 3
    assert loaded.history[2]["doc"]["objects"] == entries[2]["doc"]["objects"]


def test_history_pool_corrupt_pool_drops_history_keeps_doc(tmp_path):
    path, _ = _history_project(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["history_pool"] = "not-a-list"          # 损坏
    bad = tmp_path / "bad.wsproj"
    bad.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    loaded = load_project(bad)
    assert loaded.history == []
    assert len(loaded.document.objects) == 2     # 文档本体不受影响


# ------------------------------------------------ 运行期日志的池化与内存
def _ten_object_controller():
    from writerstudio.ui.controller import DocumentController
    doc = Document()
    objs = [make_static_object([Stroke([(0, 0), (10, 10)])], name=f"o{i}")
            for i in range(10)]
    for o in objs:
        doc.add(o)
    return DocumentController(doc), objs


def test_journal_is_pooled_not_full_snapshots():
    """运行期日志同样池化：内存跟「改动过的对象版本数」走，不跟步数×文档走。"""
    ctrl, objs = _ten_object_controller()
    assert len(ctrl.undo_stack.pool) == 0    # 还没编辑过就没有快照
    for step in range(30):
        ctrl.set_transform(objs[step % 10],
                           AffineTransform.translate(0.5, 0.0), "移动")
    journal = ctrl.undo_stack.journal
    assert len(journal) == 30
    assert all("doc" not in e for e in journal)      # 不再逐条存整份文档
    pool_n = len(ctrl.undo_stack.pool)
    assert pool_n <= 40                      # 10 初始 + 30 次改动各一版
    # 条目仍能完整展开（10 个对象一个不少）
    for e in journal:
        assert len(history_entry_doc(e, ctrl.undo_stack.pool.items)["objects"]) == 10


def test_journal_skips_snapshot_for_merged_steps():
    """连续合并的编辑（滑杆拖动）只记一条快照——被合并掉的快照本来就作废。"""
    from writerstudio.ui.controller import snapshot_object
    ctrl, objs = _ten_object_controller()
    # 先来一步普通编辑（不吃 merge_key）：池里落下 10 个对象的初始版本
    ctrl.set_transform(objs[1], AffineTransform.translate(1.0, 0.0), "移动")
    obj = objs[0]
    pool0 = len(ctrl.undo_stack.pool)
    journal0 = len(ctrl.undo_stack.journal)
    assert pool0 == 10 and journal0 == 1
    for _ in range(10):
        before = snapshot_object(obj)
        obj.local_strokes = [s.clone() for s in obj.local_strokes]
        obj.touch()
        ctrl.replace_objects([(obj, before, snapshot_object(obj))],
                            "调整手写扰动", merge_key="k")
    assert ctrl.undo_stack.count() == 2       # 初始移动 1 条 + 十步合并成 1 条
    assert len(ctrl.undo_stack.journal) == journal0 + 1
    assert len(ctrl.undo_stack.pool) == pool0 + 1   # 只多了一份对象版本
    # 不同 merge_key 的下一步不被吞掉：照常记一条
    before = snapshot_object(obj)
    obj.local_strokes = [s.clone() for s in obj.local_strokes]
    obj.touch()
    ctrl.replace_objects([(obj, before, snapshot_object(obj))],
                         "调整字号", merge_key="other")
    assert ctrl.undo_stack.count() == 3
    assert len(ctrl.undo_stack.journal) == journal0 + 2


def test_journal_pool_release_keeps_entries_resolvable():
    """日志裁掉旧条目后释放池对象，留下的条目仍能一个不少地展开。"""
    from writerstudio.ui.controller import JOURNAL_LIMIT
    ctrl, objs = _ten_object_controller()
    for step in range(JOURNAL_LIMIT + 10):
        ctrl.set_transform(objs[step % 10],
                           AffineTransform.translate(0.5, 0.0), "移动")
    journal = ctrl.undo_stack.journal
    assert len(journal) == JOURNAL_LIMIT
    assert len(ctrl.undo_stack.pool) <= JOURNAL_LIMIT + 10
    for e in journal:
        doc = history_entry_doc(e, ctrl.undo_stack.pool.items)
        assert len(doc["objects"]) == 10
    # 撤销/重做仍然正确（池被释放过，下标不能错位）
    while ctrl.can_undo:
        ctrl.undo()
    assert len(ctrl.doc.objects) == 10
    for _ in range(5):
        ctrl.redo()
    assert len(ctrl.doc.objects) == 10


def test_history_survives_load_then_save(tmp_path):
    """打开后直接另存，撤销历史要原样写回（不再在重存时丢掉）。"""
    path, entries = _history_project(tmp_path)
    loaded = load_project(path)
    from writerstudio.ui.controller import DocumentController
    ctrl = DocumentController(loaded.document)
    ctrl.rebuild_history(loaded.history, loaded.history_pool)

    out = tmp_path / "again.wsproj"
    save_project(out, ProjectData(document=ctrl.doc,
                                  history=ctrl.saved_history(),
                                  history_pool=ctrl.saved_history_pool()))
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert [e["text"] for e in raw["history_refs"]] == \
        [e["text"] for e in entries]
    assert len(raw["history_pool"]) == 4        # 池仍然去重，没有重复对象
    again = load_project(out)
    assert [e["text"] for e in again.history] == [e["text"] for e in entries]


def test_project_file_written_compact(tmp_path):
    """项目文件紧凑写：缩进空白能占文件三分之二（坐标一行一个数字）。"""
    doc = Document()
    doc.add(make_static_object([Stroke([(0.125, 0.25), (10.5, 20.25)])],
                               name="a"))
    path = tmp_path / "compact.wsproj"
    save_project(path, ProjectData(document=doc))
    text = path.read_text(encoding="utf-8")
    assert "\n" not in text
    assert len(text) == len(json.dumps(json.loads(text), ensure_ascii=False,
                                       separators=(",", ":")))


def test_history_pool_actually_shrinks_file(tmp_path):
    """重复快照的去重要有实际效果：多步微移动后文件远小于全量存储。"""
    doc = Document()
    objs = [make_static_object([Stroke([(0, 0), (10, 10)])], name=f"o{i}")
            for i in range(10)]
    for o in objs:
        doc.add(o)
    entries = []
    for step in range(15):
        doc.objects[step % 10].translate(0.5, 0.0)
        entries.append({"text": f"移动{step}", "doc": _snapshot(doc)})
    path = tmp_path / "many.wsproj"
    save_project(path, ProjectData(document=doc, history=entries))
    raw = json.loads(path.read_text(encoding="utf-8"))
    total_instances = sum(len(e["objects"]) for e in raw["history_refs"])
    # 15 步 × 10 对象 = 150 个实例，唯一版本 ≈ 10（初始）+ 15（每步动一个）
    assert total_instances == 150
    assert len(raw["history_pool"]) <= 25


def test_rebuild_history_skips_replay_preserves_meta_and_roundtrips(tmp_path):
    """rebuild_history 不重放全文档、保留对象 meta，且支持完整撤销/重做与再次保存。"""
    path, entries = _history_project(tmp_path)
    loaded = load_project(path)
    loaded.document.objects[0].meta["layout"] = {"sentinel": True}

    from writerstudio.ui.controller import DocumentController
    ctrl = DocumentController(loaded.document)
    signals = []
    ctrl.documentReplaced.connect(lambda: signals.append("replaced"))
    ctrl.rebuild_history(loaded.history, loaded.history_pool, emit_replaced=False)

    assert signals == []
    assert loaded.document.objects[0].meta.get("layout") == {"sentinel": True}
    assert ctrl.can_undo

    # 连续撤销两次再全部重做，应恢复到最初保存的最终位置
    ctrl.undo()
    ctrl.undo()
    prev = entries[1]["doc"]["objects"]
    assert [(o.name, tuple(o.transform.as_tuple())) for o in ctrl.doc.objects] == [
        (o["name"], tuple(o["transform"])) for o in prev
    ]
    ctrl.redo()
    ctrl.redo()
    assert [(o.name, tuple(o.transform.as_tuple())) for o in ctrl.doc.objects] == [
        (o.name, tuple(o.transform.as_tuple())) for o in loaded.document.objects
    ]

    # 直接另存不重排、不膨胀池
    out = tmp_path / "resaved.wsproj"
    save_project(out, ProjectData(document=ctrl.doc,
                                  history=ctrl.saved_history(),
                                  history_pool=ctrl.saved_history_pool()))
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert len(raw["history_pool"]) == 4


def test_regenerate_all_only_missing_policy():
    """only_missing=True 只补算缺笔画或缺 layout_box 的对象，已有结果直接跳过。"""
    from writerstudio.core.document import SourceSpec

    m = FontManager(user_font_dir="/nonexistent-xyz")
    doc = Document()
    obj_ready = make_text_object(
        TextSpec(text="AB", font_names=["futural"], size=10), m)
    obj_ready.meta["keep"] = "ok"

    obj_no_box = make_static_object([make_rect(0, 0, 5, 5)], name="旧文本")
    obj_no_box.source = SourceSpec(
        "text", {"text": "CD", "font_names": ["futural"], "size": 10})

    obj_empty = make_static_object([], name="空公式")
    obj_empty.source = SourceSpec("equation", {"latex": "x+1", "size": 6.0})

    doc.add(obj_ready)
    doc.add(obj_no_box)
    doc.add(obj_empty)
    proj = ProjectData(document=doc)

    n = regenerate_all(proj, m, only_missing=True)
    assert n == 2
    assert obj_ready.meta.get("keep") == "ok"
    assert "layout_box" in obj_no_box.source.data
    assert len(obj_empty.local_strokes) > 0


def test_load_project_native_split_matches_python(tmp_path):
    """Rust 切分 history_pool 路径与纯 Python 回退路径结果严格一致（含缩进与 \\uXXXX 转义）。"""
    from writerstudio import _native

    doc = Document()
    doc.add(make_static_object([Stroke([(0.0, 0.0), (5.0, 5.0)])], name="中文对象"))
    raw = project_to_data(ProjectData(document=doc))
    pool_obj = object_to_data(doc.objects[0])
    raw["history_pool"] = [pool_obj, "ignore-non-dict"]
    raw["history_refs"] = [{"text": "移动", "page": raw["doc"]["page"],
                            "objects": [0], "references": [], "metadata": {}}]

    # 测试带缩进 + ensure_ascii=True（包含 \uXXXX 转义）格式
    p = tmp_path / "escaped.wsproj"
    p.write_text(json.dumps(raw, ensure_ascii=True, indent=2), encoding="utf-8")

    _native.set_enabled(True)
    p_rust = load_project(p)
    _native.set_enabled(False)
    try:
        p_py = load_project(p)
    finally:
        _native.set_enabled(True)

    assert p_rust.history_pool == p_py.history_pool
    assert p_rust.history == p_py.history
    assert len(p_rust.document.objects) == len(p_py.document.objects)
    assert p_rust.document.objects[0].name == p_py.document.objects[0].name


def test_only_missing_regenerates_legacy_markdown_table_box():
    """only_missing=True 对含表格却缺 table_box 的旧 Markdown 对象补算框几何，纯文本 Markdown 跳过。"""
    from writerstudio.content.builder import make_markdown_object

    m = FontManager(user_font_dir="/nonexistent-xyz")
    md_tbl = make_markdown_object("| 甲 | 乙 |\n|---|---|\n| 1 | 2 |\n",
                                  m, font_names=["futural"])
    md_tbl.source.data.pop("table_box", None)

    md_plain = make_markdown_object("# 纯标题\n\n普通段落",
                                    m, font_names=["futural"])
    md_plain.meta["keep_plain"] = True

    doc = Document()
    doc.add(md_tbl)
    doc.add(md_plain)
    proj = ProjectData(document=doc)

    assert regenerate_all(proj, m, only_missing=True) == 1
    assert md_tbl.source.data.get("table_box") is not None
    assert md_plain.meta.get("keep_plain") is True


def test_load_project_rejects_corrupt_pool_item_and_normalizes_slash(tmp_path):
    """损坏 history_pool 项必须在打开时抛出 JSONDecodeError；含 \\/ 转义与 Python 逐字节一致。"""
    from writerstudio import _native

    bad = tmp_path / "corrupt_item.wsproj"
    bad.write_text(
        '{"format":"writerstudio-project","version":1,'
        '"doc":{"page":{},"objects":[]},'
        '"history_refs":[{"text":"t","page":{},"objects":[0],"references":[],"metadata":{}}],'
        '"history_pool":[{"a": BROKEN_TOKEN}]}',
        encoding="utf-8",
    )
    _native.set_enabled(True)
    with pytest.raises(json.JSONDecodeError):
        load_project(bad)

    slash = tmp_path / "slash.wsproj"
    slash.write_text(
        '{"format":"writerstudio-project","version":1,'
        '"doc":{"page":{},"objects":[]},'
        '"history_refs":[{"text":"t","page":{},"objects":[0],"references":[],"metadata":{}}],'
        '"history_pool":[{"url":"a\\/b"}]}',
        encoding="utf-8",
    )
    _native.set_enabled(True)
    sr = load_project(slash)
    _native.set_enabled(False)
    try:
        sp = load_project(slash)
    finally:
        _native.set_enabled(True)
    assert sr.history_pool == sp.history_pool == ['{"url":"a/b"}']


def test_rebuild_history_coalesces_undo_panel_refresh(qapp, tmp_path):
    """rebuild_history 重建 20 步历史时只触发常数次 indexChanged，且 UndoPanel 条目齐全。"""
    from writerstudio.ui.controller import DocumentController
    from writerstudio.ui.undo_panel import UndoPanel

    doc = Document()
    obj = make_static_object([Stroke([(0, 0), (10, 10)])], name="o")
    doc.add(obj)
    entries = []
    for i in range(20):
        obj.translate(1.0, 0.0)
        entries.append({"text": f"步骤 {i}", "doc": _snapshot(doc)})

    path = tmp_path / "many_steps.wsproj"
    save_project(path, ProjectData(document=doc, history=entries))
    loaded = load_project(path)

    ctrl = DocumentController(loaded.document)
    panel = UndoPanel(ctrl)
    seen = []
    ctrl.undo_stack.indexChanged.connect(lambda idx: seen.append(idx))

    ctrl.rebuild_history(loaded.history, loaded.history_pool, emit_replaced=False)
    assert len(seen) <= 2
    assert panel.list.count() == 21   # 「初始状态」+ 20 步
    panel.close()
