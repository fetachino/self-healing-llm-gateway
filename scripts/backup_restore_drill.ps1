<#
.SYNOPSIS
    Take a logical PostgreSQL backup of the gateway database and restore it into
    a disposable database on the same server, then verify row counts and schema.

.DESCRIPTION
    This is an executable backup/restore drill, not a claim of host-level disaster
    recovery. It never restores over the source database, never drops the source,
    and refuses drill database names that do not use the disposable prefix.

    The restore target must be a new, empty database. The script drops only that
    disposable database in its cleanup block unless -KeepDrillDatabase is set.
#>
[CmdletBinding()]
param(
    [string]$Container = "self-healing-llm-gateway-postgres-1",
    [string]$SourceDatabase = "gateway",
    [string]$DrillDatabase = "",
    [string]$OutputDirectory = "docs/evidence",
    [switch]$KeepDrillDatabase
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

function Invoke-Psql {
    param(
        [Parameter(Mandatory = $true)][string]$Database,
        [Parameter(Mandatory = $true)][string]$Sql
    )
    return (Invoke-Docker @("exec", $Container, "psql", "-U", "gateway", "-d", $Database, "-tAc", $Sql)).Trim()
}

function Get-TableCounts {
    param([Parameter(Mandatory = $true)][string]$Database)
    $tables = @(
        "alembic_version", "tenants", "api_keys", "providers", "request_classes",
        "requests", "provider_attempts", "queue_jobs", "audit_log", "budget_holds",
        "breaker_transitions", "feature_budgets", "fault_injections",
        "provider_health_snapshots", "routing_events"
    )
    $counts = [ordered]@{}
    foreach ($table in $tables) {
        if ($table -eq "alembic_version") {
            $counts[$table] = (Invoke-Psql -Database $Database -Sql "select count(*) from alembic_version")
        } else {
            $counts[$table] = (Invoke-Psql -Database $Database -Sql ("select count(*) from " + $table))
        }
    }
    return $counts
}

if ($SourceDatabase -in @("postgres", "template0", "template1")) {
    throw "Refusing to use a PostgreSQL maintenance database as the backup source."
}
if ([string]::IsNullOrWhiteSpace($DrillDatabase)) {
    $DrillDatabase = "gateway_restore_drill_" + (Get-Date -Format "yyyyMMdd_HHmmss")
}
if ($DrillDatabase -eq $SourceDatabase) {
    throw "The drill database must differ from the source database."
}
if (-not $DrillDatabase.StartsWith("gateway_restore_drill_")) {
    throw "The drill database must start with 'gateway_restore_drill_' so a destructive cleanup cannot target an unrelated database."
}
if ($DrillDatabase -in @("gateway", "postgres")) {
    throw "Refusing to use a production database name as the drill target."
}

$stamp = Get-Date -Format "yyyyMMddTHHmmssZ"
New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
$localDump = Join-Path $env:TEMP ("shg-backup-" + $stamp + ".dump")
$remoteDump = "/tmp/" + ("shg-backup-" + $stamp + ".dump")
$reportPath = Join-Path $OutputDirectory ("backup-restore-" + $stamp + ".json")
$started = Get-Date
$drillCreated = $false
$result = "fail"
$failure = $null
$sourceCounts = $null
$restoredCounts = $null
$sourceVersion = $null
$restoredVersion = $null
$restoreSeconds = $null
$dumpBytes = $null
$dumpSha256 = $null

try {
    Write-Host "Checking PostgreSQL container and source database..."
    Invoke-Docker @("exec", $Container, "pg_isready", "-U", "gateway", "-d", $SourceDatabase) | Out-Null

    $existing = Invoke-Psql -Database "postgres" -Sql ("select 1 from pg_database where datname = '" + $DrillDatabase + "'")
    if ($existing -eq "1") {
        throw "Drill database $DrillDatabase already exists; refusing to overwrite it."
    }

    Write-Host "Capturing source row counts..."
    $sourceCounts = Get-TableCounts -Database $SourceDatabase
    $sourceVersion = Invoke-Psql -Database $SourceDatabase -Sql "select version_num from alembic_version"

    Write-Host "Writing a custom-format backup inside the container..."
    Invoke-Docker @("exec", $Container, "pg_dump", "-U", "gateway", "-d", $SourceDatabase, "-Fc", "-f", $remoteDump) | Out-Null
    Write-Host "Copying the backup to the host..."
    Invoke-Docker @("cp", ($Container + ":" + $remoteDump), $localDump) | Out-Null
    $dumpBytes = (Get-Item $localDump).Length
    $dumpSha256 = (Get-FileHash -Algorithm SHA256 -Path $localDump).Hash.ToLowerInvariant()

    Write-Host "Creating disposable database $DrillDatabase..."
    Invoke-Docker @("exec", $Container, "createdb", "-U", "gateway", $DrillDatabase) | Out-Null
    $drillCreated = $true

    Write-Host "Restoring the backup into the disposable database..."
    $restoreStarted = Get-Date
    Invoke-Docker @("exec", $Container, "pg_restore", "-U", "gateway", "-d", $DrillDatabase, "--no-owner", "--no-acl", $remoteDump) | Out-Null
    $restoreSeconds = [Math]::Round(((Get-Date) - $restoreStarted).TotalSeconds, 3)

    Write-Host "Verifying schema and row counts..."
    $restoredVersion = Invoke-Psql -Database $DrillDatabase -Sql "select version_num from alembic_version"
    $restoredCounts = Get-TableCounts -Database $DrillDatabase
    if ($restoredVersion -ne $sourceVersion) {
        throw "Alembic version mismatch: source=$sourceVersion restored=$restoredVersion"
    }
    foreach ($table in $sourceCounts.Keys) {
        if ([string]$sourceCounts[$table] -ne [string]$restoredCounts[$table]) {
            throw "Row-count mismatch for ${table}: source=$($sourceCounts[$table]) restored=$($restoredCounts[$table])"
        }
    }
    $result = "pass"
}
catch {
    $failure = $_.Exception.Message
    Write-Error $_
}
finally {
    $cleanup = "not_needed"
    if ($drillCreated -and -not $KeepDrillDatabase) {
        try {
            Invoke-Docker @("exec", $Container, "dropdb", "-U", "gateway", "--if-exists", $DrillDatabase) | Out-Null
            $cleanup = "dropped"
        } catch {
            $cleanup = "failed: " + $_.Exception.Message
        }
    } elseif ($drillCreated) {
        $cleanup = "kept_by_request"
    }
    try {
        Invoke-Docker @("exec", $Container, "rm", "-f", $remoteDump) | Out-Null
    } catch {}
    if (Test-Path $localDump) {
        Remove-Item -LiteralPath $localDump -Force
    }

    $report = [ordered]@{
        generated_at = (Get-Date).ToUniversalTime().ToString("o")
        result = $result
        failure = $failure
        scope = "Logical PostgreSQL backup restored into a separate disposable database on the same server. This validates backup usability, not host-level disaster recovery or Redis restoration."
        source = [ordered]@{
            container = $Container
            database = $SourceDatabase
            alembic_version = $sourceVersion
            row_counts = $sourceCounts
        }
        backup = [ordered]@{
            format = "PostgreSQL custom format (pg_dump -Fc)"
            bytes = $dumpBytes
            sha256 = $dumpSha256
            retained_on_host = $false
        }
        restore = [ordered]@{
            database = $DrillDatabase
            alembic_version = $restoredVersion
            elapsed_seconds = $restoreSeconds
            row_counts = $restoredCounts
            row_counts_match = ($result -eq "pass")
        }
        cleanup = $cleanup
        elapsed_seconds = [Math]::Round(((Get-Date) - $started).TotalSeconds, 3)
    }
    $report | ConvertTo-Json -Depth 8 | Set-Content -Path $reportPath -Encoding utf8
    Write-Host ("Evidence written to " + $reportPath)
}

if ($result -ne "pass") {
    throw ("Backup/restore drill failed: " + $failure)
}
Write-Host "Backup/restore drill passed."
