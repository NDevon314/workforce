# Windows desktop entry point. Do not hold the console or the update lock while the app runs.
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$logs = Join-Path $env:USERPROFILE ".workforce\logs"
$log = Join-Path $logs "launcher.log"
$owned = $false
function Invoke-LaunchStep($program, $arguments, $label) {
    $status.Text = $label
    $form.Refresh()
    $outFile = Join-Path $logs "$PID.out"
    $errFile = Join-Path $logs "$PID.err"
    $child = Start-Process -FilePath $program -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput $outFile -RedirectStandardError $errFile
    $null = $child.Handle
    while (-not $child.WaitForExit(100)) { [Windows.Forms.Application]::DoEvents() }
    $child.WaitForExit()
    Add-Content -LiteralPath $log -Value $label
    foreach ($file in @($outFile, $errFile)) {
        Get-Content -LiteralPath $file | Add-Content -LiteralPath $log
        Remove-Item -LiteralPath $file
    }
    return $child.ExitCode
}
try {
    Add-Type -AssemblyName System.Windows.Forms
    [IO.Directory]::CreateDirectory($logs) | Out-Null
    Set-Location -LiteralPath $root
    $mutex = New-Object Threading.Mutex($false, "Local\WorkforceDesktopSetup")
    try { $owned = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
    if (-not $owned) { exit 0 }
    Set-Content -LiteralPath $log -Value (Get-Date)
    $form = New-Object Windows.Forms.Form
    $form.Text = "Workforce"
    $form.StartPosition = "CenterScreen"
    $form.FormBorderStyle = "FixedDialog"
    $form.ControlBox = $false
    $form.ClientSize = New-Object Drawing.Size(420, 84)
    $status = New-Object Windows.Forms.Label
    $status.Dock = "Fill"
    $status.TextAlign = "MiddleCenter"
    $status.Text = "Opening Workforce..."
    $bar = New-Object Windows.Forms.ProgressBar
    $bar.Dock = "Bottom"
    $bar.Style = "Marquee"
    $form.Controls.AddRange(@($status, $bar))
    $form.Show()
    $form.Refresh()
    $prompt, $interactive = $env:GIT_TERMINAL_PROMPT, $env:GCM_INTERACTIVE
    $env:GIT_TERMINAL_PROMPT = "0"
    $env:GCM_INTERACTIVE = "Never"
    $rev = $null
    if ((Test-Path .git) -and (Get-Command git.exe -ErrorAction SilentlyContinue)) {
        $code = Invoke-LaunchStep "git.exe" "pull --ff-only -q" "Checking for updates..."
        if ($code -ne 0) {
            $status.Text = "Update unavailable. Opening the installed version..."
            $form.Refresh()
            Start-Sleep -Milliseconds 1200
        }
        $rev = git.exe rev-parse HEAD
    }
    $env:GIT_TERMINAL_PROMPT, $env:GCM_INTERACTIVE = $prompt, $interactive
    $python = Join-Path $root ".venv\Scripts\python.exe"
    $stamp = ".venv\workforce-rev"
    if (!(Test-Path $python) -or ($rev -and (!(Test-Path $stamp) -or (Get-Content $stamp -First 1) -ne $rev))) {
        . (Join-Path $PSScriptRoot "find_python.ps1")
        if (!(Test-Path $python) -and !(Find-Python)) {
            $ask = "Workforce needs Python, a free program from python.org.`n`nInstall it now? It takes a minute or two, and accepts Python's license for you."
            if ([Windows.Forms.MessageBox]::Show($form, $ask, "Workforce", "YesNo", "Question") -ne "Yes") { exit 0 }
            if (Get-Command winget.exe -ErrorAction SilentlyContinue) {
                $null = Invoke-LaunchStep "winget.exe" "install --id Python.Python.3.13 --exact --source winget --scope user --silent --accept-package-agreements --accept-source-agreements" "Installing Python..."
                # This window started before Python was there: look at the PATH again.
                $env:Path = [Environment]::GetEnvironmentVariable("Path", "User") + ";" + $env:Path
            }
            if (!(Find-Python)) {
                Start-Process "https://www.python.org/downloads/"
                throw "Python has to be installed first. Get it from the page that just opened, tick 'Add python.exe to PATH', and start Workforce again."
            }
        }
        $code = Invoke-LaunchStep "powershell.exe" '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "scripts\install.ps1"' "Installing Workforce. This may take a few minutes..."
        if ($code -ne 0 -or !(Test-Path $python)) { throw "Installation did not finish." }
        if ($rev) { Set-Content $stamp $rev -Encoding ascii }
    }
    $status.Text = "Opening Workforce..."
    $form.Refresh()
    $params = @('scripts\desktop.py', '--app')
    foreach ($arg in $args) {
        $params += '"' + (([string]$arg -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
    }
    # Give console children the same hidden console.
    $start = New-Object Diagnostics.ProcessStartInfo
    $start.FileName = $python
    $start.Arguments = $params -join " "
    $start.WorkingDirectory = $root
    $start.UseShellExecute = $false
    $start.EnvironmentVariables["PYTHONUTF8"] = "1"
    $start.CreateNoWindow = $true
    [Diagnostics.Process]::Start($start).Dispose()
} catch {
    if ($form) { $form.Hide() }
    $message = "Workforce couldn't open. $($_.Exception.Message)`n`nLog: $log"
    Add-Content -LiteralPath $log -Value $message -ErrorAction SilentlyContinue
    (New-Object -ComObject WScript.Shell).Popup($message, 0, "Workforce", 16) | Out-Null
    exit 1
} finally {
    if ($form) { $form.Dispose() }
    if ($owned) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}
