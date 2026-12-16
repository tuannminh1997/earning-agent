@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
python "%~dp0scripts\set_model.py" %*
if errorlevel 1 (
  echo.
  echo Doi model that bai - bot chua duoc xac nhan chay.
  pause
  exit /b 1
)
echo.
pause
