@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"
title Dota 2 高光集锦 - 一键录制

echo ======================================================
echo   Dota 2 高光集锦 - 一键录制
echo ======================================================
echo.

rem ---- 1. task file ----
set "TASK="
for %%F in ("*.clip.json") do if not defined TASK set "TASK=%%~fF"
if not defined TASK (
    echo [错误] 这个文件夹里找不到 *.clip.json（录制任务文件）。
    echo        请把 START.cmd 和 xx.clip.json 放在同一个文件夹里再双击。
    echo.
    pause
    exit /b 2
)
if not exist "capture.py" (
    echo [错误] 找不到 capture.py，请确认它和 START.cmd 是一起解压出来的。
    echo.
    pause
    exit /b 2
)

rem ---- 2. Python: bundled runtime\python.exe first, then py / python ----
set "PY="
if exist "%~dp0runtime\python.exe" set PY="%~dp0runtime\python.exe"
if not defined PY (
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 --version >nul 2>nul
        if not errorlevel 1 set PY=py -3
    )
)
if not defined PY (
    where python >nul 2>nul
    if not errorlevel 1 (
        python --version >nul 2>nul
        if not errorlevel 1 set PY=python
    )
)
if not defined PY (
    echo [错误] 这台电脑上没有找到可用的 Python 3（需要 3.8 或更高）。
    echo.
    echo   办法一：装一个 Python 3（https://www.python.org/downloads/ ），
    echo           安装时勾选 "Add python.exe to PATH"，装完再双击本文件。
    echo   办法二：换用自带运行时的集锦包（包里有 runtime\python.exe）。
    echo.
    pause
    exit /b 2
)

rem ---- 3. preflight, no game launch ----
echo 正在预检 Dota 2、ffmpeg、磁盘和端口（约几秒，不会启动游戏）……
echo.
%PY% "capture.py" "%TASK%" --dry-run
if errorlevel 1 (
    echo.
    echo [预检没通过] 请按上面的提示处理后再双击 START.cmd。
    echo.
    pause
    exit /b 1
)

echo.
echo ------------------------------------------------------
echo  预检通过。开始录制后会自动启动 Dota 2 并逐段录制；
echo  期间请不要关闭 Dota 2 窗口（录完脚本会自己把它关掉）。
echo  按任意键开始；不想录了直接关掉本窗口即可。
echo ------------------------------------------------------
pause >nul

rem ---- 4. record ----
%PY% "capture.py" "%TASK%" --out "%~dp0clips"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" goto failed

echo 录制完成！成片和分段都在：%~dp0clips
if exist "%~dp0clips" start "" "%~dp0clips"
pause
exit /b 0

:failed
echo 录制没有完全成功（退出码 %RC%）。
echo 已完成的片段仍在：%~dp0clips
echo 详细结果见：%~dp0clips\result.json
echo 可以把本窗口的日志复制给开发者。
pause
exit /b %RC%
