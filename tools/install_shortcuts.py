"""安装 / 卸载 SubLingo 的桌面快捷方式与开始菜单项（仅当前用户，无需管理员权限）。

用法（在已安装依赖的 Python 环境中运行）：
    python tools/install_shortcuts.py              # 创建桌面 + 开始菜单快捷方式
    python tools/install_shortcuts.py --remove     # 删除本脚本创建的快捷方式
    python tools/install_shortcuts.py --python "<pythonw.exe 路径>"   # 指定解释器

创建位置：
    桌面:      <Desktop>/SubLingo.lnk
    开始菜单:  %APPDATA%/Microsoft/Windows/Start Menu/Programs/SubLingo/SubLingo.lnk

快捷方式指向：pythonw.exe -m sublingo.desktop
工作目录：项目根目录；图标：sublingo/assets/sublingo.ico
"""
import argparse
import base64
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sublingo import appinfo as A  # noqa: E402

PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ws = New-Object -ComObject WScript.Shell
$desktopLnk = Join-Path ([Environment]::GetFolderPath('Desktop')) ($env:SL_NAME + '.lnk')
$startDir = Join-Path $env:APPDATA ('Microsoft\Windows\Start Menu\Programs\' + $env:SL_NAME)
$startLnk = Join-Path $startDir ($env:SL_NAME + '.lnk')

function New-SubLingoShortcut([string]$path) {
    $dir = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $sc = $ws.CreateShortcut($path)
    $sc.TargetPath = $env:SL_TARGET
    $sc.Arguments = $env:SL_ARGS
    $sc.WorkingDirectory = $env:SL_CWD
    $sc.IconLocation = $env:SL_ICON
    $sc.Description = $env:SL_DESC
    $sc.WindowStyle = 1
    $sc.Save()
}

function Write-B64([string]$tag, [string]$value) {
    $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($value))
    Write-Output ($tag + '_B64=' + $b64)
}

