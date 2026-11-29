@echo off
chcp 65001 >nul
title 途策 TripCraft - 停止服务
cd /d "%~dp0"

rem The service runs headless in the background. You can also stop it with
rem the Exit button in the page header; this script is the fallback for when
rem the page cannot be opened.
rem NOTE: keep every rem line ASCII (see start.bat for the reason).

set "PY="
for /f "delims=" %%I in ('where python.exe 2^>nul') do if not defined PY set "PY=%%I"

if not defined PY (
  echo [x] 找不到 python.exe，无法发送停止请求。
  echo     请打开任务管理器，结束 pythonw.exe / python.exe 进程。
  echo.
  pause
  exit /b 1
)

echo ==========================================
echo   途策 TripCraft - 停止后台服务
echo ==========================================
echo.
"%PY%" "stop_server.py" %*
echo.
pause
