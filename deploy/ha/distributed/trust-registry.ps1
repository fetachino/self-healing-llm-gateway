$ErrorActionPreference = "Stop"
$dm = "C:\Users\abald\AppData\Local\Temp\docker-machine.exe"
$src = Join-Path $PSScriptRoot "trust-registry.sh"
foreach ($n in @("shg-node-a","shg-node-b","shg-node-c")) {
  $p = Start-Process -FilePath $dm -ArgumentList @("ssh", $n, "cat > /tmp/trust-registry.sh") -RedirectStandardInput $src -NoNewWindow -Wait -PassThru
  if ($p.ExitCode -ne 0) { throw "upload failed for $n" }
  & $dm ssh $n "sudo sh /tmp/trust-registry.sh"
  if ($LASTEXITCODE -ne 0) { throw "trust failed for $n" }
}