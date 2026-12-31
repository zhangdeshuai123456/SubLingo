# -*- coding: utf-8 -*-
"""悬浮字幕窗的离屏渲染层（PIL）。

把整窗（柔和投影 + 圆角卡片 + 顶栏控制条 + 字幕）画进一张 RGBA 位图，由 overlay.py
用 ``UpdateLayeredWindow`` 一次性提交给 Windows。相比 Tk 控件的双层窗口 + colorkey：

  - 任意圆角、柔和阴影、发丝描边，形状与图标用 2× 超采样后 LANCZOS 回落做抗锯齿；
  - 所有坐标按 DPI 缩放系数 S（物理/96）计算，高 DPI 下文字与形状都是 1:1 物理像素；
  - 透明度只乘在“卡片材质层”的 alpha 上，文字与控制条始终保持 100% 不透明。

坐标约定：调用方把逻辑像素（如配置中的 window_width/height/font_size）乘 S 后传入，
本模块所有尺寸、坐标均为物理像素。
"""
from __future__ import annotations

import os
import re
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# ===== 字体规范（用户给定） =====
# 以苹方打头逐级回退；不写 -apple-system / BlinkMacSystemFont（Windows 上会先命中去 Segoe UI）。
FONT_STACK = [
    "PingFang SC", "Hiragino Sans GB", "HarmonyOS Sans SC", "MiSans",
    "Noto Sans SC", "Noto Sans CJK SC", "Source Han Sans SC",
    "Segoe UI Variable Text", "Segoe UI", "Roboto",
    "Microsoft YaHei UI", "Microsoft YaHei", "Helvetica Neue", "Arial",
]

W_REGULAR = 400
W_MEDIUM = 500
W_SEMIBOLD = 600
W_BOLD = 700

# ===== 布局常量（逻辑 px，绘制时乘 S） =====
SHADOW_M = 32          # 卡片四周留给投影的透明边（须 ≥ 偏移 + 3σ，避免阴影被位图边界截断）
CARD_RADIUS = 20       # 卡片圆角
CHROME_H = 42          # 顶栏控制条高度
PILL_H = 28            # 顶栏药丸控件高度
CAPTION_PAD_X = 28     # 字幕左右内边距
CAPTION_PAD_Y = 18     # 字幕上下内边距（也是自动高度时的留白）
CAPTION_PREV_RATIO = 0.70   # 上文句字号相对主句比例（32 → 约 22px，略大以保证可读）
CAPTION_PREV_MIN_FONT = 14  # 上文句最小字号（逻辑 px）
CAPTION_PREV_MAX_FONT = 28  # 上文句最大字号（逻辑 px）
CAPTION_PREV_GAP = 9        # 上文句之间的垂直间距
CAPTION_PREV_MAIN_GAP = 15  # 上文区与当前句之间的间距（中间有细分隔线）
HIT_EDGE = 7           # 缩放热区：边缘宽度
HIT_CORNER = 16        # 缩放热区：四角尺寸

# 顶栏三档简化：宽度不足时依次隐藏滑杆与步进器（逻辑 px 阈值）
SHOW_OPACITY_MIN_W = 500
SHOW_STEPPER_MIN_W = 372

# ===== 配色令牌 =====
_LIGHT_THEME = {
    "text": (31, 35, 41),         # #1F2329 主文字
    "text2": (100, 106, 115),     # #646A73 次级文字
    "text3": (143, 149, 158),     # #8F959E 辅助/占位
    "accent": (36, 91, 219),      # #245BDB 强调蓝
    "accent_soft": (234, 241, 255),        # #EAF1FF
    "accent_soft_hover": (220, 231, 255),  # #DCE7FF
    "surface": (242, 243, 245),            # #F2F3F5
    "surface_hover": (232, 234, 238),      # #E8EAEE
    "surface_press": (222, 225, 230),      # #DEE1E6
    "track": (229, 230, 235),              # #E5E6EB
    "knob": (255, 255, 255),
    "knob_border": (201, 205, 212),
    "dot_ok": (52, 199, 89),               # #34C759
    "dot_warn": (255, 159, 10),            # #FF9F0A
    "dot_idle": (199, 203, 209),           # #C7CBD1
    "dot_pulse": (172, 190, 240),
    "border": (31, 35, 41, 30),
    "shadow": 44,
    "halo": (255, 255, 255, 235),
    "on_accent": (255, 255, 255),
    "bottom_tint": (225, 231, 242),
}

