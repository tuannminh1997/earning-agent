@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY_EXE=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY_EXE=%~dp0.venv\Scripts\python.exe"

"%PY_EXE%" "%~dp0scripts\deploy_vps.py" %*
if errorlevel 1 (
  echo.
  echo [FAIL] Deploy that bai - vui long kiem tra thong bao loi phia tren.
  if "%CI%"=="" pause
  exit /b 1
)

echo.
echo [OK] Deploy Backend + Frontend + Smoke Check thanh cong!
if "%CI%"=="" pause
