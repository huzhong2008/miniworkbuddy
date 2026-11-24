@echo off
chcp 65001 >nul
title 途策 TripCraft - 更新并启动
cd /d "%~dp0"

echo ==========================================
echo   1. 正在拉取最新代码...
echo ==========================================
git pull
if errorlevel 1 (
    echo.
    echo   [警告] 拉取失败！可能是网络连不上 GitHub。
    echo          本次启动用的还是【本地现有代码】，不是最新版。
    echo          如需更新，请等网络恢复后重新双击本脚本，
    echo          或让搭档把改动的文件直接发给你。
    echo.
) else (
    echo.
    echo   [OK] 已拉取完成。
    echo.
)

echo ==========================================
echo   2. 正在重启服务...
echo ==========================================
set "MINIWORKBUDDY_NO_BROWSER=1"
start "途策-Server" /min cmd /c "python web_app.py"
ping -n 4 127.0.0.1 >nul
start "" http://127.0.0.1:8000/

echo   界面已在浏览器打开。
echo   停止：关闭最小化的「途策-Server」窗口
echo.
echo   按任意键关闭本窗口（服务继续运行）
pause >nul