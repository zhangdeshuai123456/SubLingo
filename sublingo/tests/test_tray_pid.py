"""进程身份校验回归测试。

覆盖此前"PowerShell 超时误判活进程为陈旧 PID / PID 复用误判"的修复：
  - psutil 直读命令行，不依赖 PowerShell 子进程；
  - JSON PID 文件记录创建时间，PID 复用后能被识别；
  - 旧纯数字 PID 文件仍兼容。
"""
import json
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sublingo import tray  # noqa: E402


def _spawn_sleeper(token):
    pyw = tray.PYW
    extra = f" # {token}"
    p = subprocess.Popen(
        [pyw, "-c", f"import time; time.sleep(20){extra}"],
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    time.sleep(0.6)
    return p


def test_psutil_available():
    assert tray.psutil is not None, "当前环境应具备 psutil（身份校验依赖它）"
    print("  [ok] psutil 可用")


def test_write_read_json_pid():
    d = tempfile.mkdtemp()
    pf = os.path.join(d, "test.pid")
    tray._write_pid(pf, 424242, ct=12345.678)
    pid, ct = tray._read_pid_meta(pf)
    assert pid == 424242 and abs(ct - 12345.678) < 1e-3
    assert tray._read_pid(pf) == 424242
    print("  [ok] JSON PID 写入/读取")


def test_legacy_pid_compat():
    d = tempfile.mkdtemp()
    pf = os.path.join(d, "legacy.pid")
    with open(pf, "w", encoding="utf-8") as f:
        f.write("12345")
    pid, ct = tray._read_pid_meta(pf)
    assert pid == 12345 and ct is None
    print("  [ok] 旧纯数字 PID 兼容")


def test_real_process_identified():
    p = _spawn_sleeper("sublingo.overlay")
    try:
        d = tempfile.mkdtemp()
        pf = os.path.join(d, "overlay.pid")
        tray._write_pid(pf, p.pid)  # ct 自动记录真实创建时间
        assert tray._pid_alive_as(pf, "sublingo.overlay") is True, "真实进程应被识别"
        print("  [ok] 真实进程身份识别（含创建时间匹配）")
    finally:
        p.kill()


def test_pid_reuse_rejected():
    """PID 文件里的创建时间是过去的值 → 即使 PID 仍在也被判为复用。"""
    p = _spawn_sleeper("sublingo.overlay")
    try:
        d = tempfile.mkdtemp()
        pf = os.path.join(d, "reuse.pid")
        tray._write_pid(pf, p.pid, ct=1000.0)  # 伪造一个远早于真实进程的创建时间
        assert tray._pid_alive_as(pf, "sublingo.overlay") is False, "PID 复用应被拒绝"
        print("  [ok] PID 复用被创建时间校验拒绝")
    finally:
        p.kill()


def test_wrong_module_rejected():
    p = _spawn_sleeper("some.other.module")
    try:
        d = tempfile.mkdtemp()
        pf = os.path.join(d, "wrong.pid")
        tray._write_pid(pf, p.pid)
        assert tray._pid_alive_as(pf, "sublingo.overlay") is False, "模块名不符应拒绝"
        print("  [ok] 模块名不符被拒绝")
    finally:
        p.kill()


def test_dead_pid_rejected():
    d = tempfile.mkdtemp()
    pf = os.path.join(d, "dead.pid")
    tray._write_pid(pf, 99999999, ct=1000.0)
    assert tray._pid_alive_as(pf, "sublingo") is False, "不存在的 PID 应拒绝"
    print("  [ok] 不存在 PID 被拒绝")


def test_kill_reuses_no_innocent():
    """身份不符的进程：_kill 只清理 PID 文件，不结束无辜进程。"""
    p = _spawn_sleeper("some.other.module")
    try:
        d = tempfile.mkdtemp()
        pf = os.path.join(d, "innocent.pid")
        tray._write_pid(pf, p.pid)
        tray._kill(pf, expected="sublingo")
        alive = tray.psutil.pid_exists(p.pid)
        assert alive is True, "不应误杀身份不符的进程"
        assert not os.path.exists(pf), "陈旧 PID 文件应被清理"
        print("  [ok] 身份不符进程未被误杀")
    finally:
        p.kill()


if __name__ == "__main__":
    tests = [
        test_psutil_available,
        test_write_read_json_pid,
        test_legacy_pid_compat,
        test_real_process_identified,
        test_pid_reuse_rejected,
        test_wrong_module_rejected,
        test_dead_pid_rejected,
        test_kill_reuses_no_innocent,
    ]
    for t in tests:
        print(f"RUN {t.__name__}")
        t()
    print(f"ALL_PASS ({len(tests)} tests)")
