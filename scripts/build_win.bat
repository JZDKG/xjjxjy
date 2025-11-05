@echo off
setlocal ENABLEDELAYEDEXPANSION

set NAME=CourseBot
set ENTRY=app/entry.py

python -m pip install -U pip setuptools wheel pyinstaller || goto :err

pyinstaller --noconfirm --clean ^
  --name %NAME% ^
  --onefile ^
  --add-data "templates;templates" ^
  --add-data "static;static" ^
  %ENTRY% || goto :err

echo.
echo [OK] Built dist\%NAME%.exe
exit /b 0

:err
echo [ERROR] Build failed
exit /b 1

