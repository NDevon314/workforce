@echo off
rem Double-click to start Workforce. Keep this window open while you use it: closing it stops Workforce.
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
  echo Workforce is not installed yet. Running the installer first...
  powershell -ExecutionPolicy Bypass -File "%~dp0install.ps1"
)
if not exist ".venv\Scripts\python.exe" goto failed
title Workforce
set PYTHONUTF8=1
echo Starting Workforce... the dashboard opens in its own window or your browser.
".venv\Scripts\python.exe" -m workforce --app %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo.
echo Workforce stopped with an error. The message above says why.
pause
exit /b 1
