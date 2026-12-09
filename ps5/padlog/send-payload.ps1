# Sends padlog.elf to the PS5's ELF loader (elfldr / etaHEN, port 9021).
#   .\send-payload.ps1 -Ps5 <ps5-ip>
param([Parameter(Mandatory)][string]$Ps5, [int]$Port = 9021, [string]$Elf = "$PSScriptRoot\padlog.elf")
$ErrorActionPreference = 'Stop'
$bytes = [IO.File]::ReadAllBytes($Elf)
$c = [Net.Sockets.TcpClient]::new($Ps5, $Port)
$s = $c.GetStream(); $s.Write($bytes, 0, $bytes.Length); $s.Flush(); $c.Close()
Write-Host "sent $($bytes.Length) bytes to ${Ps5}:$Port - a PS5 notification 'padlog: waiting for GTA VI' should appear"