_DARK_THEME = {
    "text": (245, 245, 247),
    "text2": (161, 161, 166),
    "text3": (110, 110, 117),
    "accent": (10, 132, 255),      # #0A84FF
    "accent_soft": (22, 48, 90),
    "accent_soft_hover": (30, 62, 112),
    "surface": (44, 44, 49),
    "surface_hover": (56, 56, 62),
    "surface_press": (66, 66, 73),
    "track": (58, 58, 65),
    "knob": (245, 245, 247),
    "knob_border": (110, 110, 118),
    "dot_ok": (48, 209, 88),
    "dot_warn": (255, 159, 10),
    "dot_idle": (99, 99, 102),
    "dot_pulse": (58, 92, 148),
    "border": (255, 255, 255, 26),
    "shadow": 120,
    "halo": (0, 0, 0, 210),
    "on_accent": (255, 255, 255),
    "bottom_tint": (0, 0, 0),
}


def hex_to_rgb(color, default=(31, 35, 41)):
    """#RGB / #RRGGBB → (r, g, b)。非法值返回 default。"""
    try:
        c = str(color).strip().lstrip("#")
        if len(c) == 3:
            c = "".join(ch * 2 for ch in c)
        if len(c) != 6:
            return tuple(default)
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return tuple(default)


def _mix(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


mix_rgb = _mix


def _luma(rgb):
    r, g, b = rgb
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0


def contrast_ratio(c1, c2):
    """WCAG 对比度（c1/c2 为 (r,g,b)）。"""
    def lin(v):
        v = v / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    def L(c):
        return 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2])

    l1, l2 = L(c1), L(c2)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def build_theme(bg_hex):
    """根据用户配置的背景色派生整套配色：浅色（近 Apple 浅色面板）或深色。"""
    bg = hex_to_rgb(bg_hex, (255, 255, 255))
    dark = _luma(bg) < 0.42
    th = dict(_DARK_THEME if dark else _LIGHT_THEME)
    th["dark"] = dark
    th["bg"] = bg
    if dark:
        th["card_top"] = _mix(bg, (255, 255, 255), 0.08)
        th["card_bottom"] = _mix(bg, (0, 0, 0), 0.12)
    else:
        th["card_top"] = _mix(bg, (255, 255, 255), 0.65)
        th["card_bottom"] = _mix(bg, th["bottom_tint"], 0.35)
    return th


# ===== 字体册 =====
class FontBook:
    """枚举系统已安装字体（注册表 Fonts 键）并按字重解析字体文件。

    只有 400 一个字重的字体族（如 MiSans Regular、雅黑没有 500/600 时）通过
    FreeType 描边（stroke）近似 500/600 的视觉重量；可变字体（Noto Sans SC VF）
    直接设置 wght 轴取真实字重。
    """

    _WEIGHT_SUFFIX = (
        (" black", 900), (" heavy", 900), (" bold", 700), (" semibold", 600),
        (" demibold", 600), (" medium", 500), (" regular", 400), (" light", 300),
        (" semilight", 350), (" extralight", 200), (" thin", 100),
        ("-black", 900), ("-heavy", 900), ("-bold", 700), ("-semibold", 600),
        ("-medium", 500), ("-regular", 400), ("-light", 300), ("-thin", 100),
    )

    def __init__(self):
        self._reg = {}          # (family_lower, weight) -> path
        self._vf = {}           # path -> bool（是否可变字体，缓存）
        self._cache = {}        # (path, size, weight, vf_wght) -> (font, stroke_px)
        self._families = set()
        self._load_registry()

    def _load_registry(self):
        try:
            import winreg
            key = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                i = 0
                while True:
                    try:
                        name, val, _ = winreg.EnumValue(k, i)
                        i += 1
                    except OSError:
                        break
                    if not isinstance(val, str) or not val:
                        continue
                    clean = re.sub(r"\s*\((TrueType|OpenType|All res)\)\s*$", "", name, flags=re.I)
                    for part in [p.strip() for p in clean.split("&")]:
                        w, fam = W_REGULAR, part
                        low = part.lower()
                        for suf, wt in self._WEIGHT_SUFFIX:
                            if low.endswith(suf):
                                w, fam = wt, part[:-len(suf)].strip()
                                break
                        windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or ""
                        path = val if os.path.isabs(val) else os.path.join(
                            windir, "Fonts", val)
                        if os.path.isfile(path):
                            self._reg.setdefault((fam.lower(), w), path)
                            self._families.add(fam.lower())
        except Exception:
            pass
        # 常见兜底（注册表缺失时也能用）
        windir = os.path.join(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or "", "Fonts")
        for key, fn in ((("microsoft yahei", 400), "msyh.ttc"), (("microsoft yahei", 700), "msyhbd.ttc"),
                        (("segoe ui", 400), "segoeui.ttf"), (("segoe ui", 600), "seguisb.ttf"),
                        (("arial", 400), "arial.ttf"), (("arial", 700), "arialbd.ttf")):
            if key not in self._reg:
                p = os.path.join(windir, fn)
                if os.path.isfile(p):
                    self._reg.setdefault(key, p)
                    self._families.add(key[0])

    def has_family(self, family):
        return (family or "").lower() in self._families

    def path_for(self, family, weight):
        fam = (family or "").lower()
        if weight >= 700:
            order = [700, 600, 500, 400]
        elif weight >= 600:
            order = [600, 500, 700, 400]
        elif weight >= 500:
            order = [500, 400, 600]
        else:
            order = [400, 500, 300]
        for w in order:
            p = self._reg.get((fam, w))
            if p:
                return p, w
        return None, None

    def _is_vf(self, path):
        if path not in self._vf:
            is_vf = False
            try:
                f = ImageFont.truetype(path, 16)
                axes = f.get_variation_axes()
                is_vf = any((a.get("name") or b"") in (b"Weight", b"wght") for a in axes) if axes else False
            except Exception:
                is_vf = False
            self._vf[path] = is_vf
        return self._vf[path]

    def get(self, family, size_px, weight=W_REGULAR, fallback=None):
        """返回 (font, stroke_px)。stroke_px 用于无该字重文件时的“伪字重”。"""
        size_px = max(1, int(round(size_px)))
        weight = int(weight)
        path, actual = self.path_for(family, weight)
        if not path and fallback:
            path, actual = self.path_for(fallback, weight)
        if not path:
            # 配置里的字体族当前系统未安装（如 Mac 的苹方、未装 MiSans）：按字体规范栈逐级回退
            for cand in FONT_STACK:
                path, actual = self.path_for(cand, weight)
                if path:
                    break
        if not path:
            key = ("default", size_px, 0, 0)
            if key not in self._cache:
                try:
                    f = ImageFont.load_default(size_px)
                except Exception:
                    f = ImageFont.load_default()
                self._cache[key] = (f, 0)
            return self._cache[key]

        if self._is_vf(path):
            vf_w = max(100, min(900, weight))
            key = (path, size_px, weight, vf_w)
            if key not in self._cache:
                f = ImageFont.truetype(path, size_px)
                try:
                    f.set_variation_by_axes([vf_w])
                except Exception:
                    pass
                self._cache[key] = (f, 0)
            return self._cache[key]

        # 精确字重或接近的近似：400/500 不做伪粗体；>=600 缺字重时在常规体上加描边
        stroke = 0
        if actual is not None and actual < weight and weight >= 600:
            if weight >= 700 and actual <= 400:
                stroke = max(1, int(round(size_px * 0.052)))
            else:
                stroke = max(1, int(round(size_px * 0.040)))
        key = (path, size_px, actual or 0, stroke)
        if key not in self._cache:
            self._cache[key] = (ImageFont.truetype(path, size_px), stroke)
        return self._cache[key]

    def measure(self, family, size_px, weight, text, fallback=None):
        f, stroke = self.get(family, size_px, weight, fallback)
        try:
            return f.getlength(text) + (stroke if text else 0)
        except Exception:
            return len(text) * size_px


