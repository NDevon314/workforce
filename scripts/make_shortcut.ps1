# Puts a "Workforce" shortcut on your Desktop and in the Start menu. Run: powershell -ExecutionPolicy Bypass -File scripts\make_shortcut.ps1
param([string]$Folder)   # given: the shortcut goes only there (the Startup folder, for autostart.py)
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$shell = New-Object -ComObject WScript.Shell
$places = if ($Folder) { @($Folder) } else { @([Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs")) }
foreach ($dir in $places) {
  if (-not $dir -or -not (Test-Path $dir)) { continue }
  $lnk = $shell.CreateShortcut((Join-Path $dir "Workforce.lnk"))
  $lnk.TargetPath = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
  $lnk.Arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + (Join-Path $root "scripts\launch.ps1") + '"'
  $lnk.WindowStyle = 7
  $lnk.WorkingDirectory = $root
  $lnk.IconLocation = (Join-Path $root "static\workforce.ico") + ",0"
  $lnk.Description = "Update and start Workforce"
  $lnk.Save()
}
Write-Host "Shortcut created: double-click 'Workforce' on your Desktop or in the Start menu."
