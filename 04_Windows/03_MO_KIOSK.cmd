@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONPATH="
set "PYTHONHOME="
set "WEB_TRACKING_DATA="
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" goto missing
if not exist "runtime\attendance.sqlite3" goto missing
title PBL6 - Mo kiosk tren may nay
"%PY%" -B -m attendance_app.cli open-kiosk --data-dir "%CD%\runtime"
if errorlevel 1 (
    echo Kiem tra 02_CHAY_WEB.cmd da chay va trinh duyet mac dinh da san sang.
    pause
    exit /b 1
)
exit /b 0
:missing
echo Hay chay 01_CAI_DAT.cmd truoc.
pause
exit /b 1
