"""SubLingo 系统托盘控制器：统一管理引擎与悬浮窗的启停。

推荐入口（桌面应用形态）：pythonw -m sublingo.desktop
调试入口：python -m sublingo.tray / python -m sublingo.desktop

托盘菜单：
  - 引擎状态 / 悬浮窗状态（只读显示）
  - 启动/重启/停止引擎
  - 显示/隐藏悬浮窗
  - 切换鼠标穿透 / 清屏
  - 打开控制台（左键单击托盘图标也会触发）/ 打开日志目录
  - 退出全部

关键实现：
  1. 引擎入口必须是 "-m sublingo"（server.py 无 __main__，
     "-m sublingo.server" 不会启动服务）。
  2. 单实例：通过命名互斥量保证同一会话只有一个托盘实例；
     重复启动由 desktop.py 转为"打开控制台并提示"。
  3. 若本地服务已存在但引擎处于停止状态（例如在控制台点了停止），
     直接调用 /api/start 复用服务，不再另起进程抢占 8761 端口。
  4. 子进程用 pythonw 启动（Windows 无控制台窗口），符合常驻托盘形态。
  5. 启动失败不静默：写入日志 + 系统通知 + 错误对话框（含日志位置与日志尾部）。
"""
import glob
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

import pystray
from PIL import Image, ImageDraw

try:
    import psutil
except ImportError:  # 极端兜底：无 psutil 时降级到 tasklist/PowerShell
    psutil = None

from . import appinfo as A
from . import config as C
from .desktop_support import AlreadyRunning, SingleInstance, show_message

log = logging.getLogger("sublingo.tray")

PY = sys.executable
PYW = PY.replace("python.exe", "pythonw.exe") if os.name == "nt" else PY
if not os.path.isfile(PYW):
    PYW = PY
PROJECT = A.ROOT
ENGINE_PID_FILE = os.path.join(C.DATA_DIR, "engine.pid")
OVERLAY_PID_FILE = os.path.join(C.DATA_DIR, "overlay.pid")
CMD_FILE = os.path.join(C.DATA_DIR, "overlay_cmd.txt")
SIG_FILE = os.path.join(C.DATA_DIR, "overlay_sig.json")  # 悬浮窗回执：命令已执行/窗口已就绪

START_TIMEOUT_S = 30.0
POLL_INTERVAL_S = 0.25


def _icon():
    """优先加载多尺寸 ICO，保证托盘/快捷方式图标清晰一致；失败时退回程序绘制。"""
    try:
        if os.path.isfile(A.ICON_PATH):
            with Image.open(A.ICON_PATH) as im:
                return im.convert("RGBA").copy()
    except Exception as e:
        logging.getLogger(__name__).warning("加载应用图标失败，使用内置绘制: %s", e)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([3, 10, 61, 54], radius=9, fill=(38, 38, 44, 255))
    d.text((17, 23), "SL", fill=(120, 200, 255, 255))
    return img


def _api(path, timeout=2.0):
    try:
        with urllib.request.urlopen(f"http://{C.WS_HOST}:{C.WS_PORT}{path}", timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def _api_post(path, timeout=2.0):
    try:
        req = urllib.request.Request(
            f"http://{C.WS_HOST}:{C.WS_PORT}{path}", data=b"", method="POST"
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def _server_up():
    return _api("/api/status", timeout=1.0) is not None


def _engine_alive():
    d = _api("/api/status", timeout=1.0)
    return bool(d and d.get("running"))


def _pid_alive(pidfile):
    """判断 PID 文件中的进程是否存活。

    关键：中文 Windows 的 tasklist 输出为 GBK，用 text=True 会触发
    UnicodeDecodeError 使 out=None，进而崩溃。改用 bytes 模式直接查找
    ASCII 的 PID 数字，彻底绕开编码问题。此函数绝不能抛异常——它在
    pystray 菜单文本回调里被调用，一旦抛异常会导致整个右键菜单无法构建。
    """
    if not os.path.isfile(pidfile):
        return False
    try:
        with open(pidfile, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except Exception:
        return False
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                capture_output=True,   # bytes 模式，不解码
            ).stdout
            return str(pid).encode("ascii") in out
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _read_pid(pidfile):
    """读取 PID 文件中的进程号；兼容纯 PID 与 JSON（含创建时间）两种格式。"""
    try:
        with open(pidfile, encoding="utf-8") as f:
            raw = f.read().strip()
        if raw.startswith("{"):
            d = json.loads(raw)
            pid = int(d.get("pid", 0))
        else:
            pid = int(raw)
        return pid if pid > 0 else None
    except Exception:
        return None


def _read_pid_meta(pidfile):
    """读取 PID 文件中的 {pid, ct} 元数据。ct 为进程创建时间，用于防 PID 复用。"""
    try:
        with open(pidfile, encoding="utf-8") as f:
            raw = f.read().strip()
        if raw.startswith("{"):
            d = json.loads(raw)
            pid = int(d.get("pid", 0))
            ct = d.get("ct")
            return pid, (float(ct) if ct is not None else None)
        return int(raw), None
    except Exception:
        return None, None


def _write_pid(pidfile, pid, *, ct=None):
    """原子写入 PID 文件（JSON 格式，含进程创建时间）。

    记录创建时间 ct 后，即便 PID 数字被系统复用，也能通过对比 ct 精确识别
    "此 PID 已不是当初启动的进程"，避免误判为存活或误杀无关进程。
    """
    try:
        if psutil is not None and ct is None:
            try:
                ct = psutil.Process(pid).create_time()
            except Exception:
                ct = None
        tmp = f"{pidfile}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pid": int(pid), "ct": ct}, f)
        os.replace(tmp, pidfile)
    except Exception as e:
        log.warning("写入 PID 文件失败: %s", e)


