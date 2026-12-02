@echo off
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --onefile --noconsole ^
  --name EarGuard ^
  --icon "assets\earguard.ico" ^
  --add-data "assets\earguard.ico;assets" ^
  --hidden-import hid ^
  --hidden-import pycaw.pycaw ^
  --hidden-import comtypes.stream ^
  --exclude-module pyaudiowpatch ^
  --exclude-module pytest ^
  --exclude-module matplotlib ^
  --exclude-module PIL ^
  main.py
if exist "dist\EarGuard.exe" copy /Y "dist\EarGuard.exe" "EarGuard.exe" >nul
echo Build finished: %~dp0EarGuard.exe