_fontbook = None


def fontbook():
    global _fontbook
    if _fontbook is None:
        _fontbook = FontBook()
    return _fontbook


def pick_ui_family(families, fallback_family="Microsoft YaHei"):
    """按用户给定的字体栈，从当前系统可用字体族中选第一个命中项。"""
    fb = fontbook()
    avail = {str(f).lower(): str(f) for f in (families or [])}
    for name in FONT_STACK:
        if name.lower() in avail and fb.has_family(name):
            return name
    for name in FONT_STACK:
        if fb.has_family(name):
            return name
    if fb.has_family(fallback_family):
        return fallback_family
    return "Segoe UI"


# ===== 文本换行 =====
_NO_LINE_START = set("，。、；：！？）》」』】”’…—·%,.;:!?)]}")
_NO_LINE_END = set("（《「『【“‘([{")


def wrap_text(text, font, max_w, stroke=0, measure=None):
    """折行：英文按词断、中文按字断；行首禁则标点悬挂在上一行末尾。"""
    if not text:
        return []
    measure = measure or font.getlength
    # 把连续的英文/数字/常见词内符号作为一个整体 token
    tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9'’\-_/@&\.%]*|\s+|.", text)
    lines = []
    cur = ""
    for tok in tokens:
        if tok == "\n":
            lines.append(cur.rstrip())
            cur = ""
            continue
        if not cur and tok.isspace():
            continue
        # 单个超长英文词（无空格）：按字符硬切，避免溢出卡片
        if not cur and len(tok) > 1 and measure(tok) + stroke > max_w:
            chunk = ""
            for ch in tok:
                if chunk and measure(chunk + ch) + stroke > max_w:
                    lines.append(chunk)
                    chunk = ch
                else:
                    chunk += ch
            cur = chunk
            continue
        trial = cur + tok
        if measure(trial) + stroke <= max_w or not cur:
            cur = trial
            continue
        if len(tok) == 1 and tok in _NO_LINE_START and cur.strip():
            cur = trial  # 标点悬挂，不另起一行
            continue
        # 行尾是开括号/引号时，把它一起挪到下一行
        carry = ""
        stripped = cur.rstrip()
        while stripped and stripped[-1] in _NO_LINE_END and len(stripped) > 1:
            carry = stripped[-1] + carry
            stripped = stripped[:-1]
        lines.append(stripped)
        cur = (carry + tok).lstrip()
    if cur.strip() or not lines:
        lines.append(cur.rstrip())
    return lines


