@echo off
rem Double-click to start streaming to the iPad. Keep this window open; close it to stop.
cd /d "%~dp0"
set PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe
if not exist "%PY%" set PY=py
"%PY%" pc\sender.py --monitor 2 %*
pause
