param([string]$Bundle = '', [string]$Target = '', [ValidateSet('auto','cpu','cu130')][string]$Compute = 'auto', [switch]$NoPath)
$ErrorActionPreference = 'Stop'
$nervRoot = if ($env:NERV_HOME) { $env:NERV_HOME } else { Join-Path $env:USERPROFILE '.nerv' }
$env:NERV_HOME = $nervRoot
$arch = [System.Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture.ToString()
if ($arch -ne 'X64') { throw 'This release requires a Windows x64 process. ARM and 32-bit Windows are not supported.' }
if ($Target -and $Target -ne 'windows-x86_64') { throw 'Target conflicts with this Windows process.' }
$Target = 'windows-x86_64'
Get-Command curl.exe -ErrorAction Stop | Out-Null
$releaseBase = if ($env:NERV_RELEASE_BASE) { $env:NERV_RELEASE_BASE } else { 'https://github.com/Yanshi-Robotics/nerv/releases/latest/download' }
New-Item -ItemType Directory -Force -Path "$nervRoot/bin", "$nervRoot/bootstrap" | Out-Null

$staging = Join-Path "$nervRoot/bootstrap" (".staging-" + [guid]::NewGuid().ToString('N'))
$backup = Join-Path "$nervRoot/bootstrap" (".prev-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $staging, $backup | Out-Null
$swapped = $false

function Get-Entry($name, $local) {
 if ($Bundle) { Copy-Item "$Bundle/$name" "$staging/$local" }
 else {
  & curl.exe --fail --location --proto '=https' --proto-redir '=https' --retry 5 --connect-timeout 60 --max-time 180 "$releaseBase/$name" -o "$staging/$local"
  if ($LASTEXITCODE -ne 0) { throw "Could not obtain $name. Rerun the installer to retry." }
 }
}

try {
 Get-Entry "seed-$Target.ps1" 'seed.ps1'
 & "$staging/seed.ps1"
 Get-Entry 'nerv-installer.pyz' 'nerv-installer.pyz'
 Get-Entry 'launch.py' 'launch.py'
 Get-Entry 'manifest-v2.json' 'manifest-v2.json'

 $manifestData = Get-Content "$staging/manifest-v2.json" -Raw | ConvertFrom-Json
 foreach ($name in @('nerv-installer.pyz', 'launch.py')) {
  if ((Get-FileHash "$staging/$name" -Algorithm SHA256).Hash.ToLower() -ne $manifestData.files.$name.sha256) {
   throw "Installer checksum mismatch: $name"
  }
 }

 foreach ($f in @('nerv-installer.pyz', 'install.py', 'launch.py', 'manifest-v2.json', 'release.json')) {
  $existing = Join-Path "$nervRoot/bootstrap" $f
  if (Test-Path $existing) { Copy-Item -Force $existing (Join-Path $backup $f) }
 }
 $swapped = $true
 Move-Item -Force "$staging/nerv-installer.pyz" "$nervRoot/bootstrap/nerv-installer.pyz"
 Move-Item -Force "$staging/launch.py" "$nervRoot/bootstrap/launch.py"
 Move-Item -Force "$staging/manifest-v2.json" "$nervRoot/bootstrap/manifest-v2.json"
 Move-Item -Force "$staging/seed.ps1" "$nervRoot/bootstrap/seed.ps1"

 $python = (Get-Content "$nervRoot/bootstrap/python-path" -Raw).Trim()
 $manifest = if ($Bundle) { Join-Path $Bundle 'manifest-v2.json' } else { "$nervRoot/bootstrap/manifest-v2.json" }
 & $python "$nervRoot/bootstrap/nerv-installer.pyz" --manifest $manifest --target $Target --compute $Compute
 if ($LASTEXITCODE -ne 0) { throw 'NERV installation failed' }
} catch {
 if ($swapped -and (Test-Path $backup)) {
  foreach ($f in @('nerv-installer.pyz', 'install.py', 'launch.py', 'manifest-v2.json', 'release.json')) {
   $saved = Join-Path $backup $f
   if (Test-Path $saved) { Move-Item -Force $saved (Join-Path "$nervRoot/bootstrap" $f) }
  }
 }
 throw
} finally {
 Remove-Item -Recurse -Force $staging, $backup -ErrorAction SilentlyContinue
}

@'
@echo off
if not defined NERV_HOME set "NERV_HOME=%USERPROFILE%\.nerv"
set /p NERV_BOOTSTRAP_PYTHON=<"%NERV_HOME%\bootstrap\python-path"
"%NERV_BOOTSTRAP_PYTHON%" "%NERV_HOME%\bootstrap\launch.py" %*
'@ | Set-Content -Encoding ascii "$nervRoot/bin/nerv.cmd"
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not $NoPath -and ($userPath -split ';') -notcontains "$nervRoot\bin") { [Environment]::SetEnvironmentVariable('Path', "$nervRoot\bin;$userPath", 'User') }
Write-Host 'Open a new terminal and run nerv. Windows hardware support is experimental.'
Get-Command nerv -All -ErrorAction SilentlyContinue
