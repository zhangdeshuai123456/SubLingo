"""回归测试：托盘"退出全部"卡死修复（2026-12-16）。

问题：pystray 在 Windows 上从菜单回调线程同步调用 icon.stop() 时，
停止信号可能被仍在执行的菜单消息循环吞掉，icon.run() 不返回，
导致子进程虽已结束、托盘进程却残留为无法退出的孤儿。

修复：quit_all 改为异步发送停止信号 + 看门狗超时强制退出兜底，
并对重复点击做幂等处理。

本测试不启动真实托盘、不结束真实进程，只验证控制流。

运行：python -m sublingo.tests.test_tray_quit
"""
import threading
import time
import unittest
from unittest import mock

from sublingo import tray


class TrayQuitTest(unittest.TestCase):

    def _make_app(self):
        """构造 TrayApp 但不触发 GUI 主循环。"""
        with mock.patch.object(tray.pystray, "Icon"), \
             mock.patch.object(tray.pystray, "Menu"), \
             mock.patch.object(tray.pystray, "MenuItem"):
            return tray.TrayApp()

    def test_quit_all_idempotent(self):
        """重复点击退出：第二次直接返回，不重复停子进程、不重复起看门狗。"""
        app = self._make_app()
        app._quitting.set()  # 模拟退出流程已在进行
        with mock.patch.object(app, "stop_engine") as se, \
             mock.patch.object(app, "hide_overlay") as ho, \
             mock.patch.object(tray.threading, "Thread") as th:
            app.quit_all()
        se.assert_not_called()
        ho.assert_not_called()
        th.assert_not_called()
        print("  [ok] 重复点击幂等，不重复停子进程")

    def test_quit_all_stops_children_then_spawns_watchdog(self):
        """首次退出：停引擎→停悬浮窗→起异步看门狗线程。"""
        app = self._make_app()
        with mock.patch.object(app, "stop_engine") as se, \
             mock.patch.object(app, "hide_overlay") as ho, \
             mock.patch.object(tray.threading, "Thread") as th:
            app.quit_all()
        self.assertTrue(app._quitting.is_set())
        se.assert_called_once_with(notify=False)
        ho.assert_called_once_with(notify=False)
        th.assert_called_once()
        kwargs = th.call_args.kwargs
        self.assertEqual(kwargs.get("name"), "sublingo-quit-watchdog")
        self.assertTrue(kwargs.get("daemon"))
        print("  [ok] 首次退出顺序正确：停引擎→停悬浮窗→起看门狗")

    def test_watchdog_calls_icon_stop(self):
        """看门狗先调用 icon.stop() 发送停止信号。"""
        app = self._make_app()
        app.icon = mock.Mock()
        with mock.patch.object(tray.time, "sleep"), \
             mock.patch.object(tray.os, "_exit"):
            app._stop_icon_and_watchdog()
        app.icon.stop.assert_called_once_with()
        print("  [ok] 看门狗异步调用 icon.stop()")

    def test_watchdog_force_exits_on_timeout(self):
        """超时后执行 os._exit(0) 强制退出兜底。"""
        app = self._make_app()
        app.icon = mock.Mock()
        with mock.patch.object(tray.time, "sleep") as slp, \
             mock.patch.object(tray.os, "_exit") as exit_mock:
            app._stop_icon_and_watchdog()
        slp.assert_called_once_with(tray.TrayApp.QUIT_WATCHDOG_S)
        exit_mock.assert_called_once_with(0)
        print("  [ok] 超时执行 os._exit(0) 强退兜底")

    def test_watchdog_survives_stop_exception(self):
        """icon.stop() 抛异常时仍走强退兜底，不会卡死。"""
        app = self._make_app()
        app.icon = mock.Mock()
        app.icon.stop.side_effect = RuntimeError("stop failed")
        with mock.patch.object(tray.time, "sleep"), \
             mock.patch.object(tray.os, "_exit") as exit_mock:
            app._stop_icon_and_watchdog()
        exit_mock.assert_called_once_with(0)
        print("  [ok] stop 异常时仍执行强退兜底")


if __name__ == "__main__":
    unittest.main(verbosity=2)
