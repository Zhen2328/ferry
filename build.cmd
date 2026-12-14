@echo off
setlocal
cd /d "%~dp0"

rem 优先用仓库自带的 .venv（Pillow / pystray / PyInstaller 版本锁定），
rem 避免“裸 python”在不同机器上指向不同解释器导致缺依赖。
set "PY=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
echo Python: %PY%

if not exist ferry.ico (
  "%PY%" tools\make-icon.py || goto :err
)

"%PY%" -m PyInstaller --noconfirm --clean --onedir --noconsole ^
  --name ferry ^
  --icon ferry.ico ^
  --add-data "console.html;." ^
  --paths . ^
  --hidden-import PIL.Image ^
  --hidden-import pystray ^
  --hidden-import pystray._win32 ^
  run.py || goto :err

copy /y rules.example.json "dist\ferry\rules.json" >nul
copy /y console.html "dist\ferry\console.html" >nul

echo.
echo Built: dist\ferry\ferry.exe
exit /b 0

:err
echo Build failed.
exit /b 1
