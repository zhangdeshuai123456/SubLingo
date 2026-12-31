"""SubLingo 桌面端启动入口（GUI，无控制台窗口）。

用法：
    pythonw -m sublingo.desktop                    桌面快捷方式 / 开始菜单使用
    python  -m sublingo.desktop --open-console     启动完成后自动打开 Web 控制台
    python  -m sublingo.desktop --check            环境自检（不启动应用）
    python  -m sublingo.desktop --version          显示版本

启动流程：
    1. 初始化滚动日志（写入数据目录的 logs/desktop.log）
    2. 设置 Windows AppUserModelID，便于任务栏/通知正确归属到 SubLingo
    3. 通过命名互斥量保证单实例：重复启动时打开控制台并提示，而不是再起一个托盘
    4. 进入托盘主循环：托盘图标立即可见 → 拉起引擎 → 引擎就绪后显示悬浮字幕窗
    5. 任何启动失败都落盘日志并弹出原生错误对话框（含错误详情、Python 路径、日志位置）
"""
import argparse
import logging
import os
import sys
import webbrowser

from . import appinfo as A

log = logging.getLogger("sublingo.desktop")


def _ensure_std_streams():
    """pythonw 下 sys.stdout/sys.stderr 为 None，argparse/print 需要兜底。"""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _set_app_user_model_id():
    """显式声明 AppUserModelID，使通知/任务栏分组归属 SubLingo。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(A.APP_ID)
    except Exception as e:
        log.debug("设置 AppUserModelID 失败（忽略）: %s", e)


def _init_logging():
    """尽早初始化文件日志；返回日志路径（失败返回 None）。"""
    try:
        from .desktop_support import setup_app_logging
        return setup_app_logging("desktop")
    except Exception:
        return None


def _log_hint(logfile):
    return logfile or os.path.join(A.FALLBACK_LOG_DIR, "desktop.log")


def _fatal(title, exc, logfile):
    """启动失败：写日志 + 原生错误对话框，绝不静默退出。"""
    log_path = _log_hint(logfile)
    log.exception("%s: %s", title, exc)
    if isinstance(exc, ModuleNotFoundError):
        reason = f"缺少依赖模块 {exc.name!r}（{exc}）"
        hint = "请确认已激活安装依赖的 Python 环境（pip install -r requirements.txt），或执行环境自检：python -m sublingo.desktop --check"
    elif isinstance(exc, ImportError):
        reason = f"模块导入失败：{exc}"
        hint = "请确认已激活安装依赖的 Python 环境（pip install -r requirements.txt），或执行环境自检：python -m sublingo.desktop --check"
    else:
        reason = f"{type(exc).__name__}: {exc}"
        hint = "请查看日志中的详细堆栈；若问题持续，可先运行环境自检：python -m sublingo.desktop --check"

    msg = (
        f"{title}。\n\n"
        f"错误：{reason}\n\n"
        f"Python：{sys.executable}\n"
        f"程序目录：{A.ROOT}\n"
        f"日志文件：{log_path}\n\n"
        f"{hint}"
    )
    try:
        from .desktop_support import show_message
        show_message(msg, f"{A.APP_NAME} 启动失败", error=True)
    except Exception:
        log.exception("无法显示错误对话框")


def _api_status(timeout=1.5):
    """查询本地服务状态；未启动或超时返回 None。"""
    import json
    import urllib.request
    from . import config as C
    try:
        with urllib.request.urlopen(
            f"http://{C.WS_HOST}:{C.WS_PORT}/api/status", timeout=timeout
        ) as resp:
            return json.load(resp)
    except Exception:
        return None


def _handle_already_running():
    """重复启动：把已有实例的控制台带到用户面前并说明情况。"""
    log.info("检测到已有实例在运行，跳过重复启动")
    from . import config as C
    from .desktop_support import show_message

    status = _api_status()
    if status is not None:
        url = f"http://{C.WS_HOST}:{C.WS_PORT}/"
        try:
            webbrowser.open(url)
        except Exception:
            log.exception("打开控制台失败")
        show_message(
            "SubLingo 已在运行。\n\n"
            f"已为你打开 Web 控制台：{url}\n"
            "也可以右键点击系统托盘中的 SubLingo 图标进行操作。",
            f"{A.APP_NAME} 已在运行",
            info=True,
        )
    else:
        show_message(
            "SubLingo 已在运行，但本地服务暂时未就绪（可能仍在启动，或引擎已停止）。\n\n"
            "请稍候片刻，然后右键点击系统托盘中的 SubLingo 图标，"
            "选择“打开控制台”或“重启引擎”。",
            f"{A.APP_NAME} 已在运行",
            info=True,
        )


def _run_self_check():
    """环境自检：仅检查依赖与资源，不启动引擎、不弹窗。"""
    ok = True

    def report(flag, name, detail):
        nonlocal ok
        if not flag:
            ok = False
        mark = "OK  " if flag else "FAIL"
        print(f"[{mark}] {name}: {detail}")

    print(f"{A.APP_NAME} {A.APP_VERSION} 环境自检")
    print(f"  程序目录: {A.ROOT}")
    print(f"  Python  : {sys.executable}")

    pyw = sys.executable.replace("python.exe", "pythonw.exe") if os.name == "nt" else sys.executable
    report(os.path.isfile(pyw), "无控制台解释器 pythonw", pyw)
    report(os.path.isfile(A.ICON_PATH), "应用图标", A.ICON_PATH)

    deps = [
        ("pystray", "pystray"),
        ("PIL", "Pillow"),
        ("aiohttp", "aiohttp"),
        ("websockets", "websockets"),
        ("soundcard", "soundcard"),
        ("numpy", "numpy"),
        ("faster_whisper", "faster-whisper"),
    ]
    for mod, label in deps:
        try:
            __import__(mod)
            report(True, f"依赖 {label}", "已安装")
        except Exception as e:
            report(False, f"依赖 {label}", f"无法导入: {e}")

    try:
        from . import config as C
        os.makedirs(C.LOG_DIR, exist_ok=True)
        probe = os.path.join(C.LOG_DIR, ".write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        report(True, "日志目录可写", C.LOG_DIR)
        report(os.path.isdir(C.DATA_DIR), "数据目录", C.DATA_DIR)
    except Exception as e:
        report(False, "数据目录", str(e))

    status = _api_status(timeout=1.0)
    if status is None:
        print("[INFO] 当前没有 SubLingo 服务在运行（端口 8761 未响应）")
    else:
        print(f"[INFO] 检测到 SubLingo 服务正在运行，引擎状态 running={status.get('running')}")

    print("自检结果:", "通过" if ok else "存在问题，请根据上述 FAIL 项修复")
    return 0 if ok else 1


def _parse_args(argv):
    parser = argparse.ArgumentParser(prog="sublingo.desktop", add_help=True)
    parser.add_argument("--open-console", action="store_true",
                        help="启动后待本地服务就绪时打开 Web 控制台")
    parser.add_argument("--check", action="store_true",
                        help="执行环境自检后退出，不启动应用")
    parser.add_argument("--version", action="store_true", help="显示版本后退出")
    return parser.parse_args(argv)


def main(argv=None):
    _ensure_std_streams()
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    if args.version:
        print(f"{A.APP_NAME} {A.APP_VERSION}")
        return 0
    if args.check:
        return _run_self_check()

    logfile = _init_logging()
    log.info("启动 %s %s (Python %s)", A.APP_NAME, A.APP_VERSION, sys.executable)
    _set_app_user_model_id()

    # 延迟导入：即使托盘依赖缺失，也能走统一的错误对话框
    try:
        from .desktop_support import AlreadyRunning
        from . import tray
    except Exception as e:
        _fatal("加载 SubLingo 运行时失败", e, logfile)
        return 1

    try:
        tray.run_tray(open_console_on_start=args.open_console)
        log.info("SubLingo 已正常退出")
        return 0
    except AlreadyRunning:
        _handle_already_running()
        return 0
    except Exception as e:
        _fatal("SubLingo 启动失败", e, logfile)
        return 1


if __name__ == "__main__":
    sys.exit(main())