def _proc_cmdline(pid):
    """读取指定 PID 的命令行；必须校验身份而非仅看 PID 数字。

    用 psutil 进程内直读（微秒级、无子进程），彻底替代旧的 PowerShell CIM
    方案——后者在系统繁忙/并发时会超时返回空，导致把活着的进程误判为陈旧
    PID，进而留下孤儿进程、端口占用、控制台连不上。psutil 不可用时才降级。
    """
    if not pid:
        return ""
    if psutil is not None:
        try:
            return " ".join(psutil.Process(pid).cmdline())
        except Exception:
            return ""
    if os.name != "nt":
        return ""
    try:
        ps = ("$p = Get-CimInstance Win32_Process -Filter \"ProcessId=%d\"; "
              "if ($p) { $p.CommandLine }" % pid)
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=4,
        ).stdout
        return out.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _proc_ctime(pid):
    """读取进程创建时间（Unix 时间戳）；失败返回 None。"""
    if psutil is None or not pid:
        return None
    try:
        return psutil.Process(pid).create_time()
    except Exception:
        return None


def _pid_alive_as(pidfile, module_token):
    """PID 存活、命令行含 module_token、且创建时间匹配（防 PID 复用误判）。

    返回 True 需同时满足：
      1. PID 文件记录有效；
      2. 进程当前确实存在；
      3. 命令行包含预期模块名；
      4. 若 PID 文件记录了 ct，则当前进程 ct 与记录一致（误差 < 2s）。
    这样既杜绝"PID 复用导致的误判"，也避免了 PowerShell 超时造成的
    "活着却判成陈旧"的问题。
    """
    pid, ct = _read_pid_meta(pidfile)
    if not pid:
        return False
    if psutil is not None and not psutil.pid_exists(pid):
        return False
    cmd = _proc_cmdline(pid)
    if not cmd or module_token not in cmd:
        return False
    if ct is not None:
        now_ct = _proc_ctime(pid)
        # 进程已退出又被复用：ct 会明显不同；无法读取 ct 时保守放行（cmd 已匹配）
        if now_ct is not None and abs(now_ct - ct) > 2.0:
            return False
    return True


def _safe_text(kind):
    """菜单文本回调：任何异常都降级为静态文本，保证菜单一定能构建。"""
    try:
        if kind == "engine":
            return "引擎：" + ("运行中" if _engine_alive() else "已停止")
        return "悬浮窗：" + ("运行中" if _pid_alive_as(OVERLAY_PID_FILE, "sublingo.overlay") else "未启动")
    except Exception:
        return {"engine": "引擎状态", "overlay": "悬浮窗状态"}[kind]


def _write_cmd(cmd):
    """原子写入控制命令，避免与悬浮窗读取端产生竞态/半写/覆盖。

    返回本次命令的 ts 作为回执标识；悬浮窗执行后会把该 ts 写入 SIG_FILE，
    调用方据此确认命令已被真正消费，而非"写了命令就当成功"。
    """
    ts = time.time()
    try:
        os.makedirs(C.DATA_DIR, exist_ok=True)
        tmp = f"{CMD_FILE}.{os.getpid()}.tmp"
        payload = json.dumps({"cmd": cmd, "ts": ts}, ensure_ascii=False)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, CMD_FILE)
        log.info("写入悬浮窗命令: %s", cmd)
    except Exception as e:
        log.warning("写入悬浮窗命令失败: %s", e)
    return ts


