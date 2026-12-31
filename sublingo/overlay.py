# -*- coding: utf-8 -*-
"""悬浮字幕窗（v4 · 单窗口离屏渲染，Apple 风格浅色卡片）。

视觉与交互
  - 一张圆角毛玻璃卡片（柔和投影 + 发丝描边）承载字幕；采用「滚动字幕栈」：
    最新译文为主槽（大字），前 2 句历史译文以小字号弱化显示在上方，连续两句时旧句不会
    被直接覆盖；句间不显示「正在聆听…」占位，仅未连接/引擎停止时显示状态文案。
  - 指针移入时卡片上方展开控制条（底边锚定，字幕位置不动、不被挤压）：品牌徽标 + 连接状态、
    语言药丸、字号步进器（− 24 ＋）、不透明度（图标 + 滑杆 + 百分比）、鼠标穿透药丸。
  - 字体遵循项目字体规范：苹方打头的回退字体栈（Windows 命中 MiSans / 雅黑），
    字重 400/500/600，主文字 #1F2329、次级 #646A73、辅助 #8F959E、强调 #245BDB。
  - 拖拽移动；四边与四角为无可见描边的缩放热区（悬停改变指针形状）；右键菜单保留。
  - 透明度只作用于卡片材质层，字幕与控制条始终 100% 不透明；最低 1%，
    文字带光晕描边，低不透明度下依旧可读。

实现
  - Tk 只作为“有窗口句柄 + 收鼠标事件”的空壳根窗口；整窗用 PIL 离屏绘制成 RGBA 位图，
    由 UpdateLayeredWindow 一次性提交 —— 任意圆角、抗锯齿、投影、高 DPI 下 1:1 物理像素。
  - 设置即时生效并持久化：通过本地 /api/config 串行提交，服务不可用则回退写配置文件。

作为独立进程运行：python -m sublingo.overlay
"""
import ctypes
import json
import logging
import os
import queue
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import urllib.request
from ctypes import wintypes

from PIL import Image

from . import appinfo as A
from . import config as C
from . import overlay_render as R
from .runtime_config import LANGUAGES, get_config

log = logging.getLogger("sublingo.overlay")

# ===== Win32 常量 =====
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
ULW_ALPHA = 0x02
MONITOR_DEFAULTTONEAREST = 2
MONITOR_DEFAULTTOPRIMARY = 1
LOGPIXELSX = 88

# ===== 行为常量 =====
DEFAULT_VISIBLE_OPACITY = 0.88
MIN_OPACITY = 0.01          # 卡片背景最低不透明度（1%，文字始终 100% 不透明）
MIN_W = 320                 # 最小宽度（逻辑 px）
MIN_STAGE_H = 44            # 字幕区最小高度（逻辑 px）
MAX_PREV_SENTENCES = 2      # 滚动字幕栈最多保留的历史句数（上方弱化显示）
STACK_HEIGHT_RATIO = 0.45   # 字幕栈总高不超过工作区高度的比例
STACK_HEIGHT_MAX = 520      # 字幕栈总高逻辑 px 上限（防止超高屏无限拉高）
MIN_FONT_SIZE = 12
MAX_FONT_SIZE = 72
DEFAULT_FONT_SIZE = 32      # 逻辑 px（等价于旧版 24pt ≈ 32px 的观感）
DEFAULT_FONT_FAMILY = "MiSans"
HIDE_CHROME_DELAY = 0.55    # 指针离开后控制条延迟收起（秒）
POINTER_POLL_MS = 110       # 指针轮询间隔
UI_PUMP_MS = 30             # 主线程处理跨线程 UI 任务（字幕/配置/状态）


# ===== ctypes 结构 =====
class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", wintypes.BYTE), ("BlendFlags", wintypes.BYTE),
                ("SourceConstantAlpha", wintypes.BYTE), ("AlphaFormat", wintypes.BYTE)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class _RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", wintypes.DWORD)]


class _Win32:
    """Win32 调用封装（延迟声明 argtypes，非 Windows 环境安全降级）。"""

    def __init__(self):
        self.ok = (os.name == "nt")
        if not self.ok:
            return
        u = ctypes.windll.user32
        g = ctypes.windll.gdi32
        self.user32, self.gdi32 = u, g
        u.GetParent.argtypes = [wintypes.HWND]
        u.GetParent.restype = wintypes.HWND
        u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u.GetWindowLongW.restype = ctypes.c_long
        u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        u.SetWindowLongW.restype = ctypes.c_long
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        u.SetWindowPos.restype = wintypes.BOOL
        u.UpdateLayeredWindow.argtypes = [
            wintypes.HWND, wintypes.HDC, ctypes.POINTER(_POINT), ctypes.POINTER(_SIZE),
            wintypes.HDC, ctypes.POINTER(_POINT), wintypes.COLORREF,
            ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD]
        u.UpdateLayeredWindow.restype = wintypes.BOOL
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.MonitorFromWindow.restype = wintypes.HANDLE
        u.MonitorFromPoint.argtypes = [_POINT, wintypes.DWORD]
        u.MonitorFromPoint.restype = wintypes.HANDLE
        u.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
        u.GetMonitorInfoW.restype = wintypes.BOOL
        u.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        u.GetCursorPos.restype = wintypes.BOOL
        u.GetDC.argtypes = [wintypes.HWND]
        u.GetDC.restype = wintypes.HDC
        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u.ReleaseDC.restype = ctypes.c_int
        g.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g.CreateCompatibleDC.restype = wintypes.HDC
        g.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
        g.CreateDIBSection.restype = wintypes.HANDLE
        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
        g.SelectObject.restype = wintypes.HANDLE
        g.DeleteObject.argtypes = [wintypes.HANDLE]
        g.DeleteObject.restype = wintypes.BOOL
        g.DeleteDC.argtypes = [wintypes.HDC]
        g.DeleteDC.restype = wintypes.BOOL
        g.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
        g.GetDeviceCaps.restype = ctypes.c_int

    # ---- 进程 DPI ----
    def enable_dpi_awareness(self):
        if not self.ok:
            return
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        except Exception:
            try:
                self.user32.SetProcessDPIAware()
            except Exception:
                pass

    def dpi_scale(self):
        if not self.ok:
            return 1.0
        try:
            hdc = self.user32.GetDC(None)
            dpi = self.gdi32.GetDeviceCaps(hdc, LOGPIXELSX)
            self.user32.ReleaseDC(None, hdc)
            if dpi and dpi > 0:
                return max(1.0, min(4.0, dpi / 96.0))
        except Exception:
            pass
        return 1.0

    # ---- 屏幕/显示器 ----
    def cursor_pos(self):
        if not self.ok:
            return (0, 0)
        pt = _POINT()
        try:
            if self.user32.GetCursorPos(ctypes.byref(pt)):
                return (int(pt.x), int(pt.y))
        except Exception:
            pass
        return (0, 0)

    def work_area(self, hwnd=None, point=None):
        """返回指定窗口/坐标所在显示器的工作区 (l, t, r, b)（物理像素）。"""
        if not self.ok:
            return None
        try:
            u = self.user32
            if point is not None:
                hmon = u.MonitorFromPoint(_POINT(int(point[0]), int(point[1])), MONITOR_DEFAULTTONEAREST)
            elif hwnd:
                hmon = u.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
            else:
                hmon = u.MonitorFromPoint(_POINT(0, 0), MONITOR_DEFAULTTOPRIMARY)
            if not hmon:
                return None
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            if u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcWork
                return (int(r.left), int(r.top), int(r.right), int(r.bottom))
        except Exception:
            pass
        return None

    # ---- 窗口样式 ----
    def parent_hwnd(self, tk_id):
        if not self.ok:
            return None
        try:
            return self.user32.GetParent(tk_id)
        except Exception:
            return None

    def exstyle(self, hwnd):
        try:
            return int(self.user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
        except Exception:
            return 0

    def set_exstyle(self, hwnd, style):
        try:
            self.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, int(style))
        except Exception:
            pass

    def raise_topmost(self, hwnd):
        if not self.ok or not hwnd:
            return
        try:
            self.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0,
                                     SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        except Exception:
            pass

    def has_style(self, hwnd, bits):
        return bool(self.exstyle(hwnd) & bits)

    # ---- 分层窗口提交 ----
    def blit(self, hwnd, img, x, y):
        """把 RGBA(PIL) 位图预乘 alpha 后以 UpdateLayeredWindow 提交到 (x, y)。"""
        if not self.ok or not hwnd:
            return False
        w, h = img.size
        # 预乘 alpha 并按 BGRA 重排，避免半透明边缘出现白/黑毛边（PIL 的 C 实现，见 _premultiply_bgra）
        data = _premultiply_bgra(img)

        u, g = self.user32, self.gdi32
        hdc = u.GetDC(None)
        mem = g.CreateCompatibleDC(hdc)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        bits = ctypes.c_void_p()
        hbmp = g.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp:
            g.DeleteDC(mem)
            u.ReleaseDC(None, hdc)
            return False
        ctypes.memmove(bits, data, len(data))
        g.SelectObject(mem, hbmp)
        pt = _POINT(int(x), int(y))
        sz = _SIZE(w, h)
        src = _POINT(0, 0)
        blend = _BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
        ok = u.UpdateLayeredWindow(hwnd, hdc, ctypes.byref(pt), ctypes.byref(sz), mem,
                                   ctypes.byref(src), 0, ctypes.byref(blend), ULW_ALPHA)
        g.DeleteObject(hbmp)
        g.DeleteDC(mem)
        u.ReleaseDC(None, hdc)
        return bool(ok)


