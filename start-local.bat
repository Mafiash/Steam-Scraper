@echo off
rem Steam Scraper - start WITHOUT Docker.
rem Needs Python 3.10+ (python.org). Node.js (nodejs.org) is needed only to build the
rem web interface the first time and after frontend changes.
rem Everything is installed inside this folder (.venv, frontend\node_modules).
rem Usage: start-local.bat [--no-browser]
setlocal
cd /d "%~dp0"
title Steam Scraper

echo.
echo  === Steam Scraper - local start (no Docker) ===
echo.

rem --- 1. Python 3.10+ ------------------------------------------------------------
set "PY="
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=python"
if not defined PY (
    echo  [!] Python 3.10 or newer was not found.
    echo      Install it from https://www.python.org/downloads/ - tick "Add python.exe to PATH" -
    echo      then run this file again.
    goto :fail
)

rem --- 2. Virtual environment + Python packages -------------------------------
if not exist ".venv\Scripts\python.exe" (
    echo  [1/4] Creating a Python environment in .venv ...
    %PY% -m venv .venv || goto :fail
)
set "VPY=%CD%\.venv\Scripts\python.exe"

fc /b requirements.txt ".venv\requirements.installed.txt" >nul 2>nul
if errorlevel 1 (
    echo  [2/4] Installing Python packages - the first time takes a minute or two ...
    "%VPY%" -m pip install --disable-pip-version-check -q -r requirements.txt || goto :fail
    copy /y requirements.txt ".venv\requirements.installed.txt" >nul
) else (
    echo  [2/4] Python packages are up to date.
)

rem --- 3. Web interface: build it if missing or older than its sources ---------
powershell -NoProfile -Command "$built = 'frontend\dist\index.html'; if (-not (Test-Path $built)) { exit 1 }; $time = (Get-Item $built).LastWriteTime; $newer = Get-ChildItem 'frontend\src', 'frontend\index.html', 'frontend\package.json', 'frontend\vite.config.ts' -Recurse -File | Where-Object { $_.LastWriteTime -gt $time }; if ($newer) { exit 1 } else { exit 0 }"
if errorlevel 1 (
    where npm >nul 2>nul
    if errorlevel 1 (
        if exist "frontend\dist\index.html" (
            echo  [3/4] Node.js not found - using the existing web interface build, which may be outdated.
        ) else (
            echo  [!] The web interface has not been built yet and Node.js was not found.
            echo      Install Node.js LTS from https://nodejs.org/ and run this file again.
            goto :fail
        )
    ) else (
        echo  [3/4] Building the web interface ...
        pushd frontend
        call npm install --no-package-lock --no-audit --no-fund --loglevel=error || goto :fail_frontend
        call npm run build || goto :fail_frontend
        popd
    )
) else (
    echo  [3/4] Web interface is up to date.
)

rem --- 4. API key + port, then start -------------------------------------------
if not exist "backend\.env" if not exist ".env" (
    echo.
    echo  [i] No .env file found. You can paste your Gemini API key in the app itself:
    echo      Settings button in the top-right corner. Or copy .env.example to backend\.env
    echo      and fill in GEMINI_API_KEY.
)

netstat -ano | findstr /r /c:":8000 .*LISTENING" >nul
if not errorlevel 1 (
    echo.
    echo  [i] Port 8000 is already in use - the app is probably already running
    echo      in another window, or the Docker version is running.
    if /i not "%~1"=="--no-browser" start "" http://localhost:8000
    goto :end
)

if /i not "%~1"=="--no-browser" (
    start "" /b powershell -NoProfile -WindowStyle Hidden -Command "$ProgressPreference = 'SilentlyContinue'; for ($i = 0; $i -lt 120; $i++) { try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 'http://127.0.0.1:8000/api/chat/status' | Out-Null; Start-Process 'http://localhost:8000'; exit } catch { Start-Sleep -Seconds 1 } }"
)

echo  [4/4] Starting the app on http://localhost:8000
echo        The browser opens by itself. Close this window or press Ctrl+C to stop the app.
echo.
cd backend
"%VPY%" -m uvicorn app.main:app --port 8000
goto :end

:fail_frontend
popd
:fail
echo.
echo  Could not start the app - see the message above.
pause
exit /b 1

:end
endlocal
