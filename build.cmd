@echo off
setlocal
cd /d "%~dp0"

if not exist ferry.ico (
  python tools\make-icon.py || goto :err
)

python -m PyInstaller --noconfirm --clean --onedir --noconsole ^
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
