@echo off
chcp 65001 >nul
title Galaxy - stop
cd /d "%~dp0"
set "REPO_DIR=%CD%"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
%PY% main.py --stop

:: 上面停不掉的(Python 环境坏了、依赖没装):按命令行找,只认带着本仓库路径的,和拉起它们的那个 main.py。
:: 命令行对不上的一概不动。最后再看一眼,还在的如实说。
powershell -NoProfile -Command "function Find { $all = @(Get-CimInstance Win32_Process); $mine = @($all | Where-Object { $_.Name -match '^(pythonw?|electron)\.exe$' -and $_.CommandLine -and $_.CommandLine.IndexOf($env:REPO_DIR + '\', [StringComparison]::OrdinalIgnoreCase) -ge 0 }); foreach ($p in $mine) { $top = $p; while ($up = $all | Where-Object { $_.ProcessId -eq $top.ParentProcessId -and $_.Name -like 'python*' -and $_.CommandLine -like '*main.py*' }) { $top = $up }; $top.ProcessId } }; foreach ($id in @(Find | Select-Object -Unique)) { taskkill /PID $id /T /F 2>&1 | Out-Null }; Start-Sleep -Milliseconds 500; $left = @(Find | Select-Object -Unique); if ($left) { Write-Host ('[X] Still running, pid ' + ($left -join ', ')); exit 1 }; Write-Host '[OK] Nothing from this folder is running.'"
set "CODE=%ERRORLEVEL%"
echo %CMDCMDLINE% | find /i "/c" >nul && pause
exit /b %CODE%
