@echo off
setlocal
cd /d "%~dp0"
if /i "%~1"=="demo-v2" goto :demo_v2
python tools\launch.py %*
set "run_exit=%ERRORLEVEL%"
if /i "%~1"=="review" exit /b %run_exit%
if not "%run_exit%"=="0" pause
exit /b %run_exit%

:demo_v2
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B -m tools.v2_live_demo %*
) else (
    python -B -m tools.v2_live_demo %*
)
exit /b %ERRORLEVEL%
