# Workforce installer for Windows. Run in PowerShell:  powershell -ExecutionPolicy Bypass -File scripts\install.ps1
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

$py = $null
foreach ($cand in @("py -3", "python", "python3")) {
  try {
    $ver = & cmd /c "$cand -c ""import sys; print('%d.%d' % sys.version_info[:2])""" 2>$null
    if ($LASTEXITCODE -eq 0 -and [version]$ver -ge [version]"3.11") { $py = $cand; break }
  } catch {}
}
if (-not $py) { Write-Error "Python 3.11+ is required. Install it from https://www.python.org/downloads/ (tick 'Add to PATH') and re-run."; exit 1 }

if (-not (Test-Path ".venv")) { & cmd /c "$py -m venv .venv" }
$vpy = ".\.venv\Scripts\python.exe"
& $vpy -m pip install --upgrade pip | Out-Null
& $vpy -m pip install -e ".[desktop]"
if ($LASTEXITCODE -ne 0) {
  Write-Host "Native window support (pywebview) didn't install; continuing without it (the app opens in your browser)."
  & $vpy -m pip install -e .
  if ($LASTEXITCODE -ne 0) { throw "Could not install Workforce dependencies." }
}
if (-not (Test-Path "config.yaml")) { Copy-Item "config.example.yaml" "config.yaml" }

Write-Host ""
Write-Host "Workforce is installed."
Write-Host "  Start the app:      double-click scripts\Workforce.bat   (or: .\scripts\run.ps1)"
Write-Host "  Try the demo:       .\scripts\run.ps1 --mock"
Write-Host "  Local models only:  .\scripts\run.ps1 --local"
Write-Host "Then open Setup in the dashboard to add your Claude API key and GPU machines."

# Block commits/pushes that contain API keys
if (Test-Path .git) { git config core.hooksPath .githooks; Write-Host "Secret-scan git hooks enabled." }

# Desktop + Start menu shortcut
try { & (Join-Path $PSScriptRoot "make_shortcut.ps1") } catch { Write-Host "Couldn't create the shortcut: $_" }