# ===== 几何：顶栏控件布局（均为物理像素） =====
def _px(S):
    return lambda v: max(1, int(round(v * S)))


def chrome_layout(W, S, family, lang_label):
    """按卡片宽度计算顶栏各控件矩形。返回 dict（坐标为整窗位图坐标，含左上投影边）。"""
    fb = fontbook()
    p = _px(S)
    M = p(SHADOW_M)
    cy = M + p(CHROME_H) // 2
    h = p(PILL_H)
    top, bot = cy - h // 2, cy + h // 2
    wl = W / float(S)

    show_opacity = wl >= SHOW_OPACITY_MIN_W
    show_stepper = wl >= SHOW_STEPPER_MIN_W

    # 左侧：品牌 + 状态
    bx = M + p(16)
    brand = (bx, cy - p(10), bx + p(20), cy + p(10))
    dot_x = brand[2] + p(12)
    dot_r = p(3.5)
    status_x = dot_x + dot_r + p(7)

    right = M + W - p(14)
    rects = {}

    # 穿透 pill
    tw_pass = fb.measure(family, p(13), W_MEDIUM, "穿透")
    pw = int(round(tw_pass)) + p(22)
    rects["pass"] = (right - pw, top, right, bot)
    x = right - pw - p(10)

    # 不透明度：图标 + 滑杆 + 数值
    if show_opacity:
        val_w = p(34)
        rects["opacity_value"] = (x - val_w, top, x, bot)
        x -= val_w + p(6)
        sw = p(74)
        tx1 = x
        tx0 = tx1 - sw
        rects["slider_track"] = (tx0, cy - p(1.5), tx1, cy + p(1.5))
        rects["slider"] = (tx0 - p(8), cy - p(12), tx1 + p(8), cy + p(12))
        x = tx0 - p(6)
        icon_r = p(6.5)
        ix = x - 2 * icon_r
        rects["opacity_icon"] = (ix, cy - icon_r, ix + 2 * icon_r, cy + icon_r)
        x = ix - p(10)

    # 字号步进器
    if show_stepper:
        seg_w, mid_w = p(26), p(34)
        sx1 = x
        sx0 = sx1 - (seg_w * 2 + mid_w)
        rects["stepper"] = (sx0, top, sx1, bot)
        rects["fminus"] = (sx0, top, sx0 + seg_w, bot)
        rects["fmid"] = (sx0 + seg_w, top, sx0 + seg_w + mid_w, bot)
        rects["fplus"] = (sx1 - seg_w, top, sx1, bot)
        x = sx0 - p(8)

    # 语言 pill
    tw_lang = fb.measure(family, p(13), W_MEDIUM, lang_label or "")
    chev = p(9)
    lw = int(round(tw_lang)) + p(3) + chev + p(22)
    rects["lang"] = (x - lw, top, x, bot)
    rects["_lang_text_x"] = x - lw + p(11)
    rects["_lang_chevron_x"] = x - p(11) - chev // 2 - p(1)
    rects["_x_end"] = x - lw

    return {
        "cy": cy, "h": h, "top": top, "bot": bot,
        "brand": brand, "dot": (dot_x, cy, dot_r), "status_x": status_x,
        "rects": rects, "show_opacity": show_opacity, "show_stepper": show_stepper,
        "M": M, "W": W,
    }


def hit_test(layout, x, y):
    """命中测试：返回控件名或 None（lang / fminus / fplus / pass / slider）。"""
    rects = layout.get("rects") or {}
    for name in ("pass", "slider", "fminus", "fplus", "lang"):
        r = rects.get(name)
        if r and r[0] <= x <= r[2] and r[1] <= y <= r[3]:
            return name
    return None


