@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo === [1/4] Kiem tra Python va Node.js ===
where python >nul 2>nul
if errorlevel 1 (
  echo [FAIL] Chua tim thay Python tren PATH. Vui long cai Python 3.12+ truoc.
  if "%CI%"=="" pause
  exit /b 1
)
where npm >nul 2>nul
if errorlevel 1 (
  echo [FAIL] Chua tim thay npm tren PATH. Vui long cai Node.js LTS truoc.
  if "%CI%"=="" pause
  exit /b 1
)

echo.
echo === [2/4] Khoi tao virtualenv (.venv) va cai thu vien Python ===
if not exist "%~dp0.venv\Scripts\python.exe" (
  python -m venv "%~dp0.venv"
  if errorlevel 1 (
    echo [FAIL] Khong tao duoc .venv.
    if "%CI%"=="" pause
    exit /b 1
  )
)
"%~dp0.venv\Scripts\python.exe" -m pip install --upgrade pip
"%~dp0.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt" pytest
if errorlevel 1 (
  echo [FAIL] Cai thu vien Python that bai.
  if "%CI%"=="" pause
  exit /b 1
)

echo.
echo === [3/4] Cai thu vien Frontend Mini App (miniapp/) ===
pushd "%~dp0miniapp"
call npm install
if errorlevel 1 (
  popd
  echo [FAIL] Cai thu vien npm trong miniapp/ that bai.
  if "%CI%"=="" pause
  exit /b 1
)
popd

echo.
echo === [4/4] Kiem tra file cau hinh .env ===
if not exist "%~dp0.env" (
  copy /Y "%~dp0.env.example" "%~dp0.env" >nul
  echo [INFO] Da tao file .env tu .env.example — hay mo .env va dien BOT_TOKEN, OPENROUTER_API_KEY, ADMIN_USER_IDS.
) else (
  echo [INFO] Da co san file .env, giu nguyen khong ghi de.
)

echo.
echo [OK] Setup moi truong hoan tat!
echo   - Chay test Backend : .venv\Scripts\python -m pytest -q
echo   - Chay test Frontend: cd miniapp ^&^& npm test
echo   - Deploy len VPS    : bam dup deploy_vps.bat
if "%CI%"=="" pause