def _premultiply_bgra(img):
    """RGBA(PIL) → 预乘 alpha 的 BGRA 字节（UpdateLayeredWindow 要求的 DIB 像素格式）。"""
    prem = img.convert("RGBa")
    r, g, b, a = prem.split()
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


_RESIZE_CURSORS = {
    "e": "sb_h_double_arrow", "w": "sb_h_double_arrow",
    "n": "sb_v_double_arrow", "s": "sb_v_double_arrow",
    "nw": "size_nw_se", "se": "size_nw_se",
    "ne": "size_ne_sw", "sw": "size_ne_sw",
}


class SubtitleOverlay:
    def __init__(self, width=None, height=None):
        self._win32 = _Win32()
        self._win32.enable_dpi_awareness()  # 必须在 Tk() 之前：让 Tk 与位图共享物理像素坐标系
        self.S = self._win32.dpi_scale()
        self._M = self._px(R.SHADOW_M)
        self._chrome_h = self._px(R.CHROME_H)

        # ---- Tk 壳窗口：只负责窗口句柄 + 鼠标事件 ----
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(A.APP_TITLE)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#000000")
        try:
            families = tkfont.families(self.root)
        except Exception:
            families = []
        self._ui_family = R.pick_ui_family(families)
        try:
            self._menu_font = tkfont.Font(root=self.root, family=self._ui_family,
                                          size=-max(11, int(round(13 * self.S))))
        except Exception:
            self._menu_font = None
        log.info("UI 字体: %s（DPI 缩放 %.2fx）", self._ui_family, self.S)

        # ---- 运行状态 ----
        self.passthrough = False
        self._hwnd = None
        self._cfg = {}
        self._theme_key = None
        self._theme = R.build_theme("#FFFFFF")
        self._w = self._px(width or 900)
        self._base_stage = self._px(height or 120)
        self._stage_h = self._base_stage
        self._h = self._stage_h
        self._x = 0
        self._y = 0
        self._geometry_ready = False

        self._opacity = float(DEFAULT_VISIBLE_OPACITY)
        self._last_visible_opacity = float(DEFAULT_VISIBLE_OPACITY)
        self._font_size = DEFAULT_FONT_SIZE
        self._font_family = DEFAULT_FONT_FAMILY
        self._font_bold = True
        self._text_color_rgb = R.hex_to_rgb("#1F2329")
        self._source_color_rgb = R.hex_to_rgb("#646A73")
        self._translate_on = True
        self._show_source = True
        self._anim_on = True

        self._text = ""
        self._source = ""
        self._draft_muted = False
        self._is_draft = False
        self._prev_items = []          # 历史句：[{"text": str, "shown_at": float}]，旧→新
        self._main_shown_at = 0.0
        self._caption_lay = None
        self._cap_layout_key = None
        self._cap_draw_key = None
        self._cap_img = None
        self._prev_img = None
        self._card_key = None
        self._card_img = None
        self._chrome_key = None
        self._chrome_img = None
        self._chrome_layout = None
        self._chrome_layout_key = None

        # 交互状态
        self._chrome_visible = False
        self._hover = None
        self._pressed = None
        self._slider_drag = None
        self._lang_open = False
        self._moving = None
        self._resizing = None
        self._cursor_name = None
        self._last_inside_ts = 0.0

        # 动效
        self._anim_alpha = 1.0
        self._anim_dy = 0.0
        self._anim_job = None

        # 连接/识别状态
        self._conn_status = "连接中…"
        self._drafting = False
        self._pulse_on = False
        self._pulse_job = None

        # 定时器
        self._tick_job = None
        self._pump_job = None
        self._control_job = None

        # 跨线程 UI 任务队列（WS 线程只入队，不直接碰 Tk）
        self._ui_q = queue.Queue()

        # 配置同步队列（串行提交，避免连续点击乱序）
        self._sync_q = queue.Queue()
        threading.Thread(target=self._sync_worker, daemon=True,
                         name="sublingo-config-sync").start()

        # 语言选项（识别/源语言）
        try:
            langs = get_config().options().get("languages") or LANGUAGES
        except Exception:
            langs = LANGUAGES
        self._lang_pairs = []       # [(显示文本 "英语 EN", 值 "en")]
        self._lang_label_by_value = {}
        for item in langs:
            label = str(item.get("label", item.get("value", "")))
            val = str(item.get("value", ""))
            if not val:
                continue
            self._lang_pairs.append((f"{label} {val.upper()}", val))
            self._lang_label_by_value[val] = label
        if not self._lang_pairs:
            self._lang_pairs = [("英语 EN", "en")]
            self._lang_label_by_value = {"en": "英语"}
        self._lang_menu_var = tk.StringVar(self.root, value="")

        # 右键菜单 / 语言菜单（随后按主题重建配色）
        self.menu = None
        self.lang_menu = None
        self._rebuild_menus()

        # 鼠标 / 菜单事件（坐标统一取 Win32 物理坐标，避免 Tk 缩放歧义）
        self.root.bind("<Motion>", self._on_motion)
        self.root.bind("<ButtonPress-1>", self._on_press)
        self.root.bind("<B1-Motion>", self._on_drag)
        self.root.bind("<ButtonRelease-1>", self._on_release)
        self.root.bind("<Button-3>", self._on_right_click)

        # 初始样式：旧配置低于 1% 时以最低 1% 启动并写回配置
        saved = get_config().all()
        healed_opacity = None
        try:
            if float(saved.get("opacity", DEFAULT_VISIBLE_OPACITY)) < MIN_OPACITY:
                healed_opacity = MIN_OPACITY
                saved["opacity"] = healed_opacity
                log.info("检测到保存的不透明度低于 1%%，本次启动恢复为最低 %.0f%%",
                         healed_opacity * 100)
        except Exception:
            pass
        self.apply_style(saved)
        if healed_opacity is not None:
            self._commit_config({"opacity": healed_opacity})
        self.root.after(0, self._reveal)

    # ================= 单位 / 几何 =================
    def _px(self, logical):
        return max(1, int(round(float(logical) * self.S)))

    def _work_rect(self):
        """当前窗口（或光标）所在显示器的工作区。"""
        if os.name == "nt":
            try:
                if self._geometry_ready and self._hwnd:
                    r = self._win32.work_area(hwnd=self._hwnd)
                else:
                    r = self._win32.work_area(point=self._win32.cursor_pos())
                if r:
                    return r
            except Exception:
                pass
        return (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight())

    def _position_initial(self):
        wl, wt, wr, wb = self._work_rect()
        x = wl + (wr - wl - self._w) // 2
        y = wb - self._h - self._px(96)
        self._x = int(x - self._M)
        self._y = int(y - self._M)
        self._clamp_position()

    def _clamp_position(self):
        """把卡片限制在工作区内，但至少保留一部分可抓取区域（允许适度移出屏幕）。"""
        wl, wt, wr, wb = self._work_rect()
        keep_x = self._px(96)
        x0 = self._x + self._M
        y0 = self._y + self._M
        x0 = max(wl - self._w + keep_x, min(x0, wr - keep_x))
        y0 = max(wt, min(y0, max(wt, wb - min(self._h, self._px(48)))))
        self._x = int(x0 - self._M)
        self._y = int(y0 - self._M)

    def _compute_stage_h(self):
        lay = self._caption_lay
        base = max(self._px(MIN_STAGE_H), int(self._base_stage))
        if self._cfg.get("auto_height", True) and lay and lay.get("has_caption"):
            need = lay["content_h"] + 2 * lay["pad_y"]
            wl, wt, wr, wb = self._work_rect()
            max_h = max(self._px(80), (wb - wt) - self._px(140))
            return int(max(base, min(max_h, need)))
        return base

    def _stack_height_limit(self):
        """字幕栈（历史句 + 主槽）允许的总高度：工作区 45%，逻辑上限 520px。"""
        wl, wt, wr, wb = self._work_rect()
        work_h = max(1, int(wb - wt))
        return int(max(self._px(120), min(int(work_h * STACK_HEIGHT_RATIO), self._px(STACK_HEIGHT_MAX))))

    # ================= 字体 / 颜色 / 主题 =================
    def _lang_short_label(self):
        val = str((self._cfg or {}).get("source_lang", "en") or "en")
        return self._lang_label_by_value.get(val, val.upper())

    def _update_lang_menu_var(self):
        val = str((self._cfg or {}).get("source_lang", "en") or "en")
        for display, v in self._lang_pairs:
            if v == val:
                try:
                    self._lang_menu_var.set(display)
                except Exception:
                    pass
                return

    # ================= 菜单 =================
    def _menu_colors(self):
        th = self._theme
        if th["dark"]:
            return dict(bg="#2B2B30", fg="#F5F5F7", activebackground="#1E3A6B", activeforeground="#FFFFFF")
        return dict(bg="#FFFFFF", fg="#1F2329", activebackground="#EAF1FF", activeforeground="#245BDB")

    def _rebuild_menus(self):
        try:
            if self.menu is not None:
                self.menu.destroy()
            if self.lang_menu is not None:
                self.lang_menu.destroy()
        except Exception:
            pass
        kw = dict(tearoff=0, bd=0, relief="flat", activeborderwidth=0, **self._menu_colors())
        if self._menu_font is not None:
            kw["font"] = self._menu_font
        self.menu = tk.Menu(self.root, **kw)
        self.menu.add_command(label="字号 ＋", command=lambda: self._step_font(1))
        self.menu.add_command(label="字号 －", command=lambda: self._step_font(-1))
        self.menu.add_separator()
        self.menu.add_command(label="切换鼠标穿透", command=self.toggle_passthrough)
        self.menu.add_command(label="清屏", command=lambda: self._clear_captions())
        self.menu.add_separator()
        self.menu.add_command(label="关闭悬浮窗", command=self._quit)

        self.lang_menu = tk.Menu(self.root, **kw)
        for display, value in self._lang_pairs:
            self.lang_menu.add_radiobutton(label=display, value=display, variable=self._lang_menu_var,
                                           command=lambda v=value: self._select_lang(v))
        self.lang_menu.bind("<Unmap>", self._on_lang_menu_closed)
        self._update_lang_menu_var()

    def _on_lang_menu_closed(self, _e=None):
        if not self._lang_open and self._pressed is None:
            return
        self._lang_open = False
        self._pressed = None
        self._last_inside_ts = time.time()
        try:
            self._render()
        except Exception:
            pass

    def _open_lang_menu(self):
        self._lang_open = True
        self._pressed = None
        self._render()
        try:
            lay = self._get_chrome_layout()
            r = lay["rects"]["lang"]
            mx = self._x + r[0]
            my = self._y + r[3] + self._px(6)
            self._update_lang_menu_var()
            self.lang_menu.tk_popup(int(mx), int(my))
        except Exception as e:
            log.debug("打开语言菜单失败: %s", e)
            self._lang_open = False
            self._render()
        finally:
            try:
                self.lang_menu.grab_release()
            except Exception:
                pass

    # ================= 配置提交（与旧版一致） =================
    def _commit_config(self, changes):
        """异步串行提交配置到本地服务；服务不可用时落盘到配置文件。"""
        self._sync_q.put(dict(changes))

    def _sync_worker(self):
        while True:
            changes = self._sync_q.get()
            ok = self._post_config(changes)
            if not ok:
                try:
                    get_config().update(changes, notify=False)
                except Exception as e:
                    log.warning("配置落盘失败 %s: %s", changes, e)

    def _post_config(self, changes):
        try:
            data = json.dumps(changes, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                f"http://{C.WS_HOST}:{C.WS_PORT}/api/config",
                data=data, headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                json.load(resp)
            return True
        except Exception:
            return False

    # ================= 状态 =================
    def _set_conn_status(self, text):
        if text == self._conn_status:
            return
        self._conn_status = text
        if text != "已连接":
            # 断线/停止时清掉旧字幕与历史句，让状态文案（重连中…/引擎已停止）可见
            self._text = ""
            self._source = ""
            self._draft_muted = False
            self._is_draft = False
            self._prev_items = []
            self._main_shown_at = 0.0
            self._stop_anim(render=False)
            self._pulse_indicator(False)
        self._render()

    def _pulse_visible(self):
        """脉冲是否会产生可见变化：控制条展开或显示状态占位（已连接且无字幕时占位为空）。"""
        if self._chrome_visible:
            return True
        return self._opacity >= MIN_OPACITY and bool(self._conn_status) and self._conn_status != "已连接"

    def _pulse_indicator(self, on):
        """识别中呼吸指示：草稿阶段脉冲（状态点 / 状态占位变淡），译文或清屏后停止。"""
        if on:
            self._drafting = True
            if self._pulse_job is None:
                self._pulse_on = True
                if self._pulse_visible():
                    self._render()

                def tick():
                    if not self._drafting:
                        self._pulse_job = None
                        return
                    self._pulse_on = not self._pulse_on
                    if self._pulse_visible():
                        self._render()
                    self._pulse_job = self.root.after(420, tick)

                self._pulse_job = self.root.after(420, tick)
            elif self._pulse_visible():
                self._render()
        else:
            changed = self._drafting or self._pulse_job is not None
            self._drafting = False
            self._pulse_on = False
            if self._pulse_job is not None:
                try:
                    self.root.after_cancel(self._pulse_job)
                except Exception:
                    pass
                self._pulse_job = None
            if changed and self._pulse_visible():
                self._render()

    # ================= 状态栏兼容（操作反馈不再挤占状态栏） =================
    def _flash_status(self, text, ms=1400):
        # 操作结果已由控件自身即时反馈（药丸高亮 / 数值 / 滑杆），不再占用连接状态文案
        log.debug("操作: %s", text)

    # ================= 渲染 =================
    def _get_chrome_layout(self):
        label = self._lang_short_label()
        key = (self._w, label, self._ui_family)
        if self._chrome_layout_key != key or self._chrome_layout is None:
            self._chrome_layout = R.chrome_layout(self._w, self.S, self._ui_family, label)
            self._chrome_layout_key = key
        return self._chrome_layout

    def _placeholder_state(self):
        """仅在未连接/引擎停止时显示状态文案；已连接后不显示「正在聆听…」等占位。"""
        if self._opacity < MIN_OPACITY:
            return "", None
        cs = self._conn_status or ""
        if not cs or cs == "已连接":
            return "", None
        color = tuple(self._theme["text3"])
        if self._drafting and self._anim_on and self._pulse_on:
            base = self._theme["card_bottom"] if not self._theme["dark"] else self._theme["card_top"]
            color = R.mix_rgb(color, base, 0.55)
        return cs, color

    def _chrome_state(self):
        th = self._theme
        if self._drafting:
            dot = th["accent"] if self._pulse_on else th["dot_pulse"]
        else:
            cs = self._conn_status
            if cs == "已连接":
                dot = th["dot_ok"]
            elif "连接" in cs or "重连" in cs:
                dot = th["dot_warn"]
            else:
                dot = th["dot_idle"]
        pct = self._slider_drag if self._slider_drag is not None else int(round(self._opacity * 100))
        return {
            "hover": self._hover,
            "pressed": self._pressed,
            "slider_active": self._slider_drag is not None,
            "pass_on": self.passthrough,
            "lang_open": self._lang_open,
            "status": self._conn_status,
            "dot": dot,
            "font_size": self._font_size,
            "opacity_pct": max(1, min(100, int(pct))),
            "lang": self._lang_short_label(),
        }

    def _prev_text_color(self):
        """历史句颜色：比正文次级文字再淡一档，但仍保持可读对比度。"""
        th = self._theme
        return R.mix_rgb(tuple(th["text2"]), tuple(th["bg"]), 0.12)

    def _ensure_caption_image(self):
        lay = self._caption_lay
        placeholder, ph_color = "", None
        if lay is None or not lay.get("has_caption"):
            placeholder, ph_color = self._placeholder_state()
        tc = (143, 149, 158) if self._draft_muted else self._text_color_rgb
        sc = self._source_color_rgb
        pc = self._prev_text_color()
        prev_texts = tuple(item.get("text", "") for item in self._prev_items)
        key = (self._stage_h, self._theme_key, tc, sc, pc, prev_texts, placeholder, ph_color,
               self._cap_layout_key)
        if key == self._cap_draw_key and self._cap_img is not None:
            return
        if lay is None:
            lay = R.layout_caption_stack(self._w, self.S, self._font_family, self._font_size,
                                         self._font_bold, "", "", self._show_source, prev_texts)
        prev_img, main_img = R.draw_caption_stack_layers(
            self._w, self._stage_h, lay, self._theme, self.S, self._ui_family,
            tc, sc, pc, placeholder, ph_color)
        self._prev_img = prev_img
        self._cap_img = main_img
        self._cap_draw_key = key

    def _ensure_chrome_layer(self):
        if not self._chrome_visible:
            self._chrome_img = None
            self._chrome_key = None
            return
        st = self._chrome_state()
        key = (self._w, self._theme_key, self._ui_family, repr(sorted(st.items())))
        if key == self._chrome_key and self._chrome_img is not None:
            return
        lay = self._get_chrome_layout()
        self._chrome_img = R.render_chrome_layer(self._w, self._h, self.S, self._theme,
                                                 lay, st, self._ui_family)
        self._chrome_key = key

    def _render(self):
        if not self._geometry_ready or os.name != "nt":
            return
        hwnd = self._get_hwnd()
        if not hwnd:
            return
        try:
            ck = (self._w, self._h, self._theme_key)
            if ck != self._card_key or self._card_img is None:
                self._card_img = R.render_card_layer(self._w, self._h, self.S, self._theme, self._M)
                self._card_key = ck
            if self._opacity < 0.999:
                img = R.scale_alpha(self._card_img, self._opacity)
            else:
                img = self._card_img.copy()
            if self._chrome_visible:
                self._ensure_chrome_layer()
                if self._chrome_img is not None:
                    img.alpha_composite(self._chrome_img, (0, 0))
            self._ensure_caption_image()
            base_y = self._M + (self._chrome_h if self._chrome_visible else 0)
            # 历史句层静止；当前句层单独做淡入 + 上浮动效
            if self._prev_img is not None:
                try:
                    img.alpha_composite(self._prev_img, (self._M, base_y))
                except ValueError:
                    pass
            cap = self._cap_img
            if cap is not None:
                if self._anim_alpha < 0.999:
                    cap = R.scale_alpha(cap, self._anim_alpha)
                off_y = base_y + int(round(self._anim_dy))
                try:
                    img.alpha_composite(cap, (self._M, max(0, off_y)))
                except ValueError:
                    pass
            self._win32.blit(hwnd, img, self._x, self._y)
        except Exception:
            log.exception("渲染悬浮窗失败")

    def _refresh(self, anchor_bottom=True):
        """重排字幕 → 计算尺寸（底边锚定）→ 重绘整窗。"""
        if not self._geometry_ready:
            return
        prev_texts = tuple(item.get("text", "") for item in self._prev_items)
        lay_key = (self._w, self._ui_family, self._font_family, self._font_size, self._font_bold,
                   self._text, self._source, self._show_source, prev_texts)
        if lay_key != self._cap_layout_key:
            lay = R.layout_caption_stack(
                self._w, self.S, self._font_family, self._font_size, self._font_bold,
                self._text, self._source, self._show_source, prev_texts)
            # 高度保护：优先保留主槽，超限时从最旧的历史句开始整句移除（不截断句内文字）
            limit = self._stack_height_limit()
            while self._prev_items and lay.get("has_main") and (
                    lay["content_h"] + 2 * lay["pad_y"] > limit):
                self._prev_items.pop(0)
                prev_texts = tuple(item.get("text", "") for item in self._prev_items)
                lay = R.layout_caption_stack(
                    self._w, self.S, self._font_family, self._font_size, self._font_bold,
                    self._text, self._source, self._show_source, prev_texts)
            self._caption_lay = lay
            lay_key = (self._w, self._ui_family, self._font_family, self._font_size, self._font_bold,
                       self._text, self._source, self._show_source, prev_texts)
            self._cap_layout_key = lay_key
            self._cap_draw_key = None
        if self._resizing is None:
            stage = self._compute_stage_h()
        else:
            stage = self._stage_h
        chrome_h = self._chrome_h if self._chrome_visible else 0
        new_h = int(stage + chrome_h)
        old_bottom = self._y + self._M + self._h
        size_changed = (new_h != self._h)
        self._stage_h = int(stage)
        self._h = new_h
        if anchor_bottom and size_changed and self._moving is None and self._resizing is None:
            self._y = int(old_bottom - self._h - self._M)
            self._clamp_position()
        self._render()

    # ================= 控制条显隐 / 指针 =================
    def _show_chrome(self):
        if self._chrome_visible or self.passthrough or self._opacity < MIN_OPACITY:
            return
        self._chrome_visible = True
        self._hover = None
        self._refresh(anchor_bottom=True)

    def _hide_chrome(self):
        if not self._chrome_visible:
            return
        self._chrome_visible = False
        self._hover = None
        self._pressed = None
        self._refresh(anchor_bottom=True)

    def _set_hover(self, ctl):
        if ctl == self._hover:
            return
        self._hover = ctl
        if self._chrome_visible:
            self._render()

    def _set_cursor(self, name):
        if name == self._cursor_name:
            return
        try:
            self.root.config(cursor=name)
            self._cursor_name = name
        except Exception:
            try:
                self.root.config(cursor="arrow")
                self._cursor_name = "arrow"
            except Exception:
                pass

    def _edge_zone(self, lx, ly):
        """缩放热区：返回 '', 'n','s','e','w','nw','ne','sw','se'。"""
        M = self._M
        x0, y0 = M, M
        x1, y1 = M + self._w, M + self._h
        pad = self._px(2)
        if not (-pad <= lx <= x1 + M + pad and -pad <= ly <= y1 + M + pad):
            return ""
        corner = self._px(R.HIT_CORNER)
        edge = self._px(R.HIT_EDGE)
        if lx <= x0 + corner and ly <= y0 + corner:
            return "nw"
        if lx >= x1 - corner and ly <= y0 + corner:
            return "ne"
        if lx <= x0 + corner and ly >= y1 - corner:
            return "sw"
        if lx >= x1 - corner and ly >= y1 - corner:
            return "se"
        mode = ""
        if lx <= x0 + edge:
            mode += "w"
        elif lx >= x1 - edge:
            mode += "e"
        if ly <= y0 + edge:
            mode += "n"
        elif ly >= y1 - edge:
            mode += "s"
        return mode

    def _cursor_for(self, lx, ly, ctl=None):
        if ctl:
            return "hand2"
        mode = self._edge_zone(lx, ly)
        if mode:
            return _RESIZE_CURSORS.get(mode, "arrow")
        M = self._M
        if 0 <= lx <= self._w + 2 * M and 0 <= ly <= self._h + 2 * M:
            return "fleur"
        return "arrow"

    def _sync_pointer(self):
        if not self._geometry_ready or os.name != "nt":
            return
        if self._lang_open:
            return
        if self.passthrough:
            if self._chrome_visible:
                self._hide_chrome()
            self._set_cursor("arrow")
            return
        cx, cy = self._win32.cursor_pos()
        lx, ly = cx - self._x, cy - self._y
        M = self._M
        bw, bh = self._w + 2 * M, self._h + 2 * M
        if self._chrome_visible:
            hit = (0 <= lx < bw) and (0 <= ly < bh)
        else:
            # 未展开时把卡片上方一个控制条高度的区域也算作“接近卡片”，
            # 指针从上方靠近即展开控制条（展开后窗口上沿上移同样的高度，指针仍在内）。
            hit = (0 <= lx < bw) and (-self._chrome_h <= ly < bh)
        now = time.time()
        busy = (self._moving is not None or self._resizing is not None
                or self._slider_drag is not None)
        if hit:
            self._last_inside_ts = now
            if busy:
                return
            if not self._chrome_visible:
                self._show_chrome()
                # 展开后窗口上沿上移，重新取一次本地坐标
                lx, ly = cx - self._x, cy - self._y
            if self._chrome_visible:
                ctl = R.hit_test(self._get_chrome_layout(), lx, ly)
                self._set_hover(ctl)
                self._set_cursor(self._cursor_for(lx, ly, ctl))
            return
        if busy:
            return
        self._set_hover(None)
        self._set_cursor("arrow")
        if self._chrome_visible and (now - self._last_inside_ts) > HIDE_CHROME_DELAY:
            self._hide_chrome()

    # ================= 鼠标事件 =================
    def _on_motion(self, _e=None):
        if self.passthrough:
            return
        if self._moving is not None or self._resizing is not None or self._slider_drag is not None:
            return
        try:
            self._sync_pointer()
        except Exception:
            log.debug("指针同步失败", exc_info=True)

    def _on_press(self, _e=None):
        if self.passthrough:
            return
        try:
            self._handle_press()
        except Exception:
            log.exception("处理鼠标按下失败")

    def _handle_press(self):
        cx, cy = self._win32.cursor_pos()
        lx, ly = cx - self._x, cy - self._y
        self._last_inside_ts = time.time()
        if self._chrome_visible:
            ctl = R.hit_test(self._get_chrome_layout(), lx, ly)
            if ctl == "pass":
                self._pressed = "pass"
                self._render()
                return
            if ctl == "lang":
                self._pressed = "lang"
                self._render()
                self._open_lang_menu()
                return
            if ctl == "fminus":
                self._pressed = "fminus"
                self._step_font(-1)
                self._render()
                return
            if ctl == "fplus":
                self._pressed = "fplus"
                self._step_font(1)
                self._render()
                return
            if ctl == "slider":
                pct = self._pct_from_x(lx)
                self._slider_drag = pct
                self._apply_opacity_preview(pct)
                self._render()
                return
        mode = self._edge_zone(lx, ly)
        if mode:
            self._resizing = {
                "mode": mode, "x": cx, "y": cy,
                "x0": self._x, "y0": self._y, "w0": self._w, "stage0": self._stage_h,
            }
            self._hover = None
            return
        self._moving = {"x": cx, "y": cy, "x0": self._x, "y0": self._y}

    def _on_drag(self, _e=None):
        if self.passthrough:
            return
        try:
            self._handle_drag()
        except Exception:
            log.exception("处理鼠标拖动失败")

    def _handle_drag(self):
        cx, cy = self._win32.cursor_pos()
        if self._slider_drag is not None:
            pct = self._pct_from_x(cx - self._x)
            self._slider_drag = pct
            self._apply_opacity_preview(pct)
            self._render()
            return
        if self._moving is not None:
            nx = self._moving["x0"] + (cx - self._moving["x"])
            ny = self._moving["y0"] + (cy - self._moving["y"])
            if nx != self._x or ny != self._y:
                self._x, self._y = int(nx), int(ny)
                self._render()
            return
        if self._resizing is not None:
            dz = self._resizing
            mode = dz["mode"]
            d = cx - dz["x"]
            dy = cy - dz["y"]
            w0, stage0 = dz["w0"], dz["stage0"]
            x0, y0 = dz["x0"], dz["y0"]
            min_w = self._px(MIN_W)
            min_stage = self._px(MIN_STAGE_H)
            w, stage, x, y = w0, stage0, x0, y0
            if "e" in mode:
                w = max(min_w, w0 + d)
            if "w" in mode:
                w = max(min_w, w0 - d)
                x = x0 + (w0 - w)
            if "s" in mode:
                stage = max(min_stage, stage0 + dy)
            if "n" in mode:
                stage = max(min_stage, stage0 - dy)
                y = y0 + (stage0 - stage)
            if (w, stage, x, y) != (self._w, self._stage_h, self._x, self._y):
                self._w = int(w)
                self._stage_h = int(stage)
                self._h = int(stage + (self._chrome_h if self._chrome_visible else 0))
                self._x = int(x)
                self._y = int(y)
                self._refresh(anchor_bottom=False)

    def _on_release(self, _e=None):
        if self.passthrough:
            return
        try:
            if self._slider_drag is not None:
                pct = self._slider_drag
                self._slider_drag = None
                self._commit_opacity(pct)
                self._render()
                return
            if self._pressed is not None:
                name = self._pressed
                self._pressed = None
                if name == "pass":
                    cx, cy = self._win32.cursor_pos()
                    if self._chrome_visible and R.hit_test(self._get_chrome_layout(),
                                                           cx - self._x, cy - self._y) == "pass":
                        self.toggle_passthrough()
                        return
                self._render()
                return
            if self._moving is not None:
                self._moving = None
                self._clamp_position()
                self._render()
                return
            if self._resizing is not None:
                self._resizing = None
                self._clamp_position()
                wl = max(MIN_W, int(round(self._w / self.S)))
                hl = max(60, int(round(self._stage_h / self.S)))
                self._w = self._px(wl)
                self._base_stage = self._px(hl)
                self._stage_h = self._base_stage
                self._cfg["window_width"] = wl
                self._cfg["window_height"] = hl
                self._commit_config({"window_width": wl, "window_height": hl})
                self._refresh(anchor_bottom=True)
                return
        except Exception:
            log.exception("处理鼠标释放失败")

    def _on_right_click(self, _e=None):
        if self.passthrough:
            return
        try:
            cx, cy = self._win32.cursor_pos()
            self.menu.tk_popup(int(cx), int(cy))
        except Exception as e:
            log.debug("弹出右键菜单失败: %s", e)
        finally:
            try:
                self.menu.grab_release()
            except Exception:
                pass

    # ================= 控件动作 =================
    def _pct_from_x(self, lx):
        lay = self._get_chrome_layout()
        tr = lay["rects"].get("slider_track")
        if not tr:
            return int(round(self._opacity * 100))
        tx0, tx1 = tr[0], tr[2]
        t = (lx - tx0) / float(max(1, tx1 - tx0))
        return int(max(1, min(100, round(max(0.0, min(1.0, t)) * 100))))

    def _apply_opacity_preview(self, pct):
        pct = max(1, min(100, int(pct)))
        self._opacity = pct / 100.0
        self._last_visible_opacity = self._opacity

    def _commit_opacity(self, pct):
        pct = max(1, min(100, int(pct)))
        opacity = round(pct / 100.0, 2)
        if opacity < MIN_OPACITY:
            opacity = MIN_OPACITY
        self._cfg["opacity"] = opacity
        self._opacity = opacity
        self._last_visible_opacity = opacity
        self._render()
        self._commit_config({"opacity": opacity})

    def _select_lang(self, value):
        if not value or value == self._cfg.get("source_lang"):
            return
        self._cfg["source_lang"] = value
        self._update_lang_menu_var()
        self._commit_config({"source_lang": value})
        self._lang_open = False
        self._refresh(anchor_bottom=True)

    def _step_font(self, delta):
        cur = int(self._font_size)
        fs = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, cur + int(delta)))
        if fs == cur:
            return
        self._font_size = fs
        self._cfg["font_size"] = fs
        self._cap_layout_key = None
        self._cap_draw_key = None
        self._refresh(anchor_bottom=True)
        self._commit_config({"font_size": fs})

    def toggle_passthrough(self, icon=None, item=None):
        new_val = not self.passthrough
        self.passthrough = new_val
        self._cfg["passthrough"] = new_val
        self._hover = None
        self._pressed = None
        if new_val:
            # 开启穿透后不再显示控制条（控制条会拦截下层点击，且穿透后无法再点到自身）
            self._chrome_visible = False
            self._refresh(anchor_bottom=True)
        self._apply_passthrough(render=True)
        self._commit_config({"passthrough": new_val})
        log.info("鼠标穿透: %s", "开" if new_val else "关")

    def _clear_captions(self):
        self._text = ""
        self._source = ""
        self._draft_muted = False
        self._is_draft = False
        self._prev_items = []
        self._main_shown_at = 0.0
        self._stop_anim(render=False)
        self._pulse_indicator(False)
        self._refresh(anchor_bottom=True)

    # ================= 恢复可见（低透明度兜底） =================
    def restore_visibility(self):
        """恢复到可读的不透明度：回到上次值（至少 25%），并持久化。"""
        target = self._last_visible_opacity if self._last_visible_opacity >= MIN_OPACITY else DEFAULT_VISIBLE_OPACITY
        target = round(max(0.25, min(1.0, target)), 2)
        self._cfg["opacity"] = target
        self._opacity = target
        self._last_visible_opacity = target
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self._win32.raise_topmost(self._get_hwnd())
        except Exception:
            pass
        self._cap_draw_key = None
        self._refresh(anchor_bottom=True)
        self._commit_config({"opacity": target})
        log.info("悬浮窗已恢复可见，不透明度=%.2f", target)

    # ================= 外观与样式 =================
    def apply_style(self, cfg: dict):
        """应用完整配置：主题/字体、控制条状态、透明度、穿透与窗口几何。"""
        cfg = dict(cfg or {})
        old = self._cfg or {}
        self._cfg = cfg
        self._translate_on = bool(cfg.get("translate_enabled", True))
        self._show_source = bool(cfg.get("show_source", True))
        self._anim_on = bool(cfg.get("caption_anim", True))

        # 1) 字幕字体与颜色
        try:
            fs = int(cfg.get("font_size", DEFAULT_FONT_SIZE))
        except Exception:
            fs = DEFAULT_FONT_SIZE
        self._font_size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, fs))
        self._font_family = str(cfg.get("font_family") or DEFAULT_FONT_FAMILY)
        self._font_bold = bool(cfg.get("font_bold", True))
        self._text_color_rgb = R.hex_to_rgb(cfg.get("text_color", "#1F2329"), (31, 35, 41))
        self._source_color_rgb = R.hex_to_rgb(cfg.get("source_color", "#646A73"), (100, 106, 115))

        # 2) 主题（背景色派生整套浅色/深色令牌）
        new_bg = str(cfg.get("bg_color", "#FFFFFF"))
        if new_bg != self._theme_key:
            self._theme_key = new_bg
            self._theme = R.build_theme(new_bg)
            self._card_key = None
            self._cap_draw_key = None
            self._chrome_key = None
            self._rebuild_menus()

        # 3) 语言
        self._update_lang_menu_var()

        # 4) 透明度（最低 1%）
        try:
            opacity = max(MIN_OPACITY, min(1.0, float(cfg.get("opacity", DEFAULT_VISIBLE_OPACITY))))
        except Exception:
            opacity = DEFAULT_VISIBLE_OPACITY
        self._opacity = opacity
        if opacity >= MIN_OPACITY:
            self._last_visible_opacity = opacity

        # 5) 鼠标穿透
        new_pt = bool(cfg.get("passthrough", False))
        if new_pt != self.passthrough:
            self.passthrough = new_pt
            if new_pt:
                self._chrome_visible = False
                self._hover = None
                self._pressed = None
            self._apply_passthrough(render=False)

        # 6) 窗口几何：仅当配置尺寸与上次不同时重设
        try:
            req_w_l = int(cfg.get("window_width", 900))
        except Exception:
            req_w_l = 900
        try:
            req_h_l = int(cfg.get("window_height", 120))
        except Exception:
            req_h_l = 120
        req_w_l = max(MIN_W, min(4000, req_w_l))
        req_h_l = max(60, min(800, req_h_l))
        try:
            old_w_l = int(old.get("window_width", req_w_l))
            old_h_l = int(old.get("window_height", req_h_l))
        except Exception:
            old_w_l, old_h_l = req_w_l, req_h_l
        size_changed = (not self._geometry_ready or old_w_l != req_w_l or old_h_l != req_h_l)
        if size_changed:
            self._w = self._px(req_w_l)
            self._base_stage = self._px(req_h_l)
            self._stage_h = self._base_stage
            self._cap_layout_key = None
            self._cap_draw_key = None
            if not self._geometry_ready:
                self._chrome_visible = False
                self._h = self._stage_h
                self._position_initial()
                self._geometry_ready = True
            self._refresh(anchor_bottom=True)
        else:
            self._refresh(anchor_bottom=True)

        log.info(
            "样式已应用: %dx%d(逻辑%dx%d) 字体 %s %dpx 粗体%s 背景%s 不透明度%.2f 穿透%s",
            self._w, self._h, req_w_l, req_h_l, self._font_family, self._font_size,
            self._font_bold, self._theme_key, self._opacity, self.passthrough,
        )

    # ================= 字幕内容与动效 =================
    def _stop_anim(self, render=True):
        if self._anim_job is not None:
            try:
                self.root.after_cancel(self._anim_job)
            except Exception:
                pass
            self._anim_job = None
        changed = (self._anim_alpha < 0.999 or self._anim_dy != 0.0)
        self._anim_alpha = 1.0
        self._anim_dy = 0.0
        if render and changed:
            self._render()

    def _start_caption_anim(self):
        """译文轻动效：0.24 秒淡入 + 轻微上浮（只作用于字幕图层，不动窗口透明度）。"""
        if self._anim_job is not None:
            try:
                self.root.after_cancel(self._anim_job)
            except Exception:
                pass
            self._anim_job = None
        if not self._anim_on:
            self._anim_alpha = 1.0
            self._anim_dy = 0.0
            self._render()
            return
        frames, total_ms = 10, 240
        rise = float(self._px(7))

        def step(i):
            if i >= frames:
                self._anim_alpha = 1.0
                self._anim_dy = 0.0
                self._anim_job = None
                self._render()
                return
            t = i / float(frames)
            e = 1.0 - (1.0 - t) ** 2
            self._anim_alpha = max(0.0, min(1.0, e))
            self._anim_dy = (1.0 - e) * rise
            self._render()
            self._anim_job = self.root.after(max(8, int(total_ms / frames)), lambda: step(i + 1))

        step(0)

    def _push_prev(self, text: str):
        """把上一句主槽译文压入历史栈（旧→新，最多 MAX_PREV_SENTENCES 句）。"""
        t = (text or "").strip()
        if not t:
            return
        if self._prev_items and self._prev_items[-1].get("text") == t:
            return
        self._prev_items.append({"text": t, "shown_at": time.monotonic()})
        while len(self._prev_items) > MAX_PREV_SENTENCES:
            self._prev_items.pop(0)

    def show_caption(self, text: str, kind: str, source: str = ""):
        """更新字幕（必须在主线程调用：WS 线程通过 _ui_q 投递）。

        滚动字幕栈：
          - translation / final（翻译关闭）提交为主槽，旧主槽进入上方历史栈；
          - draft（翻译关闭）只占主槽作临时灰字预览，同一句反复更新不重复入栈；
          - translation（翻译开启）不显示草稿，旧主槽一直保留到新译文到达再降级为历史句。
        """
        try:
            translate_on = self._translate_on
            show_source = self._show_source
            if kind == "draft":
                if not translate_on:
                    raw = (text or "").strip()
                    if not raw:
                        return
                    if not self._is_draft:
                        # 新句子的首个草稿：把上一句已定稿的译文移入历史栈
                        if self._text.strip() and not self._draft_muted:
                            self._push_prev(self._text)
                        self._is_draft = True
                        self._main_shown_at = time.monotonic()
                    self._stop_anim(render=False)
                    self._text = "… " + raw
                    self._draft_muted = True
                    self._source = ""
                    self._pulse_indicator(False)
                    self._refresh(anchor_bottom=True)
                else:
                    self._pulse_indicator(True)
            elif kind == "translation":
                new_text = (text or "").strip()
                if not new_text:
                    return
                if self._is_draft:
                    # 上一句还是草稿（例如中途切换了翻译开关），丢弃草稿不污染历史
                    self._is_draft = False
                elif self._text.strip():
                    if self._text.strip() == new_text:
                        # 同一句译文重复到达：不重复入栈，仅更新原文
                        self._source = source if (show_source and source) else ""
                        self._draft_muted = False
                        self._pulse_indicator(False)
                        self._refresh(anchor_bottom=True)
                        return
                    self._push_prev(self._text)
                self._draft_muted = False
                self._is_draft = False
                self._text = new_text
                self._source = source if (show_source and source) else ""
                self._main_shown_at = time.monotonic()
                self._pulse_indicator(False)
                if self._anim_on:
                    self._anim_alpha = 0.0
                    self._anim_dy = float(self._px(7))
                else:
                    self._anim_alpha = 1.0
                    self._anim_dy = 0.0
                self._refresh(anchor_bottom=True)
                self._start_caption_anim()
            else:
                if not translate_on:
                    new_text = (text or "").strip()
                    if not new_text:
                        return
                    self._draft_muted = False
                    if self._is_draft:
                        # 同句草稿转正：原地替换，不再压入历史
                        self._is_draft = False
                    elif self._text.strip():
                        if self._text.strip() == new_text:
                            self._pulse_indicator(False)
                            self._refresh(anchor_bottom=True)
                            return
                        self._push_prev(self._text)
                    self._text = new_text
                    self._source = ""
                    self._main_shown_at = time.monotonic()
                    self._pulse_indicator(False)
                    self._refresh(anchor_bottom=True)
        except Exception:
            log.exception("更新字幕失败")

    def _clear_from_event(self):
        """句子边界：保留上一句字幕直到下一句译文替换，不出现空白/占位闪烁。"""
        self._stop_anim(render=False)
        self._pulse_indicator(False)
        self._render()

    # ================= 窗口句柄 / 分层 / 穿透 =================
    def _get_hwnd(self):
        if self._hwnd is None and os.name == "nt":
            try:
                self._hwnd = self._win32.parent_hwnd(self.root.winfo_id())
            except Exception:
                self._hwnd = None
        return self._hwnd

    def _apply_passthrough(self, render=True):
        if os.name != "nt":
            return
        try:
            hwnd = self._get_hwnd()
            if not hwnd:
                return
            style = self._win32.exstyle(hwnd) | WS_EX_LAYERED
            if self.passthrough:
                style |= WS_EX_TRANSPARENT
            else:
                style &= ~WS_EX_TRANSPARENT
            self._win32.set_exstyle(hwnd, style)
            if render:
                self._render()
        except Exception as e:
            log.warning("设置穿透失败: %s", e)

    def _reveal(self):
        try:
            self.root.deiconify()
            self.root.update_idletasks()
            self._hwnd = None
            hwnd = self._get_hwnd()
            if hwnd:
                style = self._win32.exstyle(hwnd) | WS_EX_LAYERED
                if self.passthrough:
                    style |= WS_EX_TRANSPARENT
                else:
                    style &= ~WS_EX_TRANSPARENT
                self._win32.set_exstyle(hwnd, style)
            self.root.lift()
            self.root.attributes("-topmost", True)
            if hwnd:
                self._win32.raise_topmost(hwnd)
            self._card_key = None
            self._chrome_key = None
            self._cap_draw_key = None
            self._render()
        except Exception:
            log.exception("显示悬浮窗失败")

    # ================= 定时器 =================
    def _pump(self):
        try:
            while True:
                fn = self._ui_q.get_nowait()
                try:
                    fn()
                except Exception:
                    log.exception("UI 任务失败")
        except queue.Empty:
            pass
        except Exception:
            pass
        finally:
            try:
                self._pump_job = self.root.after(UI_PUMP_MS, self._pump)
            except Exception:
                self._pump_job = None

    def _tick(self):
        try:
            self._sync_pointer()
        except Exception:
            log.debug("指针轮询失败", exc_info=True)
        finally:
            try:
                self._tick_job = self.root.after(POINTER_POLL_MS, self._tick)
            except Exception:
                self._tick_job = None

    # ================= 外部命令 / 主循环 =================
    def _cleanup_pid_file(self):
        try:
            pidfile = os.path.join(C.DATA_DIR, "overlay.pid")
            if os.path.isfile(pidfile):
                with open(pidfile, encoding="utf-8") as f:
                    raw = f.read().strip()
                if raw.startswith("{"):
                    pid = int(json.loads(raw).get("pid", 0))
                else:
                    pid = int(raw)
                if pid == os.getpid():
                    os.remove(pidfile)
        except Exception:
            pass

    def _quit(self):
        log.info("关闭悬浮字幕窗")
        for job in (self._tick_job, self._pump_job, self._control_job,
                    self._anim_job, self._pulse_job):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        self._tick_job = self._pump_job = self._control_job = None
        self._anim_job = self._pulse_job = None
        self._cleanup_pid_file()
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        t = threading.Thread(target=self._ws_loop, daemon=True, name="sublingo-overlay-ws")
        t.start()
        self._pump_job = self.root.after(UI_PUMP_MS, self._pump)
        self._tick_job = self.root.after(POINTER_POLL_MS, self._tick)
        self._control_job = self.root.after(300, self._check_control)
        self.root.mainloop()

    def _write_sig(self, cmd, cmd_ts):
        """向托盘写入命令回执：证明该命令已被真正消费。"""
        try:
            sig = os.path.join(C.DATA_DIR, "overlay_sig.json")
            tmp = f"{sig}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"cmd": cmd, "cmd_ts": cmd_ts, "pid": os.getpid()}, f)
            os.replace(tmp, sig)
        except Exception as e:
            log.debug("写命令回执失败: %s", e)

    def _check_control(self):
        """检查控制文件（供托盘/外部触发穿透切换、清屏、恢复显示）。

        命令为 JSON {"cmd":..., "ts":...}；执行后写回执，托盘据此确认命令被消费。
        兼容旧版纯文本命令；读后先 remove 再执行，避免执行失败被反复处理。
        """
        flag = os.path.join(C.DATA_DIR, "overlay_cmd.txt")
        try:
            if os.path.isfile(flag):
                with open(flag, "r", encoding="utf-8") as f:
                    raw = f.read().strip()
                try:
                    os.remove(flag)
                except FileNotFoundError:
                    pass
                cmd, cmd_ts = raw, 0.0
                if raw.startswith("{"):
                    try:
                        obj = json.loads(raw)
                        cmd = obj.get("cmd", "")
                        cmd_ts = float(obj.get("ts", 0))
                    except Exception:
                        cmd = ""
                if cmd == "toggle_passthrough":
                    self.toggle_passthrough()
                elif cmd == "clear":
                    self._clear_captions()
                elif cmd == "restore_visible":
                    self.restore_visibility()
                else:
                    cmd = ""
                if cmd:
                    self._write_sig(cmd, cmd_ts)
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("处理外部命令失败: %s", e)
        try:
            self._control_job = self.root.after(300, self._check_control)
        except Exception:
            self._control_job = None

    def _ws_loop(self):
        import asyncio
        import websockets

        def post(fn):
            self._ui_q.put(fn)

        while True:
            try:
                async def listen():
                    async with websockets.connect(f"ws://{C.WS_HOST}:{C.WS_PORT}{C.WS_PATH}") as ws:
                        post(lambda: self._set_conn_status("已连接"))
                        async for msg in ws:
                            ev = json.loads(msg)
                            etype = ev.get("type")
                            if etype == "draft":
                                txt = ev.get("text", "")
                                post(lambda t=txt: self.show_caption(t, "draft"))
                            elif etype == "final":
                                txt = ev.get("text", "")
                                post(lambda t=txt: self.show_caption(t, "final"))
                            elif etype == "translation":
                                txt = ev.get("text", "")
                                src = ev.get("source", "")
                                post(lambda t=txt, s=src: self.show_caption(t, "translation", s))
                            elif etype == "sentence_end":
                                post(self._clear_from_event)
                            elif etype == "status":
                                st = "已连接" if ev.get("running") else "引擎已停止"
                                post(lambda s=st: self._set_conn_status(s))
                            elif etype == "config":
                                c = ev.get("config") or {}
                                post(lambda cc=c: self.apply_style(cc))

                asyncio.run(listen())
            except Exception as e:
                log.warning("WS 连接失败，2秒后重试: %s", str(e)[:80])
                post(lambda: self._set_conn_status("重连中…"))
                time.sleep(2)


def main():
    try:
        from .desktop_support import setup_app_logging
        setup_app_logging("overlay")
    except Exception:
        logging.basicConfig(level=logging.INFO)
    overlay = SubtitleOverlay()
    overlay.run()


if __name__ == "__main__":
    main()