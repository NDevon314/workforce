@echo off
rem Compatibility entry point for existing shortcuts. The desktop app owns its own lifetime.
start "" /min powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0launch.ps1" %*
