@echo off
setlocal
cd /d "%~dp0"

echo === RUET Meal Token Automation - Windows Setup ===
if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    python -m venv .venv || goto :error
)

echo Installing dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip || goto :error
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :error

echo.
echo Setup complete!
echo Next step: double-click "Launch Dashboard.bat" to configure your account.
echo (Google Chrome is used by default; no extra browser download is needed if Chrome is installed.)
pause
exit /b 0

:error
echo.
echo Setup failed. Make sure Python 3 is installed and added to PATH.
pause
exit /b 1
