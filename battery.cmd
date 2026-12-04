@echo off
setlocal
cd /d "%~dp0"
python tools\battery_menu.py
set "run_exit=%ERRORLEVEL%"
if not "%run_exit%"=="0" pause
exit /b %run_exit%
