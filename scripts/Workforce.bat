@echo off
rem Double-click to start Workforce.
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
  powershell -ExecutionPolicy Bypass -File "%~dp0install.ps1"
)
start "" ".venv\Scripts\pythonw.exe" -m workforce --app %*