# ===== 图层绘制 =====
def render_card_layer(W, H, S, theme, M=None):
    """卡片材质层：柔和投影 + 圆角渐变卡面 + 发丝描边。返回 RGBA (W+2M, H+2M)。"""
    p = _px(S)
    M = p(SHADOW_M) if M is None else int(M)
    bw, bh = W + 2 * M, H + 2 * M
    f = 2
    bw2, bh2 = bw * f, bh * f
    r2 = p(CARD_RADIUS) * f
    x0, y0, x1, y1 = M * f, M * f, (M + W) * f - 1, (M + H) * f - 1

    layer = Image.new("RGBA", (bw2, bh2), (0, 0, 0, 0))
    # 1) 投影：向下偏移、高斯模糊
    smask = Image.new("L", (bw2, bh2), 0)
    off = p(5) * f
    ImageDraw.Draw(smask).rounded_rectangle([x0, y0 + off, x1, y1 + off], radius=r2, fill=255)
    smask = smask.filter(ImageFilter.GaussianBlur(p(9) * f / 2.0))
    shadow = Image.new("RGBA", (bw2, bh2), (0, 0, 0, 0))
    strength = theme.get("shadow", 44)
    shadow.putalpha(smask.point(lambda v: int(v * strength / 255.0)))
    layer = Image.alpha_composite(layer, shadow)

    # 2) 卡面：竖向渐变 + 圆角蒙版
    mask = Image.new("L", (bw2, bh2), 0)
    ImageDraw.Draw(mask).rounded_rectangle([x0, y0, x1, y1], radius=r2, fill=255)
    top, bottom = theme["card_top"], theme["card_bottom"]
    grad = Image.new("RGB", (1, bh2))
    gp = grad.load()
    for yy in range(bh2):
        t = min(1.0, max(0.0, (yy - y0) / max(1.0, float(y1 - y0))))
        gp[0, yy] = _mix(top, bottom, t)
    grad = grad.resize((bw2, bh2), Image.BILINEAR).convert("RGBA")
    grad.putalpha(mask)
    layer = Image.alpha_composite(layer, grad)

    # 3) 发丝描边（1 物理 px * S 的视觉线宽）
    d = ImageDraw.Draw(layer)
    bw_px = max(1, p(1) * f)
    inset = bw_px // 2
    d.rounded_rectangle([x0 + inset, y0 + inset, x1 - inset, y1 - inset],
                        radius=max(1, r2 - inset), outline=theme["border"], width=bw_px)
    return layer.resize((bw, bh), Image.LANCZOS)


