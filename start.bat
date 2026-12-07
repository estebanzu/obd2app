@echo off
setlocal EnableExtensions
title OBD2 AI Diagnostic Server
cd /d "%~dp0"

echo ============================================
echo   OBD2 AI Diagnostic - Gemini Mechanic
echo ============================================

rem ---- locate Python 3 ----
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
    where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo [ERROR] Python 3 was not found. Install it from https://www.python.org/downloads/
    echo         and tick "Add python.exe to PATH" during setup.
    pause
    exit /b 1
)

rem ---- create venv if needed ----
if not exist ".venv\Scripts\python.exe" (
    echo [setup] Creating virtual environment in .venv ...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create the virtual environment.
        pause
        exit /b 1
    )
)

call ".venv\Scripts\activate.bat"

rem ---- install / update dependencies ----
echo [setup] Installing dependencies (first run may take a minute) ...
python -m pip install --upgrade pip -q --disable-pip-version-check
python -m pip install -r requirements.txt -q --disable-pip-version-check
if errorlevel 1 (
    echo [ERROR] Dependency installation failed. Check your internet connection.
    pause
    exit /b 1
)

rem ---- seed .env from template ----
if not exist ".env" (
    copy /y ".env.example" ".env" >nul
    echo [setup] Created .env - add your GEMINI_API_KEY there or via Settings in the UI.
)

rem ---- open browser after the server has had time to boot ----
start "" /min cmd /c "timeout /t 4 /nobreak >nul && start http://127.0.0.1:8000"

echo [run] Starting server on http://127.0.0.1:8000  (press Ctrl+C to stop)
python app.py

echo.
echo Server stopped.
pause
endlocal
