# Launches the same locally running app through a temporary HTTPS tunnel.
# Requires cloudflared installed by the user from its official downloads page.
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (Test-Path (Join-Path $PSScriptRoot 'cloudflared.exe')) {
  $cf = Join-Path $PSScriptRoot 'cloudflared.exe'
} else {
  $cmd = Get-Command cloudflared.exe -ErrorAction SilentlyContinue
  if (-not $cmd) { throw 'Install cloudflared from https://developers.cloudflare.com/tunnel/downloads/ or put the official cloudflared.exe in this folder.' }
  $cf = $cmd.Source
}
if (Get-NetTCPConnection -LocalPort 8014 -State Listen -ErrorAction SilentlyContinue) { throw 'Port 8014 is already in use. Close the old judge instance first.' }
if (-not (Test-Path '.venv\Scripts\python.exe')) {
  py -3 -m venv .venv
  if ($LASTEXITCODE -ne 0) { throw 'Python environment creation failed.' }
}
$python = (Resolve-Path '.venv\Scripts\python.exe').Path
& $python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
$secure = Read-Host 'Choose a NEW judge-access password (16+ characters, not your Delta secret)' -AsSecureString
$ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $pw = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
if ($pw.Length -lt 16) { throw 'Password must be at least 16 characters.' }
$env:GLASSBOX_ACCESS_PASSWORD = $pw
$pw = $null
$env:GLASSBOX_HOSTED = '1'
$env:GLASSBOX_JUDGE_MODE = '1'
$env:GLASSBOX_ALLOW_LIVE_TRADING = '0'
$env:GLASSBOX_DB = Join-Path $env:LOCALAPPDATA 'GlassBoxHosted\judge.sqlite3'
$server = $null
try {
  $server = Start-Process -FilePath $python -ArgumentList @('-m','uvicorn','server:app','--host','127.0.0.1','--port','8014','--workers','1') -PassThru
  $ready = $false
  for($i=0;$i -lt 45;$i++){
    Start-Sleep -Seconds 1
    if ($server.HasExited){ throw 'GlassBox server exited. Check its terminal.' }
    try { $r = Invoke-RestMethod 'http://127.0.0.1:8014/api/health' -TimeoutSec 2; if($r.ok -and -not $r.real_trading_enabled){$ready=$true;break} } catch {}
  }
  if(-not $ready){throw 'Judge server did not become ready.'}
  Write-Host 'Share ONLY the HTTPS trycloudflare.com URL shown below with judges.'
  Write-Host 'Browser username: glassbox. Password: the access password you just chose.'
  Write-Host 'Testnet only. Production keys cannot connect. The URL is temporary; keep this window and laptop online.'
  Write-Host 'Use an internet-connected second phone/laptop to verify the link before submitting.'
  & $cf tunnel --protocol http2 --url http://127.0.0.1:8014
} finally {
  if($server -and -not $server.HasExited){Stop-Process -Id $server.Id -Force}
  Remove-Item Env:GLASSBOX_ACCESS_PASSWORD -ErrorAction SilentlyContinue
}
