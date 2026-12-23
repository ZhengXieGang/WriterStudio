"""文本框宽度自动换行（frame_width）与 text_index 映射测试。"""

from __future__ import annotations

import pytest

from writerstudio.fonts.builder import TextSpec, render_text
from writerstudio.fonts.hershey import parse_hershey_jhf
from writerstudio.fonts.layout import DIR_V_RL, layout_text, TextStyle
from writerstudio.fonts.model import FontFamily, Glyph

HERSHEY = "writerstudio/fonts/builtin/hershey/futural.jhf"


@pytest.fixture(scope="module")
def latin_font():
    return parse_hershey_jhf(HERSHEY, name="futural")


def _cjk_font() -> FontFamily:
    """合成 CJK 字库：每字 10×10 单位方框墨迹 + 一字宽步距。"""
    def box(ch):
        return Glyph(ch, [[(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]],
                     advance=10.0)
    glyphs = {ch: box(ch) for ch in "我们都是追梦人书写美好未来，。"}
    glyphs[" "] = Glyph(" ", [], advance=5.0)
    return FontFamily(name="cjk-test", kind="test", units_per_em=10.0,
                      glyphs=glyphs)


def test_no_wrap_by_default(latin_font):
    spec = TextSpec(text="abc def ghi", font_names=["futural"])
    lay = render_text(spec, [latin_font])
    assert len(lay.lines) == 1


def test_wrap_respects_width_and_breaks_at_words(latin_font):
    text = "the quick brown fox jumps over the lazy dog"
    spec = TextSpec(text=text, font_names=["futural"], frame_width=45.0)
    lay = render_text(spec, [latin_font])
    assert len(lay.lines) > 1
    prev = -1
    for c in lay.chars:
        assert c.text_index > prev
        prev = c.text_index
    for ln in lay.lines:
        vis = [c for c in ln.chars if c.char not in " \t"]
        if vis:
            right = max(c.origin[0] + c.advance for c in vis)
            assert right <= 45.0 + 1e-6 or len(vis) == 1
        assert ln.width <= 45.0 + 1e-6 or len(vis) <= 1
        # 断行发生在空格边界：每行不以空格开头
        assert not ln.text.startswith(" ")
        for c in ln.chars:
            assert text[c.text_index] == c.char


def test_wrap_cjk_no_closing_punct_at_line_head():
    fam = _cjk_font()
    text = "我们都是追梦人，书写美好未来。"
    spec = TextSpec(text=text, font_names=["cjk-test"],
                    frame_width=4.0 * 10.0, size=10.0)
    lay = render_text(spec, [fam])
    assert len(lay.lines) > 1
    for ln in lay.lines:
        assert not ln.text.startswith("，")
        assert not ln.text.startswith("。")
        for c in ln.chars:
            assert text[c.text_index] == c.char


def test_wrap_center_alignment_keeps_lines_centered(latin_font):
    spec = TextSpec(text="the quick brown fox jumps over the lazy dog",
                    font_names=["futural"], frame_width=45.0, align="center")
    lay = render_text(spec, [latin_font])
    assert len(lay.lines) > 1
    for ln in lay.lines:
        assert ln.x_start == pytest.approx((45.0 - ln.width) / 2.0)
        assert ln.x_start >= -1e-6
        assert ln.x_start + ln.width <= 45.0 + 1e-6

    spec_r = TextSpec(text="the quick brown fox jumps over the lazy dog",
                      font_names=["futural"], frame_width=45.0, align="right")
    lay_r = render_text(spec_r, [latin_font])
    assert len(lay_r.lines) > 1
    for ln in lay_r.lines:
        assert ln.x_start == pytest.approx(45.0 - ln.width)
        assert ln.x_start >= -1e-6
        assert ln.x_start + ln.width <= 45.0 + 1e-6


def test_text_index_includes_newlines(latin_font):
    text = "ab\ncd"
    spec = TextSpec(text=text, font_names=["futural"])
    lay = render_text(spec, [latin_font])
    assert len(lay.lines) == 2
    assert lay.chars[0].text_index == 0
    assert lay.chars[1].text_index == 1
    assert lay.chars[2].text_index == 3
    assert lay.chars[3].text_index == 4


def test_vertical_layout_carries_text_index():
    fam = _cjk_font()
    text = "我们\n追梦"
    lay = layout_text(text, [fam],
                      TextStyle(size=10.0, direction=DIR_V_RL),
                      origin=(0.0, 0.0))
    assert len(lay.lines) == 2
    for ln in lay.lines:
        for c in ln.chars:
            assert text[c.text_index] == c.char


def test_frame_box_present_for_wrapped_text(latin_font):
    spec = TextSpec(text="the quick brown fox jumps over the lazy dog",
                    font_names=["futural"], frame_width=45.0)
    lay = render_text(spec, [latin_font])
    from writerstudio.fonts.layout import frame_box
    box = frame_box(lay)
    assert box is not None
    x0, y_top, x1, y_bottom = box
    assert x0 == 0.0
    assert x1 == pytest.approx(45.0)
    assert y_top > y_bottom


def test_wrap_cjk_fills_line_before_breaking_issue_19(latin_font):
    """Issue #19：中文/混排自动换行应填满当前行再断行，不因过早回退留下大块空白。"""
    def _box(ch: str) -> Glyph:
        return Glyph(ch, [[(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]], advance=10.0)

    cjk_chars = "一二三四五六七八九十甲乙丙丁测试大大，。（）"
    glyphs = {ch: _box(ch) for ch in cjk_chars}
    glyphs[" "] = Glyph(" ", [], advance=5.0)
    fam = FontFamily(name="cjk-wrap", kind="test", units_per_em=10.0, glyphs=glyphs)

    # 纯中文：每字 10mm，框宽 56.33mm -> 应排满 5 字（留白 6.33mm < 10mm）
    lay_cn = layout_text(
        "一二三四五六七八九十甲乙丙丁",
        [fam],
        TextStyle(size=10.0, frame_width=56.33),
    )
    assert [ln.text for ln in lay_cn.lines] == ["一二三四五", "六七八九十", "甲乙丙丁"]

    # 刚好容纳 4 字（40mm）时精确排 4 字/行
    lay_exact = layout_text(
        "一二三四五六七八",
        [fam],
        TextStyle(size=10.0, frame_width=40.0),
    )
    assert [ln.text for ln in lay_exact.lines] == ["一二三四", "五六七八"]

    # 复现 Issue #19 混排文本：111232(37.5mm) + 大(10mm) = 47.5mm <= 56.33mm
    lay_mix = layout_text(
        "测试111232大大测试111232大大测试11123\n2大大",
        [latin_font, fam],
        TextStyle(size=10.0, frame_width=56.33),
    )
    assert [ln.text for ln in lay_mix.lines] == [
        "测试",
        "111232大",
        "大测试",
        "111232大",
        "大测试",
        "11123",
        "2大大",
    ]
    assert 56.33 - lay_mix.lines[1].width < 10.0
    for ln in lay_mix.lines[:-1]:
        assert ln.width <= 56.33 + 1e-6

    # 正 char_spacing 时末字不计入多余字距（4*10 + 3*2 = 46mm <= 46.0mm）
    lay_cs = layout_text(
        "一二三四五六七八",
        [fam],
        TextStyle(size=10.0, char_spacing=2.0, frame_width=46.0),
    )
    assert [ln.text for ln in lay_cs.lines] == ["一二三四", "五六七八"]

    # 避头尾规则依然有效
    lay_punct = layout_text(
        "一二三四五，六七八（九）十",
        [fam],
        TextStyle(size=10.0, frame_width=50.0),
    )
    for ln in lay_punct.lines:
        assert not ln.text.startswith("，")
        assert not ln.text.endswith("（")

    # 行尾空格不占视觉行宽，不得把已放下的「四」挤到下一行
    lay_space = layout_text(
        "一二三四 五六",
        [fam],
        TextStyle(size=10.0, frame_width=40.0),
    )
    assert [ln.text for ln in lay_space.lines] == ["一二三四 ", "五六"]
    assert lay_space.lines[0].width == pytest.approx(40.0)
    assert not lay_space.lines[1].text.startswith(" ")
