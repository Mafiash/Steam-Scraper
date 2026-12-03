@echo off
rem Runs the backend test suite (no API key or network needed).
rem Uses the .venv that start-local.bat creates - run that once first.
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo The Python environment does not exist yet - run start-local.bat once first.
    pause
    exit /b 1
)

cd backend
"%~dp0.venv\Scripts\python.exe" -m pytest %*
set "RESULT=%ERRORLEVEL%"
echo.
if "%RESULT%"=="0" (echo All tests passed.) else (echo Some tests FAILED - see above.)
pause
exit /b %RESULT%
