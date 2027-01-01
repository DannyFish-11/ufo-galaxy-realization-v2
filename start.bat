@echo off
chcp 65001 >nul
title Galaxy
cd /d "%~dp0"

:: Keep this file ASCII: cmd reads it in the system code page. Installing and picking a Python is done by main.py (launcher/first_run.py).
set "PY="
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "" >nul 2>&1 && set "PY=.venv\Scripts\python.exe"
)
:: On a Windows without Python, "python" is a stub that opens the Store, so only a real run counts.
if not defined PY python -c "" >nul 2>&1 && set "PY=python"
if not defined PY py -3 -c "" >nul 2>&1 && set "PY=py -3"
if not defined PY (
    echo [X] Python not found. Install Python 3.10 or newer ^(64-bit^), tick "Add python.exe to PATH", then run this again:
    echo     https://www.python.org/downloads/
    pause
    exit /b 1
)

%PY% main.py %*
set "CODE=%ERRORLEVEL%"
:: 15 = stopped by stop.bat, not an error
if "%CODE%"=="15" exit /b 0
:: A double-clicked window closes when this ends; keep it open on errors so they can be read.
if not "%CODE%"=="0" echo %CMDCMDLINE% | find /i "/c" >nul && pause
exit /b %CODE%
