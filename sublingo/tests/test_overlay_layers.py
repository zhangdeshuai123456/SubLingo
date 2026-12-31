"""悬浮窗渲染层回归测试（v4 · 单窗口离屏渲染 + 字体规范）。

验证核心不变量：
  - 浅色/深色主题令牌按用户字体规范派生，正文与卡片对比度 ≥ 4.5；
  - ``scale_alpha`` 只缩放 alpha，不改变 RGB（透明度只作用于卡片材质层）；
  - 卡片位图留白足够，投影不会被位图边界截断；圆角外透明、卡面内不透明；
  - 顶栏三档简化阈值与命中测试（穿透 / 滑杆 / 字号 −＋ / 语言）；
  - 折行：行首标点悬挂、行尾开括号下移、英文按词折行；
  - 旧双窗口（colorkey / bg_layer / Tk 控件）符号已彻底移除；
  - 预乘 alpha（BGRA）字节正确；
  - v3 → v4 配置迁移（字号 points→px、默认色替换但保留自定义色、去掉旧顶栏高度）。
"""
import json
import os
import sys
import tempfile

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sublingo import overlay as O  # noqa: E402
from sublingo import overlay_render as R  # noqa: E402
from sublingo import runtime_config as RC  # noqa: E402


def test_light_theme_tokens_and_contrast():
    th = R.build_theme("#FFFFFF")
    assert th["dark"] is False
    assert th["text"] == (31, 35, 41)        # #1F2329
    assert th["text2"] == (100, 106, 115)    # #646A73
    assert th["text3"] == (143, 149, 158)    # #8F959E
    assert th["accent"] == (36, 91, 219)     # #245BDB
    for card_bg in (th["card_top"], th["card_bottom"]):
        assert R.contrast_ratio(th["text"], card_bg) >= 4.5, "主文字对比度不足"
        assert R.contrast_ratio(th["text2"], card_bg) >= 4.5, "次级文字对比度不足"
        assert R.contrast_ratio(th["accent"], card_bg) >= 4.5, "强调蓝对比度不足"
    # 浅色主题光晕应为白色（0% 背景时深色文字仍可读）
    assert th["halo"][:3] == (255, 255, 255)
    print("  [ok] 浅色主题令牌与对比度（≥4.5）")


def test_dark_theme_derived_from_bg():
    th = R.build_theme("#0B1320")
    assert th["dark"] is True
    assert R.contrast_ratio(th["text"], th["card_bottom"]) >= 4.5
    assert tuple(th["halo"][:3]) == (0, 0, 0)
    print("  [ok] 深色主题按背景亮度派生")


def test_scale_alpha_semantics():
    img = Image.new("RGBA", (4, 2), (10, 20, 30, 255))
    assert R.scale_alpha(img, 1.0) is img
    half = R.scale_alpha(img, 0.5)
    assert half.getchannel("A").getextrema() == (127, 127)
    assert half.convert("RGB").getpixel((0, 0)) == (10, 20, 30), "缩放 alpha 不应改变 RGB"
    zero = R.scale_alpha(img, 0.0)
    assert zero.getchannel("A").getextrema() == (0, 0)
    print("  [ok] scale_alpha 只缩放 alpha，0% 时完全透明")


