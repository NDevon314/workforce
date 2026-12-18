# Launch Workforce in its own window. Extra arguments pass through (e.g. --mock, --local, --fresh).
Set-Location (Join-Path $PSScriptRoot "..")
if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
  Write-Host "Workforce isn't installed yet. Running the installer first..."
  & powershell -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "install.ps1")
}
& ".\.venv\Scripts\python.exe" -m workforce --app @args
