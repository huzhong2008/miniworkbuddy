@echo off
chcp 65001 >nul
title 途策 TripCraft
cd /d "%~dp0"

rem The only job here: launch the app with pythonw.exe (no console) and
rem exit immediately, so no cmd window is left behind.
rem Real logic lives in launcher.pyw (probe / start / error dialog).
rem NOTE: keep every rem line ASCII. cmd re-reads .bat by byte offset and
rem misparses UTF-8 Chinese comments (it splits a line mid-character and
rem executes the tail). Chinese is safe in echo / title, not in rem.

set "PYW="

rem 1) pythonw.exe on PATH
for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do if not defined PYW set "PYW=%%I"

rem 2) otherwise derive it from python.exe (both live in the same folder)
if not defined PYW (
  for /f "delims=" %%I in ('where python.exe 2^>nul') do (
    if not defined PYW if exist "%%~dpIpythonw.exe" set "PYW=%%~dpIpythonw.exe"
  )
)

if not defined PYW (
  echo [x] 找不到 pythonw.exe。
  echo.
  echo     说明安装 Python 时没有勾选 "Add python.exe to PATH"。
  echo     重新运行 Python 安装包，选 Modify，把这一项勾上即可。
  echo.
  pause
  exit /b 1
)

start "" /b "%PYW%" "launcher.pyw" %*
exit /b 0