def test_card_layer_geometry_and_shadow_margin():
    W, H, S = 400, 100, 1.0
    th = R.build_theme("#FFFFFF")
    M = int(round(R.SHADOW_M * S))
    card = R.render_card_layer(W, H, S, th, M)
    assert card.size == (W + 2 * M, H + 2 * M)
    assert card.mode == "RGBA"
    # 卡面内完全不透明
    assert card.getpixel((M + W // 2, M + H // 2))[3] == 255
    # 圆角外（位图角落）完全透明
    assert card.getpixel((0, 0))[3] == 0
    # 投影未触到位图边界：四边最外一行/列 alpha 应为 0（否则会出现硬切边）
    w, h = card.size
    for xy in [(x, 0) for x in range(w)] + [(x, h - 1) for x in range(w)] + \
              [(0, y) for y in range(h)] + [(w - 1, y) for y in range(h)]:
        assert card.getpixel(xy)[3] == 0, f"投影被位图边界截断于 {xy}"
    # 投影确实存在：卡片下沿外侧有半透明影
    assert 0 < card.getpixel((M + W // 2, M + H + 4))[3] < 255
    print("  [ok] 卡片位图尺寸、圆角透明与投影留白")


def test_chrome_layout_breakpoints_and_hit_test():
    S = 1.0
    fam = R.pick_ui_family([])
    # 宽屏：不透明度组与步进器都显示
    lay = R.chrome_layout(900, S, fam, "英语")
    assert lay["show_opacity"] and lay["show_stepper"]
    rects = lay["rects"]
    for name in ("pass", "slider", "fminus", "fplus", "lang"):
        r = rects[name]
        cx, cy = (r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0
        assert R.hit_test(lay, cx, cy) == name, f"{name} 命中测试失败"
    # 控件互不重叠且都在卡片宽度内
    xs = sorted((rects[n][0], rects[n][2], n) for n in ("pass", "slider", "fminus", "fplus", "lang"))
    for (_, x1, n1), (x0, _, n2) in zip(xs, xs[1:]):
        assert x1 <= x0, f"{n1} 与 {n2} 重叠"
    assert lay["M"] < rects["lang"][0] and rects["pass"][2] < lay["M"] + 900
    # 中等宽度：隐藏不透明度组，保留步进器
    mid = R.chrome_layout(450, S, fam, "英语")
    assert mid["show_stepper"] and not mid["show_opacity"]
    assert "slider" not in mid["rects"]
    # 窄宽度：步进器也隐藏，只剩语言与穿透
    narrow = R.chrome_layout(340, S, fam, "英语")
    assert not narrow["show_stepper"] and not narrow["show_opacity"]
    assert "stepper" not in narrow["rects"] and "lang" in narrow["rects"] and "pass" in narrow["rects"]
    print("  [ok] 顶栏三档阈值、控件不重叠、命中测试")


def test_wrap_text_punctuation_and_words():
    class _FakeFont:
        pass

    def measure(s):
        return len(s) * 10.0

    # 行首标点悬挂：10 字刚好占满一行，句号不能单独落到下一行
    lines = R.wrap_text("一二三四五六七八九十。", _FakeFont(), 100, 0, measure=measure)
    assert lines == ["一二三四五六七八九十。"], lines
    # 行尾开括号下移：不能停留在上一行末尾
    lines = R.wrap_text("一二三四（五六", _FakeFont(), 50, 0, measure=measure)
    assert lines == ["一二三四", "（五六"], lines
    # 英文按词折行，不把单词拦腰切开
    lines = R.wrap_text("hello world", _FakeFont(), 60, 0, measure=measure)
    assert lines == ["hello", "world"], lines
    # 单个超长英文词：按字符硬切，不溢出
    lines = R.wrap_text("abcdefghijkl", _FakeFont(), 40, 0, measure=measure)
    assert all(measure(ln) <= 40 for ln in lines) and "".join(lines) == "abcdefghijkl"
    print("  [ok] 折行：标点悬挂、开括号下移、英文按词/硬切")


def test_premultiply_bgra():
    data = O._premultiply_bgra(Image.new("RGBA", (2, 1), (200, 100, 50, 128)))
    px = list(data[:4])
    # BGRA 顺序、RGB 已预乘 alpha（四舍五入），alpha 保持原值
    assert px[3] == 128
    exp_b = int(round(50 * 128 / 255.0))
    exp_g = int(100 * 128 / 255.0)
    exp_r = int(200 * 128 / 255.0)
    for got, exp in zip(px[:3], (exp_b, exp_g, exp_r)):
        assert abs(got - exp) <= 1, (px, exp_b, exp_g, exp_r)
    zero = list(O._premultiply_bgra(Image.new("RGBA", (1, 1), (255, 255, 255, 0))))[:4]
    assert zero == [0, 0, 0, 0]
    print("  [ok] 预乘 alpha（BGRA）字节")


def test_legacy_dual_window_removed():
    for name in ("C_CHROMA_KEY", "C_STAGE", "C_STAGE_TEXT", "C_STAGE_SRC", "C_TEXT", "C_MUTED",
                 "C_ACCENT", "C_WARN", "C_HEADER", "_colorref", "OpacitySlider"):
        assert not hasattr(O, name), f"旧双窗口符号仍存在: {name}"
    for name in ("_stack_layers", "_layers_out_of_order", "_ensure_layers_stacked", "_get_bg_hwnd"):
        assert not hasattr(O.SubtitleOverlay, name), f"旧双窗口方法仍存在: {name}"
    assert O.DEFAULT_FONT_SIZE == 32
    assert O.DEFAULT_FONT_FAMILY == "MiSans"
    print("  [ok] 旧双窗口方案已移除，v4 默认值正确")


def test_v3_to_v4_config_migration():
    tmpdir = tempfile.mkdtemp(prefix="subl_")
    path = os.path.join(tmpdir, "config.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "ui_version": 3, "font_size": 18, "font_family": "Microsoft YaHei",
            "bg_color": "#0B1320", "text_color": "#F4F8FE", "source_color": "#9AAEC8",
            "opacity": 1.0, "show_source": False, "window_width": 911, "window_height": 112,
            "auto_height": True, "caption_anim": True, "source_lang": "en", "translate_enabled": True,
        }, f)
    rc = RC.RuntimeConfig(path=path)
    d = rc.all()
    assert d["ui_version"] == RC.OVERLAY_UI_VERSION == 7
    assert d["font_size"] == 24, "18pt × 4/3 = 24px"
    assert d["font_family"] == "MiSans"
    assert d["bg_color"] == "#FFFFFF" and d["text_color"] == "#1F2329" and d["source_color"] == "#646A73"
    assert d["window_height"] == 112 - 35, "去掉旧常驻顶栏高度"
    assert d["show_source"] is False and d["window_width"] == 911
    # 自定义配色不被迁移覆盖
    path2 = os.path.join(tmpdir, "custom.json")
    with open(path2, "w", encoding="utf-8") as f:
        json.dump({"ui_version": 3, "font_size": 18, "bg_color": "#123456", "text_color": "#ABCDEF",
                   "source_color": "#9AAEC8", "window_height": 112}, f)
    d2 = RC.RuntimeConfig(path=path2).all()
    assert d2["bg_color"] == "#123456" and d2["text_color"] == "#ABCDEF"
    assert d2["source_color"] == "#646A73", "沿用 v3 默认色的项应迁移到 v4 默认色"
    assert d2["font_size"] == 24 and d2["window_height"] == 77
    print("  [ok] v3 → v4 配置迁移（默认色替换 / 自定义保留 / 字号换算 / 高度修正）")


if __name__ == "__main__":
    tests = [
        test_light_theme_tokens_and_contrast,
        test_dark_theme_derived_from_bg,
        test_scale_alpha_semantics,
        test_card_layer_geometry_and_shadow_margin,
        test_chrome_layout_breakpoints_and_hit_test,
        test_wrap_text_punctuation_and_words,
        test_premultiply_bgra,
        test_legacy_dual_window_removed,
        test_v3_to_v4_config_migration,
    ]
    for t in tests:
        print(f"RUN {t.__name__}")
        t()
    print(f"ALL_PASS ({len(tests)} tests)")