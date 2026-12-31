@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not "%SUBLINGO_ALLOW_DOWNLOAD%"=="1" (
  set HF_HUB_OFFLINE=1
  set HF_HUB_DISABLE_TELEMETRY=1
  set DO_NOT_TRACK=1
)
set "PYW=%SUBLINGO_PYTHONW%"
if not defined PYW (
  for /f "delims=" %%i in ('where pythonw.exe 2^>nul') do if not defined PYW set "PYW=%%i"
)
if not defined PYW (
  echo [ERROR] pythonw.exe not found. Activate the Python environment where SubLingo is installed,
  echo         or set SUBLINGO_PYTHONW to the full path of pythonw.exe.
  pause
  exit /b 1
)

title SubLingo - Realtime Subtitle
echo ============================================
echo  SubLingo - Realtime Subtitle (Offline)
echo ============================================
echo  Launching desktop app (tray + engine + caption overlay)...
echo  Tray icon appears immediately; console opens when engine is ready.
echo  You can also start SubLingo from the Desktop / Start Menu shortcut.
echo ============================================
echo.

start "" "%PYW%" -m sublingo.desktop --open-console
timeout /t 3 /nobreak >nul

echo SubLingo launch request sent.
echo  - Look for the "SL" icon in system tray (bottom-right).
echo  - Play any video/audio with sound, captions appear at bottom center.
echo  - Tray menu: start/stop engine, show/hide overlay, passthrough, console, logs, exit.
echo  - Errors are shown in a dialog and written to the log directory.
echo.
pause
