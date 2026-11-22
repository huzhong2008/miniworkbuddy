@echo off
chcp 65001 >nul
title MiniWorkBuddy - 共享模式
cd /d "%~dp0"

echo ==========================================================
echo   MiniWorkBuddy 共享模式
echo ==========================================================
echo.
echo   启动后下面会显示一个 "局域网访问" 地址，
echo   把它发给朋友，他连着同一个 WiFi 就能打开。
echo.
echo   关闭这个窗口 = 停止共享。
echo ==========================================================
echo.

python web_app.py --lan

echo.
echo 服务已停止。
pause