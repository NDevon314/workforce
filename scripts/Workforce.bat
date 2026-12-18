@echo off
rem Workforce: double-click to update, install anything new, and start.
rem Keep this window open while you use Workforce: closing it stops Workforce.
rem Run from a temp copy, so updating this file mid-run (git pull) is safe.
if not "%WORKFORCE_LAUNCHER%"=="1" (
  set "WORKFORCE_LAUNCHER=1"
  set "WORKFORCE_HOME=%~dp0.."
  copy /y "%~f0" "%TEMP%\workforce-launch.bat" >nul
  call "%TEMP%\workforce-launch.bat" %*
  exit /b
)
set "WORKFORCE_LAUNCHER="
cd /d "%WORKFORCE_HOME%"
title Workforce
set PYTHONUTF8=1
set REV=
set OLDREV=

where git >nul 2>nul
if errorlevel 1 goto checkinstall
if not exist ".git" goto checkinstall
echo Checking for updates...
git pull --ff-only -q
if errorlevel 1 echo Could not update right now; starting the version you have.
for /f %%r in ('git rev-parse HEAD 2^>nul') do set REV=%%r

:checkinstall
if not exist ".venv\Scripts\python.exe" goto install
if exist ".venv\workforce-rev" set /p OLDREV=<".venv\workforce-rev"
if "%REV%"=="%OLDREV%" goto run

:install
echo Installing / updating Workforce (first time takes a few minutes)...
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install.ps1"
if not exist ".venv\Scripts\python.exe" goto failed
if defined REV (echo %REV%>".venv\workforce-rev")

:run
echo.
echo Starting Workforce... the dashboard opens in its own window or your browser.
echo Close this window to stop Workforce.
".venv\Scripts\python.exe" -m workforce --app %*
if errorlevel 1 goto failed
exit /b 0

:failed
echo.
echo Workforce stopped with an error. The message above says why.
pause
exit /b 1
