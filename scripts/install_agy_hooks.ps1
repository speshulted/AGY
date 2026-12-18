<#
.SYNOPSIS
  Installs global Antigravity (AGY) integrity guard hooks into %USERPROFILE%\.gemini\config\.
.DESCRIPTION
  Copies agy_guard.py and agy_audit_log.py into %USERPROFILE%\.gemini\config\hooks\,
  creates %USERPROFILE%\.gemini\audit-logs\, and merges the "git-integrity-guard"
  entry into %USERPROFILE%\.gemini\config\hooks.json (backing up any existing file).

  Because these files live outside the workspace, the AGY Terminal Sandbox prevents
  workspace commands from modifying or deleting them.
.EXAMPLE
  pwsh -File scripts/install_agy_hooks.ps1 -DryRun
.EXAMPLE
  pwsh -File scripts/install_agy_hooks.ps1
#>
param(
    [switch]$DryRun,
    [string]$ConfigRoot = (Join-Path $env:USERPROFILE ".gemini\config"),
    [string]$AuditLogDir = (Join-Path $env:USERPROFILE ".gemini\audit-logs")
)

$ErrorActionPreference = "Stop"

$SourceDir = Join-Path $PSScriptRoot "agy_hooks"
$SrcGuard = Join-Path $SourceDir "agy_guard.py"
$SrcAudit = Join-Path $SourceDir "agy_audit_log.py"
$SrcHooksJson = Join-Path $SourceDir "hooks.json"

foreach ($f in @($SrcGuard, $SrcAudit, $SrcHooksJson)) {
    if (-not (Test-Path $f)) {
        throw "Required source file not found: $f"
    }
}

# Verify Python is reachable under cmd /c (how Antigravity executes Windows hooks).
$PyCheck = cmd /c "python --version 2>&1"
if ($LASTEXITCODE -ne 0) {
    throw "Python is not available on PATH under cmd /c. Install Python 3 or add it to PATH."
}
Write-Host "Verified cmd /c Python runtime: $PyCheck"

$HooksSubdir = Join-Path $ConfigRoot "hooks"
$TargetGuard = Join-Path $HooksSubdir "agy_guard.py"
$TargetAudit = Join-Path $HooksSubdir "agy_audit_log.py"
$TargetHooksJson = Join-Path $ConfigRoot "hooks.json"

$TemplateObj = Get-Content -Raw -Path $SrcHooksJson | ConvertFrom-Json
$GuardEntry = $TemplateObj.'git-integrity-guard'

if ($DryRun) {
    Write-Host "[DryRun] Would create directory: $HooksSubdir"
    Write-Host "[DryRun] Would create directory: $AuditLogDir"
    Write-Host "[DryRun] Would copy: $SrcGuard -> $TargetGuard"
    Write-Host "[DryRun] Would copy: $SrcAudit -> $TargetAudit"
    if (Test-Path $TargetHooksJson) {
        Write-Host "[DryRun] Would back up existing $TargetHooksJson to $TargetHooksJson.bak and merge 'git-integrity-guard'"
    } else {
        Write-Host "[DryRun] Would write new $TargetHooksJson"
    }
    exit 0
}

New-Item -ItemType Directory -Path $HooksSubdir -Force | Out-Null
New-Item -ItemType Directory -Path $AuditLogDir -Force | Out-Null

Copy-Item -Path $SrcGuard -Destination $TargetGuard -Force
Copy-Item -Path $SrcAudit -Destination $TargetAudit -Force
Write-Host "Installed hook scripts in: $HooksSubdir"

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

if (Test-Path $TargetHooksJson) {
    Copy-Item -Path $TargetHooksJson -Destination "$TargetHooksJson.bak" -Force
    Write-Host "Backed up existing hooks.json to: $TargetHooksJson.bak"

    $ExistingRaw = Get-Content -Raw -Path $TargetHooksJson
    if ([string]::IsNullOrWhiteSpace($ExistingRaw)) {
        $Merged = [ordered]@{}
    } else {
        $ExistingObj = $ExistingRaw | ConvertFrom-Json
        $Merged = [ordered]@{}
        foreach ($prop in $ExistingObj.PSObject.Properties) {
            $Merged[$prop.Name] = $prop.Value
        }
    }
    $Merged['git-integrity-guard'] = $GuardEntry
    $JsonText = ($Merged | ConvertTo-Json -Depth 10) -replace "`r`n", "`n"
} else {
    $JsonText = (Get-Content -Raw -Path $SrcHooksJson) -replace "`r`n", "`n"
}

[System.IO.File]::WriteAllText($TargetHooksJson, $JsonText.TrimEnd() + "`n", $Utf8NoBom)
Write-Host "Wrote global hooks config: $TargetHooksJson"

# Post-install self-test under cmd /c from ConfigRoot (matching AGY execution context).
Write-Host "Running post-install self-test..."
Push-Location $ConfigRoot
try {
    $TestAllow = '{"toolCall":{"id":"t1","name":"run_command","args":{"CommandLine":"git status"}},"stepIdx":1}'
    $OutAllow = $TestAllow | cmd /c "python hooks/agy_guard.py" | ConvertFrom-Json
    if ($OutAllow.decision -ne "allow") {
        throw "Self-test failed: expected 'allow' for git status, got '$($OutAllow.decision)'"
    }

    $TestBypass = '{"toolCall":{"id":"t2","name":"run_command","args":{"CommandLine":"git commit --no-verify -m test"}},"stepIdx":2}'
    $OutBypass = $TestBypass | cmd /c "python hooks/agy_guard.py" | ConvertFrom-Json
    if ($OutBypass.decision -ne "force_ask") {
        throw "Self-test failed: expected 'force_ask' for --no-verify, got '$($OutBypass.decision)'"
    }
} finally {
    Pop-Location
}

Write-Host "Self-test passed. Restart Antigravity or start a new conversation to activate the global hooks."
