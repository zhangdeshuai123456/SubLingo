"""桌面端运行支撑：单实例锁、文件日志、原生消息框。

这些工具刻意只依赖标准库（Windows 上额外使用 ctypes），
以便在启动最早阶段（依赖尚未加载、甚至导入失败时）也能给出清晰反馈。
"""
import logging
import logging.handlers
import os
import tempfile

from . import appinfo as A


class AlreadyRunning(RuntimeError):
    """已有 SubLingo 实例在运行。"""


class SingleInstance:
    """进程级单实例锁。

    Windows 使用命名互斥量（CreateMutexW）：进程退出（含崩溃）时由系统自动释放，
    不存在残留锁文件问题；其它平台退化为本地回环端口占用检测。
    """

    def __init__(self, name=A.SINGLETON_NAME):
        self.name = name
        self._handle = None
        self._sock = None

    def acquire(self) -> bool:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            handle = k32.CreateMutexW(None, False, self.name)
            err = ctypes.get_last_error()
            if not handle:
                # 极端情况下无法创建互斥量（如权限受限）：不阻止启动，交由后续逻辑兜底
                return True
            if err == 183:  # ERROR_ALREADY_EXISTS
                k32.CloseHandle(handle)
                return False
            self._handle = handle
            self._k32 = k32
            return True

        # 非 Windows：占用本地固定端口作为锁，进程退出后由内核回收
        import socket
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 47611))
            sock.listen(1)
        except OSError:
            sock.close()
            return False
        self._sock = sock
        return True

    def release(self):
        if self._handle is not None and os.name == "nt":
            try:
                self._k32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def __enter__(self):
        if not self.acquire():
            raise AlreadyRunning("SubLingo 已在运行")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def setup_app_logging(name="desktop", level=logging.INFO):
    """配置文件日志（滚动，UTF-8），返回日志文件路径。

    无控制台入口（pythonw）下 stderr 不可见，所有异常与启动信息都必须落盘。
    """
    try:
        from . import config as C
        log_dir = C.LOG_DIR
    except Exception:
        log_dir = A.FALLBACK_LOG_DIR
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception:
        log_dir = tempfile.gettempdir()
        os.makedirs(log_dir, exist_ok=True)
    logfile = os.path.join(log_dir, f"{name}.log")

    root = logging.getLogger()
    if any(getattr(h, "_sublingo_handler", False) for h in root.handlers):
        return logfile
    handler = logging.handlers.RotatingFileHandler(
        logfile, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    ))
    handler._sublingo_handler = True
    root.addHandler(handler)
    root.setLevel(level)
    return logfile


def show_message(text, title=None, error=False, info=False, topmost=True):
    """显示原生消息框；非 Windows 或失败时退回日志输出。

    使用 MessageBoxW 而非 tkinter：不依赖 GUI 库，可在依赖导入失败时使用，
    且不会在 pythonw 下触发额外的根窗口。
    """
    title = title or A.APP_NAME
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            flags = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
            flags |= 0x10000  # MB_SETFOREGROUND
            if topmost:
                flags |= 0x40000  # MB_TOPMOST
            fn = ctypes.windll.user32.MessageBoxW
            fn.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
            fn.restype = ctypes.c_int
            fn(None, str(text), str(title), flags)
            return
        except Exception:
            pass
    logging.getLogger("sublingo.ui").info("%s: %s", title, text)
