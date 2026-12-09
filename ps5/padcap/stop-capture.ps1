# Asks padcap to stop: it restores the game's original functions and closes the capture.
#   .\stop-capture.ps1 -Ps5 <ps5-ip>
param([Parameter(Mandatory)][string]$Ps5, [int]$Port = 9111)
$c = [Net.Sockets.TcpClient]::new($Ps5, $Port); $c.Close()
Write-Host "stop sent to ${Ps5}:$Port"
