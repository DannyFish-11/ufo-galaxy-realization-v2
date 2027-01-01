@echo off
chcp 65001 >nul
title Galaxy
cd /d "%~dp0"

:: 双击就能启动。装依赖、挑 Python 都在 main.py 里(launcher/first_run.py),这里只负责找到一个 Python。
set "PY="
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "" >nul 2>&1 && set "PY=.venv\Scripts\python.exe"
)
:: 没装 Python 的 Windows 上 python 是个跳到应用商店的空壳,所以真跑一下才算数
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
:: 双击打开的窗口一结束就关:出了错要留住,让人看得到
if not "%CODE%"=="0" echo %CMDCMDLINE% | find /i "/c" >nul && pause
exit /b %CODE%
