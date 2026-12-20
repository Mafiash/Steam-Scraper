@echo off
setlocal

cd /d "%~dp0"

where docker >nul 2>nul
if errorlevel 1 (
    echo Docker is not installed - starting without Docker instead.
    call "%~dp0start-local.bat" %*
    exit /b %errorlevel%
)

if not exist ".env" (
    echo Note: no .env file next to docker-compose.yml - Docker only reads that one.
    echo You can also paste the API key in the app: Settings button, top-right.
    echo.
)

echo Starting Steam Scraper (first run can take a few minutes to build)...
docker compose up -d --build
if errorlevel 1 (
    echo.
    echo Could not start the app. Is Docker Desktop running?
    echo To run without Docker instead, double-click start-local.bat.
    pause
    exit /b 1
)

echo Waiting for the app to respond on http://localhost:8000 ...
set count=0

:wait
set /a count+=1
curl -s -o nul http://localhost:8000
if not errorlevel 1 goto ready
if %count% GEQ 90 goto timeout
timeout /t 2 /nobreak >nul
goto wait

:ready
start "" http://localhost:8000
goto end

:timeout
echo App did not respond in time - opening the page anyway.
echo If it does not load, run: docker compose logs
start "" http://localhost:8000

:end
endlocal
