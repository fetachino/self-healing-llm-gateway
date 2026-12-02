$ErrorActionPreference = "Stop"
$dm = "C:\Users\abald\AppData\Local\Temp\docker-machine.exe"
$tar = "C:\Users\abald\AppData\Local\Temp\registry2.tar"
$p = Start-Process -FilePath $dm -ArgumentList @("ssh", "shg-node-a", "docker load") -RedirectStandardInput $tar -NoNewWindow -Wait -PassThru
Write-Output "exit=$($p.ExitCode)"
& $dm ssh shg-node-a "docker images registry"