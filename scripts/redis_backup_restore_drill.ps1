<#
.SYNOPSIS
    Verify that a Redis RDB snapshot from the gateway can be restored into a
    disposable Redis container and still serve a sentinel key.

.DESCRIPTION
    This proves that Redis persistence produces a loadable snapshot. It does not
    prove Redis high availability, replication failover, or durability of the AOF
    tail. The source Redis is never stopped and no source key is deleted.
#>
[CmdletBinding()]
param(
    [string]$SourceContainer = "self-healing-llm-gateway-redis-1",
    [string]$DrillContainer = "shg-redis-restore-drill",
    [int]$DrillPort = 56381,
    [string]$OutputDirectory = "docs/evidence"
)

$ErrorActionPreference = "Stop"

function Invoke-Docker {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $output = & docker @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ("docker " + ($Arguments -join " ") + " failed: " + ($output -join " "))
    }
    return ($output -join [Environment]::NewLine)
}

function Invoke-SourceRedis {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $output = & docker exec $SourceContainer redis-cli @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ("redis-cli failed: " + ($output -join " "))
    }
    return ($output -join [Environment]::NewLine).Trim()
}

function Invoke-DrillRedis {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $output = & docker exec $DrillContainer redis-cli @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ("drill redis-cli failed: " + ($output -join " "))
    }
    return ($output -join [Environment]::NewLine).Trim()
}

$stamp = Get-Date -Format "yyyyMMddTHHmmssZ"
New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
$reportPath = Join-Path $OutputDirectory ("redis-backup-restore-" + $stamp + ".json")
$workDir = Join-Path $env:TEMP ("shg-redis-drill-" + $stamp)
New-Item -ItemType Directory -Force -Path $workDir | Out-Null
$dumpPath = Join-Path $workDir "dump.rdb"
$sentinelKey = "shg:drill:sentinel:" + [guid]::NewGuid().ToString("N")
$sentinelValue = "restored-" + [guid]::NewGuid().ToString("N")
$result = "fail"
$failure = $null
$sourceKeys = $null
$restoredKeys = $null
$restoredValue = $null
$dumpBytes = $null
$dumpSha256 = $null
$started = Get-Date
$containerStarted = $false

try {
    Write-Host "Checking source Redis..."
    $pong = Invoke-SourceRedis @("PING")
    if ($pong -ne "PONG") { throw "Source Redis did not answer PING" }

    Write-Host "Writing a sentinel key and forcing an RDB snapshot..."
    Invoke-SourceRedis @("SET", $sentinelKey, $sentinelValue, "EX", "600") | Out-Null
    $before = Invoke-SourceRedis @("LASTSAVE")
    Invoke-SourceRedis @("BGSAVE") | Out-Null
    $deadline = (Get-Date).AddSeconds(30)
    do {
        Start-Sleep -Milliseconds 250
        $after = Invoke-SourceRedis @("LASTSAVE")
    } while ($after -eq $before -and (Get-Date) -lt $deadline)
    if ($after -eq $before) { throw "BGSAVE did not advance LASTSAVE within 30 seconds" }
    $sourceKeys = Invoke-SourceRedis @("DBSIZE")

    Write-Host "Copying dump.rdb to the host..."
    Invoke-Docker @("cp", ($SourceContainer + ":/data/dump.rdb"), $dumpPath) | Out-Null
    $dumpBytes = (Get-Item $dumpPath).Length
    $dumpSha256 = (Get-FileHash -Algorithm SHA256 -Path $dumpPath).Hash.ToLowerInvariant()

    if (docker ps -a --format "{{.Names}}" | Select-String -SimpleMatch $DrillContainer) {
        throw "Drill container $DrillContainer already exists; refusing to replace it."
    }

    Write-Host "Starting disposable Redis from the snapshot..."
    Invoke-Docker @(
        "run", "--rm", "-d", "--name", $DrillContainer,
        "-p", ("127.0.0.1:" + $DrillPort + ":6379"),
        "-v", ($workDir + ":/data"),
        "redis:7-alpine", "redis-server", "--appendonly", "no", "--dbfilename", "dump.rdb"
    ) | Out-Null
    $containerStarted = $true
    $healthy = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 250
        try {
            if ((Invoke-DrillRedis @("PING")) -eq "PONG") { $healthy = $true; break }
        } catch {}
    }
    if (-not $healthy) { throw "Disposable Redis did not become ready" }

    $restoredValue = Invoke-DrillRedis @("GET", $sentinelKey)
    $restoredKeys = Invoke-DrillRedis @("DBSIZE")
    if ($restoredValue -ne $sentinelValue) {
        throw "Sentinel mismatch after restore: expected $sentinelValue got $restoredValue"
    }
    if ([int]$restoredKeys -lt 1) {
        throw "Disposable Redis restored zero keys"
    }
    $result = "pass"
}
catch {
    $failure = $_.Exception.Message
    Write-Error $_
}
finally {
    try { Invoke-SourceRedis @("DEL", $sentinelKey) | Out-Null } catch {}
    if ($containerStarted) {
        try { Invoke-Docker @("rm", "-f", $DrillContainer) | Out-Null } catch {}
    } else {
        & docker rm -f $DrillContainer 2>&1 | Out-Null
    }
    if (Test-Path $workDir) { Remove-Item -LiteralPath $workDir -Recurse -Force }

    $report = [ordered]@{
        generated_at = (Get-Date).ToUniversalTime().ToString("o")
        result = $result
        failure = $failure
        scope = "RDB snapshot restored into a disposable Redis container. Validates snapshot usability, not Redis replication, sentinel failover, AOF-tail durability, or host-level disaster recovery."
        source = [ordered]@{
            container = $SourceContainer
            ping = "PONG"
            key_count_at_snapshot = $sourceKeys
        }
        snapshot = [ordered]@{
            file = "dump.rdb"
            bytes = $dumpBytes
            sha256 = $dumpSha256
            format = "Redis RDB"
        }
        restore = [ordered]@{
            container = $DrillContainer
            port = $DrillPort
            sentinel_key = $sentinelKey
            sentinel_matched = ($restoredValue -eq $sentinelValue)
            key_count = $restoredKeys
        }
        cleanup = "drill container removed; source sentinel key deleted"
        elapsed_seconds = [Math]::Round(((Get-Date) - $started).TotalSeconds, 3)
    }
    $report | ConvertTo-Json -Depth 8 | Set-Content -Path $reportPath -Encoding utf8
    Write-Host ("Evidence written to " + $reportPath)
}

if ($result -ne "pass") { throw ("Redis backup/restore drill failed: " + $failure) }
Write-Host "Redis backup/restore drill passed."
