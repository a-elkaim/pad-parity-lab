# Saves padlog's live stream (TCP 9099) to captures\ at the repo root and shows it. Ctrl+C stops.
# Reconnects until padlog answers, so it can be started before the payload.
#   .\receive-log.ps1 -Ps5 <ps5-ip>
param([Parameter(Mandatory)][string]$Ps5, [int]$Port = 9099)
$dir = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) 'captures'
New-Item -ItemType Directory -Force $dir | Out-Null
$file = Join-Path $dir ("padlog-{0:yyyyMMdd-HHmmss}.txt" -f (Get-Date))
Write-Host "saving to $file"
while ($true) {
    try { $c = [Net.Sockets.TcpClient]::new($Ps5, $Port); break } catch { Start-Sleep 2 }
}
$r = [IO.StreamReader]::new($c.GetStream())
while ($null -ne ($line = $r.ReadLine())) {
    $stamped = "{0:HH:mm:ss.fff} {1}" -f (Get-Date), $line
    Add-Content -LiteralPath $file -Value $stamped
    Write-Host $stamped
}
Write-Host "padlog closed the connection; log: $file"
