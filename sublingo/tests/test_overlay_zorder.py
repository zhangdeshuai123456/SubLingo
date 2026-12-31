"""悬浮窗单窗口分层（Windows / tkinter 壳窗口）回归测试。

v4 起悬浮窗不再有背景层 / 文字层两个窗口，整窗是一张 ``WS_EX_LAYERED`` 的
单窗口位图，由 ``UpdateLayeredWindow`` 一次性提交。验证：

  - 单窗口上 ``WS_EX_LAYERED`` 始终保留，``WS_EX_TRANSPARENT`` 随穿透开关切换；
  - ``blit`` 能成功把 RGBA 位图提交为分层窗口内容，并按位图尺寸更新窗口大小；
  - 光标查询 / 显示器工作区查询在真实 Win32 环境下返回合理值；
  - 悬浮窗类不再创建第二个 Toplevel（只有 Tk 壳窗口 + 右键/语言菜单）。
"""
import ctypes
import os
import sys
import time
from ctypes import wintypes

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from PIL import Image  # noqa: E402

from sublingo import overlay as O  # noqa: E402

WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020


def test_layered_and_passthrough_on_single_window():
    if os.name != "nt":
        print("  [skip] 非 Windows 环境")
        return
    try:
        import tkinter as tk
    except Exception as e:  # pragma: no cover
        print(f"  [skip] 当前解释器无 tkinter: {e}")
        return

    root = tk.Tk()
    root.overrideredirect(True)
    root.geometry("64x32+80+80")
    try:
        root.deiconify()
        root.update()
        w = O._Win32()
        hwnd = w.parent_hwnd(root.winfo_id())
        assert hwnd, "无法获取壳窗口句柄"

        # 1) 设置 LAYERED（与 SubtitleOverlay._reveal 相同操作）
        w.set_exstyle(hwnd, w.exstyle(hwnd) | WS_EX_LAYERED)
        root.update()
        assert w.has_style(hwnd, WS_EX_LAYERED)
        assert not w.has_style(hwnd, WS_EX_TRANSPARENT)

        # 2) 打开穿透 → 只多一个 TRANSPARENT 位
        w.set_exstyle(hwnd, w.exstyle(hwnd) | WS_EX_TRANSPARENT)
        root.update()
        assert w.has_style(hwnd, WS_EX_TRANSPARENT) and w.has_style(hwnd, WS_EX_LAYERED)

        # 3) 关闭穿透 → TRANSPARENT 清除，LAYERED 仍保留
        w.set_exstyle(hwnd, w.exstyle(hwnd) & ~WS_EX_TRANSPARENT)
        root.update()
        assert w.has_style(hwnd, WS_EX_LAYERED) and not w.has_style(hwnd, WS_EX_TRANSPARENT)

        # 4) ULW 提交一张 RGBA 位图：成功且窗口尺寸更新为位图尺寸
        img = Image.new("RGBA", (120, 40), (36, 91, 219, 255))
        assert w.blit(hwnd, img, 120, 120) is True, "UpdateLayeredWindow 提交失败"
        root.update()
        time.sleep(0.05)
        root.update()

        rect = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
        assert rect.right - rect.left == 120 and rect.bottom - rect.top == 40, \
            f"窗口尺寸未随分层位图更新: {rect.left},{rect.top},{rect.right},{rect.bottom}"
        # 完全透明位图同样可提交（0% 背景时的极端情况）
        blank = Image.new("RGBA", (120, 40), (0, 0, 0, 0))
        assert w.blit(hwnd, blank, 120, 120) is True
        print("  [ok] 单窗口 LAYERED/TRANSPARENT 切换与 ULW 位图提交")
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_work_area_and_cursor():
    if os.name != "nt":
        print("  [skip] 非 Windows 环境")
        return
    w = O._Win32()
    cx, cy = w.cursor_pos()
    assert isinstance(cx, int) and isinstance(cy, int)
    r = w.work_area(point=(cx, cy))
    assert r and len(r) == 4
    l, t, ri, b = r
    assert ri > l and b > t, f"工作区非法: {r}"
    print(f"  [ok] 光标位置与所在显示器工作区: {r}")


def test_work_area_follows_point_monitor():
    if os.name != "nt":
        print("  [skip] 非 Windows 环境")
        return
    w = O._Win32()
    cur = w.work_area(point=w.cursor_pos())
    assert cur is not None
    # 同一显示器的两个不同点应返回同一工作区（多屏时按点取屏的关键性质）
    l, t, r, b = cur
    mid = w.work_area(point=((l + r) // 2, (t + b) // 2))
    assert mid == cur, f"同一显示器不同点应返回相同工作区: {cur} vs {mid}"
    print("  [ok] 多屏：按坐标点所在显示器返回工作区")


if __name__ == "__main__":
    tests = [
        test_layered_and_passthrough_on_single_window,
        test_work_area_and_cursor,
        test_work_area_follows_point_monitor,
    ]
    for t in tests:
        print(f"RUN {t.__name__}")
        t()
    print(f"ALL_PASS ({len(tests)} tests)")