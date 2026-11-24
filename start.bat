@echo off
chcp 65001 >nul
title 途策 TripCraft
cd /d "%~dp0"

echo ==========================================
echo   途策 TripCraft 启动中...
echo ==========================================
echo.

set "MINIWORKBUDDY_NO_BROWSER=1"
start "途策-Server" /min cmd /c "python web_app.py"
ping -n 4 127.0.0.1 >nul
start "" http://127.0.0.1:8000/

echo   界面已在浏览器打开。
echo   停止：关闭最小化的「途策-Server」窗口
echo.
echo   按任意键关闭本窗口（服务继续运行）
pause >nul