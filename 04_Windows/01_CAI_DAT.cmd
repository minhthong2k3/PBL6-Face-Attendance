@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONPATH="
set "PYTHONHOME="
set "WEB_TRACKING_DATA="
set "PY=.venv\Scripts\python.exe"
title PBL6 - Cai dat
echo [1/4] Kiem tra Python Windows x64
if exist "%PY%" goto install
for %%V in (3.14 3.13 3.12) do (
    py -%%V -c "import sys,sysconfig;assert sysconfig.get_platform()=='win-amd64' and not sysconfig.get_config_var('Py_GIL_DISABLED')" >nul 2>nul
    if not errorlevel 1 (
        py -%%V -m venv .venv || goto fail
        goto install
    )
)
python -c "import sys,sysconfig;assert (3,12) <= sys.version_info[:2] <= (3,14) and sysconfig.get_platform()=='win-amd64' and not sysconfig.get_config_var('Py_GIL_DISABLED')" >nul 2>nul
if errorlevel 1 (
    echo Hay cai Python 3.14 Windows x64 kem pip va py launcher.
    goto fail
)
python -m venv .venv || goto fail
:install
"%PY%" -c "import sys,sysconfig;print(sys.version);assert (3,12) <= sys.version_info[:2] <= (3,14) and sysconfig.get_platform()=='win-amd64' and not sysconfig.get_config_var('Py_GIL_DISABLED')" || goto fail
echo [2/4] Cai thu vien vao .venv
"%PY%" -m pip install --disable-pip-version-check --only-binary=:all: -r requirements-windows.txt || goto fail
"%PY%" -m pip check || goto fail
echo [3/4] Khoi tao SQLite va tai khoan admin
"%PY%" -B -m attendance_app.cli bootstrap --data-dir "%CD%\runtime" || goto fail
echo [4/4] Kiem tra 3 mo hinh AI
"%PY%" -B -m attendance_app.cli prepare-models --data-dir "%CD%\runtime" || goto fail
echo.
echo CAI DAT THANH CONG. Mo 02_CHAY_WEB.cmd.
echo Tai khoan quan tri nam trong runtime\TAI_KHOAN_KHOI_TAO.txt
pause
exit /b 0
:fail
echo CAI DAT CHUA XONG. Doc loi ben tren.
pause
exit /b 1
