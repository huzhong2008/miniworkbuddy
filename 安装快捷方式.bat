@echo off
chcp 65001 >nul
title 安装 MiniWorkBuddy 快捷方式
cd /d "%~dp0"

echo ==========================================
echo   正在创建桌面快捷方式...
echo ==========================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_shortcut.ps1"

echo.
echo 按任意键关闭
pause >nul