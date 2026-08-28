$ErrorActionPreference = 'Continue'

$tradeDir = Split-Path -Parent $PSCommandPath
$nodePath = 'C:\Program Files\nodejs\node.exe'
$serviceFile = Join-Path $tradeDir 'src\unified-service.ts'
$hostLog = Join-Path $tradeDir 'unified-service-host.log'

while ($true) {
  $timestamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
  Add-Content -LiteralPath $hostLog -Value "$timestamp starting unified service"
  & $nodePath --import tsx $serviceFile *>> $hostLog
  $exitCode = $LASTEXITCODE
  $timestamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
  Add-Content -LiteralPath $hostLog -Value "$timestamp unified service exited with code $exitCode; restarting in 5 seconds"
  Start-Sleep -Seconds 5
}
