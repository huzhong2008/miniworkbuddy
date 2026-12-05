@echo off
chcp 65001 >nul
title 途策 TripCraft - 更新并启动
cd /d "%~dp0"

rem Order matters: stop the old service, then git pull, then start.
rem Otherwise the old process keeps holding port 8000, the new code cannot
rem bind, and the browser silently shows the old build.
rem NOTE: keep every rem line ASCII (see start.bat for the reason).

set "PY="
for /f "delims=" %%I in ('where python.exe 2^>nul') do if not defined PY set "PY=%%I"

echo ==========================================
echo   1. 停止正在运行的服务
echo ==========================================
if defined PY (
  "%PY%" "stop_server.py" --quiet
  if errorlevel 2 (
    echo   [提示] 旧服务没能自动停止（共享模式或属于旧版本），
    echo          若随后启动失败，请手动结束 pythonw.exe 再重试。
  ) else (
    echo   [OK] 旧服务已停止（本来没在运行也算正常）。
  )
) else (
  echo   [提示] 找不到 python.exe，跳过停止步骤。
)
echo.

echo ==========================================
echo   2. 拉取最新代码
echo ==========================================
if exist ".git" goto HAS_GIT

echo   [提示] 当前目录不是 Git 仓库，大概率是下载 ZIP 解压出来的。
echo          这种版本没有版本历史，无法自动更新。
echo.
echo          更新方式：到 GitHub 重新下载最新 ZIP，解压到一个新目录。
echo          地址：https://github.com/huzhong2008/miniworkbuddy
echo.
echo          本次将直接用现有代码启动（网络与代码都没问题）。
echo.
goto AFTER_PULL

:HAS_GIT
git pull
if errorlevel 1 (
  echo.
  echo   [警告] 拉取失败！可能是网络连不上 GitHub。
  echo          本次启动用的还是【本地现有代码】，不是最新版。
  echo          如需更新，请等网络恢复后重新双击本脚本。
  echo.
) else (
  echo.
  echo   [OK] 已拉取完成。
  echo.
)

:AFTER_PULL

echo ==========================================
echo   3. 启动
echo ==========================================
set "PYW="
for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do if not defined PYW set "PYW=%%I"
if not defined PYW (
  for /f "delims=" %%I in ('where python.exe 2^>nul') do (
    if not defined PYW if exist "%%~dpIpythonw.exe" set "PYW=%%~dpIpythonw.exe"
  )
)

if not defined PYW (
  echo   [x] 找不到 pythonw.exe，请检查 Python 是否装好。
  echo.
  pause
  exit /b 1
)

start "" /b "%PYW%" "launcher.pyw"
echo   已在后台启动，浏览器稍后会自动打开。
echo   停止服务：点界面右上角「退出」，或双击 停止.bat。
echo.
exit /b 0
