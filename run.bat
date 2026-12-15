@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist "聆境瓦片下载器.exe" goto noexe

"聆境瓦片下载器.exe"
goto done

:noexe
echo.
echo 没找到 聆境瓦片下载器.exe。
echo 请到 Releases 页面重新下载 Windows 版（压缩包里带 exe）。
echo 想用源码跑：克隆仓库后执行 python tile_download.py
echo.
pause
exit /b 1

:done
echo.
pause
