# The command that runs Python 3.11 or newer here, or nothing. Windows' own "python" can be a stub that only opens the Store.
function Find-Python {
  foreach ($cand in @("py -3", "python", "python3")) {
    try {
      $ver = & cmd /c "$cand -c ""import sys; print('%d.%d' % sys.version_info[:2])""" 2>$null
      if ($LASTEXITCODE -eq 0 -and [version]$ver -ge [version]"3.11") { return $cand }
    } catch {}
  }
}
