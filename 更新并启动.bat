@echo off
chcp 65001 >nul
title MiniWorkBuddy - 更新并启动
cd /d "%~dp0"

echo ==========================================================
echo   MiniWorkBuddy
echo ==========================================================
echo.

if not exist ".git" (
    echo   [!] 这个副本不是从 GitHub 克隆的，没法自动更新。
    echo.
    echo   要获得自动更新能力，请用下面方式之一获取代码：
    echo     1. 安装了 Git：git clone ^<仓库地址^>
    echo     2. 没装 Git：到 GitHub 页面点 Code - Download ZIP
    echo.
    echo   现在仍然可以直接启动（使用当前这份代码）：
    echo.
    pause
    goto START
)

echo   正在拉取最新代码...
git pull
echo.
echo   拉取完成，正在启动...
echo.

:START
start "MiniWorkBuddy-Server" /min cmd /c "python web_app.py"
ping -n 4 127.0.0.1 >nul
start "" http://127.0.0.1:8000/

echo   界面已在浏览器打开。
echo   停止：关闭最小化的 MiniWorkBuddy-Server 窗口
echo.
echo   按任意键关闭本窗口（服务继续运行）
pause >nul