def render_chrome_layer(W, H, S, theme, layout, state, ui_family):
    """顶栏控制条图层（只画卡片上方 band，返回 RGBA (W+2M, M+CHROME_H)）。"""
    fb = fontbook()
    p = _px(S)
    M = layout["M"]
    band_h = M + p(CHROME_H)
    bw = W + 2 * M
    f = 2
    img = Image.new("RGBA", (bw * f, band_h * f), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def q(v):
        return int(round(v * f))

    def rrect(r, radius, fill=None, outline=None, width=0):
        d.rounded_rectangle([q(r[0]), q(r[1]), q(r[2]), q(r[3])], radius=q(radius),
                            fill=fill, outline=outline, width=q(width) if width else 0)

    def txt(xy, s_txt, size_px, fill, weight=W_REGULAR, anchor="lm", stroke=0):
        font, auto_stroke = fb.get(ui_family, size_px * f, weight)
        st = max(stroke, auto_stroke)
        d.text((q(xy[0]), q(xy[1])), s_txt, font=font, fill=fill, anchor=anchor,
               stroke_width=st if st else 0, stroke_fill=fill if st else None)

    hover = state.get("hover")
    pressed = state.get("pressed")
    slider_active = state.get("slider_active", False)
    pass_on = state.get("pass_on", False)
    lang_open = state.get("lang_open", False)
    cy = layout["cy"]
    h = layout["h"]
    ph = h // 2
    rects = layout["rects"]

    # ---- 品牌徽标 ----
    br = layout["brand"]
    rrect(br, p(6), fill=theme["accent"])
    cx, cyb = (br[0] + br[2]) / 2.0, (br[1] + br[3]) / 2.0
    txt((cx, cyb - p(0.5)), "S", p(11), theme["on_accent"], weight=W_SEMIBOLD, anchor="mm")

    # ---- 连接状态 ----
    dx, dy, dr = layout["dot"]
    d.ellipse([q(dx - dr), q(dy - dr), q(dx + dr), q(dy + dr)], fill=state.get("dot", theme["dot_ok"]))
    txt((layout["status_x"], cy), state.get("status", "连接中…"), p(12), theme["text2"], weight=W_MEDIUM)

    # ---- 穿透 pill ----
    pr = rects["pass"]
    if pass_on:
        fill = theme["accent_soft_hover"] if (hover == "pass" or pressed == "pass") else theme["accent_soft"]
        rrect(pr, ph, fill=fill)
        txt(((pr[0] + pr[2]) / 2.0, cy), "穿透", p(13), theme["accent"], weight=W_MEDIUM, anchor="mm")
    else:
        fill = theme["surface_press"] if pressed == "pass" else (
            theme["surface_hover"] if hover == "pass" else theme["surface"])
        rrect(pr, ph, fill=fill)
        txt(((pr[0] + pr[2]) / 2.0, cy), "穿透", p(13), theme["text2"], weight=W_MEDIUM, anchor="mm")

    # ---- 不透明度 ----
    if layout["show_opacity"]:
        pct = max(1, min(100, int(state.get("opacity_pct", 100))))
        tr = rects["slider_track"]
        tx0, tx1 = tr[0], tr[2]
        ty0, ty1 = tr[1], tr[3]
        d.rounded_rectangle([q(tx0), q(ty0), q(tx1), q(ty1)], radius=q(max(1, (ty1 - ty0) // 2)),
                            fill=theme["track"])
        kx = tx0 + (tx1 - tx0) * pct / 100.0
        if kx > tx0 + 1:
            d.rounded_rectangle([q(tx0), q(ty0), q(kx), q(ty1)], radius=q(max(1, (ty1 - ty0) // 2)),
                                fill=theme["accent"])
        kr = p(7)
        active = slider_active or hover == "slider"
        d.ellipse([q(kx - kr), q(cy - kr), q(kx + kr), q(cy + kr)], fill=theme["knob"],
                  outline=theme["accent"] if active else theme["knob_border"],
                  width=max(1, q(p(1.2))))
        # 数值
        vr = rects["opacity_value"]
        txt((vr[2], cy), f"{pct}%", p(12), theme["text2"], weight=W_MEDIUM, anchor="rm")
        # 图标：半填充圆形（不透明度）
        ir = rects["opacity_icon"]
        icx, icy = (ir[0] + ir[2]) / 2.0, (ir[1] + ir[3]) / 2.0
        rad = (ir[2] - ir[0]) / 2.0
        d.ellipse([q(icx - rad), q(icy - rad), q(icx + rad), q(icy + rad)],
                  outline=theme["text2"], width=max(1, q(p(1.3))))
        inner = rad - p(2.4)
        if inner > 0:
            d.pieslice([q(icx - inner), q(icy - inner), q(icx + inner), q(icy + inner)],
                       -90, 90, fill=theme["text2"])

    # ---- 字号步进器 ----
    if layout["show_stepper"]:
        sr = rects["stepper"]
        rrect(sr, ph, fill=theme["surface"])
        inset = p(2)
        if hover == "fminus" or pressed == "fminus":
            r = rects["fminus"]
            fill = theme["surface_press"] if pressed == "fminus" else theme["surface_hover"]
            rrect((r[0] + inset, sr[1] + inset, r[2] - p(1), sr[3] - inset), ph - inset, fill=fill)
        elif hover == "fplus" or pressed == "fplus":
            r = rects["fplus"]
            fill = theme["surface_press"] if pressed == "fplus" else theme["surface_hover"]
            rrect((r[0] + p(1), sr[1] + inset, r[2] - inset, sr[3] - inset), ph - inset, fill=fill)
        # − 与 ＋
        lw = max(1, q(p(1.1)))
        half = p(5)
        fy = cy
        r = rects["fminus"]
        mx = (r[0] + r[2]) / 2.0
        d.rounded_rectangle([q(mx - half), q(fy) - lw // 2, q(mx + half), q(fy) + lw // 2],
                            radius=lw, fill=theme["text2"])
        r = rects["fplus"]
        mx = (r[0] + r[2]) / 2.0
        d.rounded_rectangle([q(mx - half), q(fy) - lw // 2, q(mx + half), q(fy) + lw // 2],
                            radius=lw, fill=theme["text2"])
        d.rounded_rectangle([q(mx) - lw // 2, q(fy - half), q(mx) + lw // 2, q(fy + half)],
                            radius=lw, fill=theme["text2"])
        mid = rects["fmid"]
        txt(((mid[0] + mid[2]) / 2.0, cy), str(state.get("font_size", 32)), p(13),
            theme["text"], weight=W_MEDIUM, anchor="mm")

    # ---- 语言 pill ----
    lr = rects["lang"]
    if lang_open or pressed == "lang":
        fill = theme["surface_press"]
    elif hover == "lang":
        fill = theme["surface_hover"]
    else:
        fill = theme["surface"]
    rrect(lr, ph, fill=fill)
    txt((rects["_lang_text_x"], cy), state.get("lang", ""), p(13), theme["text"], weight=W_MEDIUM)
    ccx = rects["_lang_chevron_x"]
    cw = p(3.2)
    chh = p(1.8)
    d.line([(q(ccx - cw), q(cy - chh)), (q(ccx), q(cy + chh)), (q(ccx + cw), q(cy - chh))],
           fill=theme["text3"], width=max(1, q(p(1.4))), joint="curve")

    return img.resize((bw, band_h), Image.LANCZOS)


def layout_caption(W, S, family, font_size_logical, bold, text, source, show_source):
    """计算字幕排版（折行/行高/总高）。返回 dict，可复用给 draw_caption。"""
    fb = fontbook()
    p = _px(S)
    fs = max(6, int(font_size_logical or 24))
    main_px = max(8, p(fs))
    weight = W_SEMIBOLD if bold else W_REGULAR
    font, stroke_main = fb.get(family, main_px, weight)
    asc, desc = font.getmetrics()
    lh = int(round(main_px * 1.30))
    wrap_w = max(40, W - 2 * p(CAPTION_PAD_X))

    def measure(t):
        return font.getlength(t)

    lines = wrap_text(text or "", font, wrap_w, stroke_main, measure=measure) if (text or "").strip() else []

    src_lines = []
    src_font = None
    src_stroke = 0
    src_lh = 0
    gap = 0
    if lines and show_source and (source or "").strip():
        src_px = int(round(main_px * 0.44))
        src_px = max(p(12), min(p(20), src_px))
        src_font, src_stroke = fb.get(family, src_px, W_REGULAR)
        s_asc, s_desc = src_font.getmetrics()
        src_lh = int(round(src_px * 1.5))
        src_lines = wrap_text(source, src_font, wrap_w, src_stroke, measure=src_font.getlength)
        gap = int(round(main_px * 0.24))
        del s_asc, s_desc

    has_caption = bool(lines)
    content_h = 0
    if has_caption:
        content_h = len(lines) * lh
        if src_lines:
            content_h += gap + len(src_lines) * src_lh
    return {
        "main_px": main_px, "font": font, "stroke": stroke_main, "asc": asc, "desc": desc,
        "lh": lh, "lines": lines, "src_font": src_font, "src_stroke": src_stroke,
        "src_lh": src_lh, "src_lines": src_lines, "gap": gap,
        "content_h": content_h, "has_caption": has_caption,
        "pad_y": p(CAPTION_PAD_Y),
    }


def draw_caption_layer(W, stage_h, lay, theme, S, ui_family, text_color, source_color,
                       placeholder="", placeholder_color=None, halo=None):
    """把排好版的字幕画成 RGBA 图层 (W, stage_h)。"""
    p = _px(S)
    img = Image.new("RGBA", (W, max(1, stage_h)), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = W // 2
    halo = halo if halo is not None else theme["halo"]
    halo_w = max(1, p(1.4))

    if not lay["has_caption"]:
        if placeholder:
            fb = fontbook()
            f, _st = fb.get(ui_family, p(13), W_MEDIUM)
            d.text((cx, stage_h // 2), placeholder, font=f,
                   fill=placeholder_color or theme["text3"], anchor="mm")
        return img

    font = lay["font"]
    asc, desc = lay["asc"], lay["desc"]
    lh = lay["lh"]
    content_h = lay["content_h"]
    y0 = max(0, (stage_h - content_h) // 2)

    # 第一遍：光晕描边（fill 透明）；第二遍：正文（伪字重时用同色描边，保证 0% 透明度下仍可读）
    for i, line in enumerate(lay["lines"]):
        top = y0 + i * lh
        base = top + (lh - (asc + desc)) // 2 + asc
        d.text((cx, base), line, font=font, fill=(0, 0, 0, 0), anchor="ms",
               stroke_width=halo_w, stroke_fill=halo)
        d.text((cx, base), line, font=font, fill=text_color, anchor="ms",
               stroke_width=lay["stroke"], stroke_fill=text_color if lay["stroke"] else None)

    if lay["src_lines"]:
        sy = y0 + len(lay["lines"]) * lh + lay["gap"]
        sf = lay["src_font"]
        s_asc, s_desc = sf.getmetrics()
        slh = lay["src_lh"]
        s_halo_w = max(1, halo_w // 2)
        for j, line in enumerate(lay["src_lines"]):
            top = sy + j * slh
            base = top + (slh - (s_asc + s_desc)) // 2 + s_asc
            d.text((cx, base), line, font=sf, fill=(0, 0, 0, 0), anchor="ms",
                   stroke_width=s_halo_w, stroke_fill=halo)
            d.text((cx, base), line, font=sf, fill=source_color, anchor="ms")
    return img


# ===== 滚动字幕栈（当前句 + 上方历史句）=====
def layout_caption_stack(W, S, family, font_size_logical, bold, text, source, show_source,
                         prev_texts=None):
    """滚动字幕栈排版：当前句（主槽）在下，历史句（最多由调用方限制条数）以弱化小字号在上。

    返回的 dict 同时保留 has_caption/content_h/pad_y，供 overlay 计算自动高度。
    """
    main = layout_caption(W, S, family, font_size_logical, bold, text, source, show_source)
    p = _px(S)
    try:
        fs = int(round(float(font_size_logical or 24) * CAPTION_PREV_RATIO))
    except Exception:
        fs = 20
    prev_fs = max(CAPTION_PREV_MIN_FONT, min(CAPTION_PREV_MAX_FONT, fs))
    prev = []
    for raw in (prev_texts or ()):
        t = str(raw or "").strip()
        if not t:
            continue
        lay = layout_caption(W, S, family, prev_fs, False, t, "", False)
        if lay["has_caption"]:
            prev.append(lay)

    gap_prev = p(CAPTION_PREV_GAP)
    gap_main = p(CAPTION_PREV_MAIN_GAP)
    prev_offsets = []
    y = 0
    for i, lay in enumerate(prev):
        prev_offsets.append(y)
        y += lay["content_h"]
        if i < len(prev) - 1:
            y += gap_prev
    prev_h = y

    has_main = bool(main["has_caption"])
    has_prev = bool(prev)
    if has_prev and has_main:
        main_top = prev_h + gap_main
        content_h = main_top + main["content_h"]
    elif has_main:
        main_top = 0
        content_h = main["content_h"]
    elif has_prev:
        main_top = None
        content_h = prev_h
    else:
        main_top = None
        content_h = 0

    return {
        "main": main,
        "prev": prev,
        "prev_offsets": prev_offsets,
        "prev_h": prev_h,
        "has_prev": has_prev,
        "has_main": has_main,
        "main_top": main_top,
        "gap_main": gap_main if (has_prev and has_main) else 0,
        "has_caption": bool(has_prev or has_main),
        "content_h": content_h,
        "pad_y": main["pad_y"],
        "main_px": main["main_px"],
    }


def _draw_caption_block(d, lay, W, top_y, text_color, source_color, halo, halo_w):
    """在给定图层上绘制一个排版块（居中对齐，先光晕再正文）。"""
    cx = W // 2
    font = lay["font"]
    asc, desc = lay["asc"], lay["desc"]
    lh = lay["lh"]
    for i, line in enumerate(lay["lines"]):
        top = top_y + i * lh
        base = top + (lh - (asc + desc)) // 2 + asc
        d.text((cx, base), line, font=font, fill=(0, 0, 0, 0), anchor="ms",
               stroke_width=halo_w, stroke_fill=halo)
        d.text((cx, base), line, font=font, fill=text_color, anchor="ms",
               stroke_width=lay["stroke"], stroke_fill=text_color if lay["stroke"] else None)

    if lay.get("src_lines") and source_color is not None:
        sf = lay["src_font"]
        s_asc, s_desc = sf.getmetrics()
        slh = lay["src_lh"]
        sy = top_y + len(lay["lines"]) * lh + lay["gap"]
        s_halo_w = max(1, halo_w // 2)
        for j, line in enumerate(lay["src_lines"]):
            top = sy + j * slh
            base = top + (slh - (s_asc + s_desc)) // 2 + s_asc
            d.text((cx, base), line, font=sf, fill=(0, 0, 0, 0), anchor="ms",
                   stroke_width=s_halo_w, stroke_fill=halo)
            d.text((cx, base), line, font=sf, fill=source_color, anchor="ms")


def draw_caption_stack_layers(W, stage_h, stack, theme, S, ui_family, main_color, source_color,
                              prev_color, placeholder="", placeholder_color=None, halo=None):
    """绘制滚动字幕栈，返回 (历史句图层, 当前句图层)，两者均为 (W, stage_h) RGBA。

    拆成两层是为了让动效只作用于当前句（淡入 + 轻微上浮），上方历史句保持静止，
    不会随新句到达整块闪烁。
    """
    p = _px(S)
    stage_h = max(1, int(stage_h))
    prev_img = Image.new("RGBA", (W, stage_h), (0, 0, 0, 0))
    main_img = Image.new("RGBA", (W, stage_h), (0, 0, 0, 0))
    halo = halo if halo is not None else theme["halo"]
    halo_w = max(1, p(1.4))

    if not stack or not stack.get("has_caption"):
        if placeholder:
            fb = fontbook()
            f, _st = fb.get(ui_family, p(13), W_MEDIUM)
            ImageDraw.Draw(main_img).text((W // 2, stage_h // 2), placeholder, font=f,
                                          fill=placeholder_color or theme["text3"], anchor="mm")
        return prev_img, main_img

    y0 = max(0, (stage_h - stack["content_h"]) // 2)
    if stack.get("has_prev"):
        dp = ImageDraw.Draw(prev_img)
        prev_halo_w = max(1, halo_w // 2)
        for lay, off in zip(stack["prev"], stack["prev_offsets"]):
            _draw_caption_block(dp, lay, W, y0 + off, prev_color, None, halo, prev_halo_w)
        if stack.get("has_main") and stack.get("main_top") is not None:
            lw = max(1, p(1))
            yline = y0 + stack["prev_h"] + stack["gap_main"] // 2
            x0 = p(CAPTION_PAD_X) + p(10)
            x1 = W - p(CAPTION_PAD_X) - p(10)
            if x1 > x0:
                dp.rounded_rectangle([x0, yline - lw // 2, x1, yline + lw // 2 + 1],
                                     radius=lw, fill=theme.get("track", theme["border"]))

    if stack.get("has_main"):
        dm = ImageDraw.Draw(main_img)
        _draw_caption_block(dm, stack["main"], W, y0 + (stack.get("main_top") or 0),
                            main_color, source_color, halo, halo_w)
    return prev_img, main_img


def scale_alpha(img, k):
    """把 RGBA 图整体 alpha 乘以 k（0..1），返回新图。"""
    if k >= 0.999:
        return img
    k = max(0.0, float(k))
    lut = [int(i * k) for i in range(256)]
    out = img.copy()
    out.putalpha(img.getchannel("A").point(lut))
    return out