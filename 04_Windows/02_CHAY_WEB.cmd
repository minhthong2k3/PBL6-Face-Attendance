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
title PBL6 - Web 127.0.0.1:8010
set "PBL6_EARLY_TRACKS=1"
set "PBL6_SMOOTH_PREVIEW=0"
echo Giu cua so nay mo. Cho den khi xuat hien dong Uvicorn running.
echo Admin va nhan vien: http://127.0.0.1:8010/
echo De mo kiosk, chay 03_MO_KIOSK.cmd tren may nay.
echo Dung may chu: Ctrl+C.
"%PY%" -B -m attendance_app.cli serve --data-dir "%CD%\runtime"
if errorlevel 1 (
    echo Chua chay duoc may chu. Kiem tra cong 8010.
    pause
    exit /b 1
)
exit /b 0
:missing
echo Hay chay 01_CAI_DAT.cmd truoc.
pause
exit /b 1
