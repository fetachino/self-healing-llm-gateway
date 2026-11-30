# Local-only self-signed certificate for the HA reference stack.
# Never use this certificate in production; terminate TLS with a managed
# certificate (for example, a cloud load balancer or cert-manager).
$ErrorActionPreference = "Stop"
$certs = Join-Path $PSScriptRoot "certs"
New-Item -ItemType Directory -Force -Path $certs | Out-Null
docker run --rm -v "${certs}:/certs" alpine/openssl req -x509 -nodes -newkey rsa:2048 `
  -days 30 -keyout /certs/server.key -out /certs/server.crt `
  -subj "/CN=localhost" -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
if ($LASTEXITCODE -ne 0) { throw "certificate generation failed" }
$pem = (Get-Content (Join-Path $certs "server.crt") -Raw) + (Get-Content (Join-Path $certs "server.key") -Raw)
[System.IO.File]::WriteAllText((Join-Path $certs "server.pem"), $pem)
Write-Output "wrote ${certs}\server.pem (local self-signed certificate)"
