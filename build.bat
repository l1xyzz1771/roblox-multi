@echo off
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python not found in PATH.
  pause
  exit /b 1
)
python -m pip show pyinstaller >nul 2>nul
if errorlevel 1 python -m pip install pyinstaller
python -m PyInstaller --onefile --name RobloxMulti --clean --noconfirm multi.py
echo.
echo === done: dist\RobloxMulti.exe ===
pause