def _read_sig():
    try:
        with open(SIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _wait_sig(after_ts, timeout=2.0):
    """等待悬浮窗回执：SIG_FILE 中 cmd_ts >= after_ts。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        sig = _read_sig()
        try:
            if float(sig.get("cmd_ts", 0)) >= after_ts - 1e-6 and sig.get("cmd"):
                return True
        except Exception:
            pass
        time.sleep(0.08)
    return False


def _wait_overlay_process(pid, timeout=8.0):
    """等待新拉起的悬浮窗进程通过其命令行校验（真正启动）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _proc_cmdline(pid).find("sublingo.overlay") >= 0:
            return True
        time.sleep(0.12)
    return False


def _latest_engine_log():
    try:
        files = glob.glob(os.path.join(C.LOG_DIR, "sublingo_*.log"))
        return max(files, key=os.path.getmtime) if files else None
    except Exception:
        return None


def _log_tail(max_lines=5, max_bytes=8192):
    """读取最新引擎日志尾部，用于启动失败时的可操作反馈。"""
    path = _latest_engine_log()
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", errors="replace")
        lines = [ln.strip() for ln in data.splitlines() if ln.strip()]
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def _spawn(module, pidfile):
    """以无控制台方式启动子模块进程，记录 PID 并返回 Popen 对象。"""
    _kill(pidfile, expected=module)
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    p = subprocess.Popen([PYW, "-m", module], cwd=PROJECT, **kw)
    _write_pid(pidfile, p.pid)
    log.info("已启动子进程 %s（PID=%s，解释器=%s）", module, p.pid, PYW)
    return p


def _kill(pidfile, expected=None):
    """结束 PID 文件中的进程（区分 PID 复用与自身进程，避免孤儿/误杀）。

    expected 非空时：
      - 进程身份+创建时间都匹配 → 确认是自身进程，结束之；
      - PID 已被复用给无关进程（创建时间不符）→ 只清理陈旧文件，绝不误杀；
      - 进程命令行含模块名但创建时间元数据缺失（兼容旧纯 PID 文件）→ 视作
        自身进程结束之，避免留下占用端口的孤儿进程。
    旧实现仅凭命令行查询失败就判"陈旧、只清理不结束"，在 PowerShell 超时
    时会留下仍占用 8761 的孤儿引擎，导致新引擎退出码 5、控制台连不上。
    """
    if not os.path.isfile(pidfile):
        return
    pid, ct = _read_pid_meta(pidfile)
    if not pid:
        try:
            os.remove(pidfile)
        except Exception:
            pass
        return

    if expected:
        cmd = _proc_cmdline(pid)
        now_ct = _proc_ctime(pid)
        # 进程已不存在：仅清理陈旧文件
        if psutil is not None and not psutil.pid_exists(pid):
            log.info("PID=%s 已不存在，仅清理陈旧 PID 文件", pid)
            try:
                os.remove(pidfile)
            except Exception:
                pass
            return
        identity_ok = bool(cmd) and expected in cmd
        ct_match = (ct is not None and now_ct is not None and abs(now_ct - ct) <= 2.0)
        # 命令行是身份的核心证据；创建时间只用于排除 PID 复用，不能单独证明身份。
        #   a) 命令行含模块名，且创建时间匹配或元数据缺失 → 确认自身进程；
        #   b) 命令行暂不可读，但创建时间与 PID 文件记录严格一致 → PID 文件由
        #      本程序写入，ct 即当初启动进程的创建时间，判定为自身进程；
        #   c) 命令行可读且明确不含模块名 → 身份不符，绝不结束该进程。
        self_owned = (
            (identity_ok and (ct is None or now_ct is None or ct_match))
            or (not cmd and ct_match)
        )
        if not self_owned:
            log.info("PID=%s 不是 %s（身份/创建时间不符或 PID 复用），仅清理陈旧 PID 文件",
                     pid, expected)
            try:
                os.remove(pidfile)
            except Exception:
                pass
            return

    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.kill(pid, 15)
        log.info("已结束进程 PID=%s（%s）", pid, os.path.basename(pidfile))
    except Exception:
        pass
    try:
        os.remove(pidfile)
    except Exception:
        pass


class TrayApp:
    def __init__(self, open_console_on_start=False):
        self._open_console_on_start = open_console_on_start
        self._quitting = threading.Event()
        self._start_thread = None
        self.icon = pystray.Icon(
            A.APP_ID,
            _icon(),
            A.APP_TITLE,
            menu=pystray.Menu(
                pystray.MenuItem(lambda _i: _safe_text("engine"),
                                 lambda _i, _x: None, enabled=False),
                pystray.MenuItem(lambda _i: _safe_text("overlay"),
                                 lambda _i, _x: None, enabled=False),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("启动引擎", self.start_engine),
                pystray.MenuItem("重启引擎", self.restart_engine),
                pystray.MenuItem("停止引擎", self.stop_engine),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("显示悬浮窗", self.show_overlay),
                pystray.MenuItem("隐藏悬浮窗", self.hide_overlay),
                pystray.MenuItem("恢复悬浮窗（重置透明度）", self.restore_overlay),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("切换鼠标穿透", lambda _i, _x: _write_cmd("toggle_passthrough")),
                pystray.MenuItem("清屏", lambda _i, _x: _write_cmd("clear")),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("打开控制台", self.open_console, default=True),
                pystray.MenuItem("打开日志目录", self.open_logs),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出全部", self.quit_all),
            ),
        )

    # ---- 通用反馈 ----
    def _notify(self, msg):
        log.info("通知: %s", msg)
        try:
            self.icon.notify(msg, A.APP_NAME)
        except Exception as e:
            log.debug("系统通知失败（忽略）: %s", e)

    def _notify_fail(self, title, text):
        """失败反馈：日志 + 通知 + 原生错误对话框（含最新日志尾部）。"""
        log.error("%s: %s", title, text)
        if self._quitting.is_set():
            return
        short = text.splitlines()[0]
        self._notify(f"{title}：{short}")
        detail = f"{text}\n\n日志目录：{C.LOG_DIR}"
        tail = _log_tail()
        if tail:
            detail += f"\n\n最近日志：\n{tail}"
        threading.Thread(
            target=show_message,
            args=(detail, f"{A.APP_NAME} - {title}"),
            kwargs={"error": True},
            daemon=True,
        ).start()

    def _wait_engine(self, proc=None, timeout=START_TIMEOUT_S):
        """等待引擎就绪：返回 (是否就绪, 失败原因)。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._quitting.is_set():
                return False, "已取消"
            if _engine_alive():
                return True, ""
            if proc is not None and proc.poll() is not None:
                return False, f"引擎进程提前退出（退出码 {proc.returncode}）"
            time.sleep(POLL_INTERVAL_S)
        return False, f"等待 {int(timeout)} 秒后引擎仍未就绪"

    # ---- 引擎 ----
    def start_engine(self, icon=None, item=None):
        def _do():
            if _engine_alive():
                self._notify("引擎已在运行")
                return
            # 服务已在运行但引擎被停止：复用现有服务，避免端口冲突
            if _server_up():
                _api_post("/api/start")
                ok, reason = self._wait_engine(timeout=15)
                if ok:
                    self._notify("引擎已启动")
                elif not self._quitting.is_set():
                    self._notify_fail("引擎启动失败", f"已请求现有服务启动引擎，但{reason}")
                return
            try:
                proc = _spawn("sublingo", ENGINE_PID_FILE)
            except Exception as e:
                log.exception("拉起引擎进程失败")
                self._notify_fail("引擎启动失败", f"无法启动引擎进程：{e}")
                return
            ok, reason = self._wait_engine(proc)
            if self._quitting.is_set():
                return
            if ok:
                self._notify("引擎已启动")
            else:
                self._notify_fail("引擎启动失败", f"{reason}。请确认运行环境与音频设备正常。")

        self._start_thread = threading.Thread(target=_do, name="sublingo-start-engine", daemon=True)
        self._start_thread.start()

    def restart_engine(self, icon=None, item=None):
        def _do():
            _api_post("/api/stop")
            _kill(ENGINE_PID_FILE, expected="sublingo")
            time.sleep(0.5)
            try:
                proc = _spawn("sublingo", ENGINE_PID_FILE)
            except Exception as e:
                log.exception("重启引擎失败")
                self._notify_fail("引擎重启失败", f"无法启动引擎进程：{e}")
                return
            ok, reason = self._wait_engine(proc)
            if self._quitting.is_set():
                return
            if ok:
                self._notify("引擎已重启")
            else:
                self._notify_fail("引擎重启失败", f"{reason}。")

        threading.Thread(target=_do, name="sublingo-restart-engine", daemon=True).start()

    def stop_engine(self, icon=None, item=None, *, notify=True):
        _api_post("/api/stop", timeout=1.5)
        _kill(ENGINE_PID_FILE, expected="sublingo")
        if notify:
            self._notify("引擎已停止")

    # ---- 悬浮窗 ----
    def show_overlay(self, icon=None, item=None, *, notify=True):
        """显示悬浮窗：强校验 + 命令回执，杜绝"点了没反应"。

        旧实现仅凭 PID 数字判定进程存活，PID 被复用后只写恢复命令、不拉起
        进程；且写命令后从不确认是否被消费。新流程：
          1. 命令行校验进程身份 → 2. 发恢复命令 → 3. 等回执
          4. 无回执则强制重启进程 → 5. 校验新进程命令行真正启动。
        """
        def _do():
            if _pid_alive_as(OVERLAY_PID_FILE, "sublingo.overlay"):
                # 进程确实在：可能被设为 0% 透明或主循环卡住，请求恢复并等回执
                ts = _write_cmd("restore_visible")
                if _wait_sig(ts, timeout=2.0):
                    log.info("悬浮窗响应恢复命令，已显示")
                    if notify:
                        self._notify("悬浮窗已显示")
                    return
                log.warning("悬浮窗对恢复命令无回执，判定为卡死，强制重启")
                _kill(OVERLAY_PID_FILE, expected="sublingo.overlay")

            try:
                proc = _spawn("sublingo.overlay", OVERLAY_PID_FILE)
            except Exception as e:
                log.exception("启动悬浮窗失败")
                self._notify_fail("悬浮窗启动失败", f"无法启动悬浮字幕窗：{e}")
                return
            if _wait_overlay_process(proc.pid):
                log.info("悬浮窗进程已就绪（PID=%s）", proc.pid)
                if notify:
                    self._notify("悬浮窗已显示")
            else:
                self._notify_fail(
                    "悬浮窗启动失败",
                    f"进程已拉起但未能就绪（PID={proc.pid}）。请查看 overlay.log。",
                )

        threading.Thread(target=_do, name="sublingo-show-overlay", daemon=True).start()

    def restore_overlay(self, icon=None, item=None):
        """恢复悬浮窗可见性：0% 透明度或已隐藏均恢复为可见状态。"""
        if _pid_alive_as(OVERLAY_PID_FILE, "sublingo.overlay"):
            ts = _write_cmd("restore_visible")
            if _wait_sig(ts, timeout=2.0):
                self._notify("悬浮窗已恢复显示")
            else:
                self.show_overlay(notify=False)
                self._notify("悬浮窗已恢复显示")
        else:
            self.show_overlay(notify=False)
            self._notify("悬浮窗已恢复显示")

    def hide_overlay(self, icon=None, item=None, *, notify=True):
        _kill(OVERLAY_PID_FILE, expected="sublingo.overlay")
        if notify:
            self._notify("悬浮窗已隐藏")

    # ---- 其它菜单动作 ----
    def open_console(self, icon=None, item=None):
        url = f"http://{C.WS_HOST}:{C.WS_PORT}/"
        try:
            webbrowser.open(url)
            log.info("打开控制台: %s", url)
        except Exception as e:
            log.exception("打开控制台失败")
            self._notify_fail("无法打开控制台", f"打开 {url} 失败：{e}")

    def open_logs(self, icon=None, item=None):
        try:
            if os.name == "nt":
                os.startfile(C.LOG_DIR)  # noqa: S606 - 打开本地日志目录
            else:
                subprocess.Popen(["xdg-open", C.LOG_DIR])
        except Exception as e:
            log.exception("打开日志目录失败")
            self._notify_fail("无法打开日志目录", f"目录：{C.LOG_DIR}\n错误：{e}")

    # 退出看门狗超时（秒）：icon.stop() 后主循环若仍未退出，强制结束进程。
    QUIT_WATCHDOG_S = 3.0

    def quit_all(self, icon=None, item=None):
        log.info("退出全部：停止引擎与悬浮窗")
        if self._quitting.is_set():
            # 重复点击：退出流程已在进行，不再重复停子进程，避免竞态
            log.info("退出流程已在进行中，忽略重复点击")
            return
        self._quitting.set()
        try:
            self.stop_engine(notify=False)
        except Exception:
            log.exception("停止引擎时出错")
        try:
            self.hide_overlay(notify=False)
        except Exception:
            log.exception("隐藏悬浮窗时出错")
        # pystray 在 Windows 上从菜单回调线程同步调用 icon.stop() 时，
        # 停止信号可能被仍在执行的菜单消息循环吞掉，导致 icon.run() 不返回、
        # 托盘图标残留为无法退出的孤儿进程。
        # 对策：异步发送停止信号 + 看门狗超时强退兜底。
        threading.Thread(
            target=self._stop_icon_and_watchdog,
            name="sublingo-quit-watchdog", daemon=True,
        ).start()

    def _stop_icon_and_watchdog(self):
        """异步停止托盘图标；若主循环超时未退出，强制结束进程兜底。"""
        try:
            self.icon.stop()
            log.info("已向托盘图标发送停止信号")
        except Exception:
            log.exception("停止托盘图标失败")
        # 主循环正常退出时进程随之结束、daemon 线程被终止，不会执行到 os._exit。
        # 仅当 icon.run() 卡住才走到这里：此时子进程已结束、PID 文件已清理，
        # 单实例互斥量由 OS 在进程终止时自动释放，故强制退出是安全的。
        time.sleep(self.QUIT_WATCHDOG_S)
        log.warning("托盘主循环未在 %.1fs 内退出，执行强制退出兜底",
                    self.QUIT_WATCHDOG_S)
        os._exit(0)

    # ---- 启动流程 ----
    def _open_console_when_ready(self):
        deadline = time.time() + START_TIMEOUT_S + 5
        while time.time() < deadline and not self._quitting.is_set():
            if _api("/api/status", timeout=1.0) is not None:
                self.open_console()
                return
            time.sleep(POLL_INTERVAL_S)
        log.warning("等待本地服务就绪超时，未自动打开控制台")

    def _bootstrap(self):
        """托盘图标可见后执行：拉起引擎，待其就绪后显示悬浮字幕窗。"""
        try:
            if self._quitting.is_set():
                return
            if not _engine_alive():
                self.start_engine()
                deadline = time.time() + START_TIMEOUT_S
                while time.time() < deadline and not self._quitting.is_set():
                    if _engine_alive():
                        break
                    # 启动线程已退出且仍不健康：说明已失败并已反馈，无需继续干等
                    t = self._start_thread
                    if t is None or (not t.is_alive() and not _engine_alive()):
                        break
                    time.sleep(POLL_INTERVAL_S)
            if self._quitting.is_set():
                return
            self.show_overlay()
            if self._open_console_on_start:
                threading.Thread(target=self._open_console_when_ready,
                                 name="sublingo-open-console", daemon=True).start()
        except Exception as e:
            log.exception("启动流程异常")
            self._notify_fail("启动异常", f"启动过程中出现异常：{e}")

    def run(self):
        def _setup(icon):
            icon.visible = True
            log.info("托盘图标已显示")
            self._bootstrap()

        self.icon.run(setup=_setup)


def run_tray(open_console_on_start=False):
    """获取单实例锁并运行托盘主循环；已有实例时抛出 AlreadyRunning。"""
    instance = SingleInstance(A.SINGLETON_NAME)
    if not instance.acquire():
        raise AlreadyRunning("SubLingo 已在运行")
    try:
        log.info("单实例锁已获取，进入托盘主循环")
        TrayApp(open_console_on_start=open_console_on_start).run()
    finally:
        # 兜底清理：正常情况下 quit_all 已清理；此处防止异常退出留下孤儿进程/PID 文件
        try:
            _api_post("/api/stop", timeout=1.0)
        except Exception:
            pass
        _kill(ENGINE_PID_FILE, expected="sublingo")
        _kill(OVERLAY_PID_FILE, expected="sublingo.overlay")
        instance.release()
        log.info("托盘主循环已结束，单实例锁已释放")


def main():
    """直接运行 python -m sublingo.tray 时的入口。"""
    from .desktop_support import setup_app_logging
    setup_app_logging("tray")
    try:
        run_tray()
    except AlreadyRunning:
        show_message(
            "SubLingo 已在运行，请使用系统托盘中的 SubLingo 图标进行操作。",
            A.APP_NAME, info=True,
        )
        return 0
    except Exception as e:
        log.exception("SubLingo 托盘启动失败")
        show_message(f"SubLingo 启动失败：{e}\n\n日志目录：{C.LOG_DIR}", A.APP_NAME, error=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
