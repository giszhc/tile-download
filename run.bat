@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist "聆境瓦片下载器.exe" goto runexe

where py >nul 2>nul
if %errorlevel%==0 goto runpy

where python >nul 2>nul
if %errorlevel%==0 goto runpython

echo.
echo 没找到 聆境瓦片下载器.exe，也没检测到 Python。
echo 请到 Releases 页面下载 Windows 版（压缩包里带 exe）。
echo.
pause
exit /b 1

:runexe
"聆境瓦片下载器.exe"
goto done

:runpy
py -3 tile_download.py
goto done

:runpython
python tile_download.py

:done
echo.
pause