if ($env:SL_MODE -eq 'remove') {
    foreach ($p in @($desktopLnk, $startLnk)) {
        if (Test-Path -LiteralPath $p) {
            Remove-Item -LiteralPath $p -Force
            Write-B64 'REMOVED' $p
        }
    }
    if ((Test-Path -LiteralPath $startDir) -and -not (Get-ChildItem -LiteralPath $startDir -Force)) {
        Remove-Item -LiteralPath $startDir -Force
    }
} else {
    if ($env:SL_DESKTOP -eq '1') {
        New-SubLingoShortcut $desktopLnk
        Write-B64 'DESKTOP' $desktopLnk
    }
    if ($env:SL_START -eq '1') {
        New-SubLingoShortcut $startLnk
        Write-B64 'START' $startLnk
    }
}
"""


def _resolve_pythonw(explicit=None):
    candidates = []
    if explicit:
        candidates.append(explicit)
    env_py = os.environ.get("SUBLINGO_PYTHONW")
    if env_py:
        candidates.append(env_py)
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        candidates.append(str(exe))
    candidates.append(str(exe.with_name("pythonw.exe")))
    which = shutil.which("pythonw")
    if which:
        candidates.append(which)
    seen = set()
    for c in candidates:
        if not c:
            continue
        p = os.path.normpath(os.path.expanduser(c))
        if p in seen:
            continue
        seen.add(p)
        if os.path.isfile(p):
            return p
    return None


def _probe_environment(pythonw_path):
    """用同目录 python.exe 做一次环境自检，确保快捷方式指向的解释器能正常运行。"""
    python_exe = os.path.join(os.path.dirname(pythonw_path), "python.exe")
    if not os.path.isfile(python_exe):
        python_exe = shutil.which("python") or python_exe
    if not os.path.isfile(python_exe):
        return True, "未找到 python.exe，跳过环境自检"
    try:
        probe_env = os.environ.copy()
        probe_env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [python_exe, "-m", "sublingo.desktop", "--check"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=probe_env, timeout=60,
        )
    except Exception as e:
        return False, f"环境自检执行失败: {e}"
    if proc.returncode != 0:
        return False, (proc.stdout or "") + (proc.stderr or "")
    return True, proc.stdout or ""


def _run_powershell(mode, pythonw_path, desktop=True, start_menu=True):
    env = os.environ.copy()
    env.update({
        "SL_MODE": mode,
        "SL_NAME": A.SHORTCUT_NAME,
        "SL_TARGET": pythonw_path,
        "SL_ARGS": "-m sublingo.desktop",
        "SL_CWD": str(ROOT),
        "SL_ICON": A.ICON_PATH + ",0",
        "SL_DESC": A.SHORTCUT_DESCRIPTION,
        "SL_DESKTOP": "1" if desktop else "0",
        "SL_START": "1" if start_menu else "0",
    })
    encoded = base64.b64encode(PS_SCRIPT.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-EncodedCommand", encoded],
        capture_output=True, env=env, timeout=60,
    )
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"PowerShell 执行失败（退出码 {proc.returncode}）: {err or out}")
    return out


def _decode_results(out):
    """解析 PowerShell 返回的 `TAG_B64=<base64 utf-8>` 行，避免控制台代码页导致路径乱码。"""
    results = []
    for ln in out.splitlines():
        ln = ln.strip()
        if ln.endswith("_B64") or "_B64=" not in ln:
            continue
        tag, b64 = ln.split("_B64=", 1)
        try:
            results.append((tag, base64.b64decode(b64).decode("utf-8")))
        except Exception:
            continue
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="安装/卸载 SubLingo 桌面与开始菜单快捷方式")
    parser.add_argument("--remove", action="store_true", help="删除已创建的快捷方式")
    parser.add_argument("--python", metavar="PYTHONW", help="指定 pythonw.exe 路径")
    parser.add_argument("--no-desktop", action="store_true", help="不创建桌面快捷方式")
    parser.add_argument("--no-start-menu", action="store_true", help="不创建开始菜单项")
    args = parser.parse_args(argv)

    if os.name != "nt":
        print("该脚本仅支持 Windows。")
        return 1

    desktop = not args.no_desktop
    start_menu = not args.no_start_menu

    if args.remove:
        try:
            out = _run_powershell("remove", "", desktop, start_menu)
        except Exception as e:
            print("卸载失败:", e)
            return 1
        removed = _decode_results(out)
        if removed:
            for tag, path in removed:
                print(f"已删除{'桌面快捷方式' if tag == 'REMOVED' else '快捷方式'}: {path}")
        else:
            print("没有找到需要删除的快捷方式。")
        return 0

    pythonw = _resolve_pythonw(args.python)
    if not pythonw:
        print("未找到 pythonw.exe。请先激活安装依赖的 Python 环境，或用 --python 指定 pythonw.exe 路径。")
        return 1
    if not os.path.isfile(A.ICON_PATH):
        print(f"缺少应用图标: {A.ICON_PATH}\n请先运行: python tools/make_icon.py")
        return 1

    print(f"解释器: {pythonw}")
    ok, detail = _probe_environment(pythonw)
    if not ok:
        print("环境自检未通过，未创建快捷方式。详情：")
        print(detail)
        print("可先运行 `python -m sublingo.desktop --check` 排查，或通过 --python 指定正确解释器。")
        return 1
    print("环境自检: 通过")

    try:
        out = _run_powershell("install", pythonw, desktop, start_menu)
    except Exception as e:
        print("创建快捷方式失败:", e)
        return 1
    results = _decode_results(out)
    created = []
    for tag, path in results:
        if tag in ("DESKTOP", "START"):
            created.append(path)
            print(("已创建桌面快捷方式: " if tag == "DESKTOP" else "已创建开始菜单项: ") + path)
    missing = [p for p in created if not os.path.isfile(p)]
    if not created or missing:
        print("快捷方式创建结果异常，缺失:", missing or "（未返回路径）")
        if not results:
            print("PowerShell 输出:", out)
        return 1
    print("完成。现在可以从桌面或开始菜单启动 SubLingo。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
