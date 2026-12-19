@echo off
setlocal DisableDelayedExpansion
set "PAMR_FOLDER=%~dp0"
set "PAMR_SCRIPT=%~f0"
powershell.exe -NoLogo -NoProfile -NonInteractive -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$folder = $env:PAMR_FOLDER;" ^
  "$data = Get-Content -LiteralPath $env:PAMR_SCRIPT -Encoding ASCII -Tail 1;" ^
  "$catalog = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($data)) | ConvertFrom-Json;" ^
  "$utf8 = [Text.UTF8Encoding]::new($false);" ^
  "$available = @(); foreach ($entry in $catalog.os_list) {" ^
  "  $file = Join-Path $folder $entry.url;" ^
  "  if (!(Test-Path -LiteralPath $file -PathType Leaf)) {Write-Host 'Skipping missing image' $file; continue};" ^
  "  Write-Host 'Checking' $file;" ^
  "  if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $entry.image_download_sha256) {throw ('Checksum mismatch for ' + $file)};" ^
  "  $entry.url = ([uri]$file).AbsoluteUri;" ^
  "  $icon = Join-Path $folder $entry.icon;" ^
  "  [IO.File]::WriteAllText($icon, $catalog.icons.($entry.icon), $utf8);" ^
  "  $entry.icon = ([uri]$icon).AbsoluteUri;" ^
  "  $available += $entry;" ^
  "}; if (!$available.Count) {throw 'Copy a matching PAMR .img.xz file into this folder first.'};" ^
  "$catalog.os_list = $available;" ^
  "$output = Join-Path $folder 'pamr-imager.json';" ^
  "$catalog.PSObject.Properties.Remove('icons');" ^
  "$menu = $catalog | ConvertTo-Json -Depth 12;" ^
  "[IO.File]::WriteAllText($output, $menu, $utf8);" ^
  "[IO.File]::WriteAllText((Join-Path $folder 'pamr.rpi-imager-manifest'), $menu, $utf8);" ^
  "Write-Host 'Select this file in Imager under Content Repository:' $output"
if errorlevel 1 (
  echo Menu creation failed. Check the files and try again.
  pause
  exit /b 1
)
pause
exit /b 0
__CATALOG__
