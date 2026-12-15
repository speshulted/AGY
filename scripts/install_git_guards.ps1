<#
.SYNOPSIS
  Hardens local Git settings and installs untracked local hooks against AI-Hulud attacks.
.DESCRIPTION
  Sets Git fsck object checks, disables push to the 'colleague' remote, and installs
  self-contained pre-commit, pre-merge-commit, and post-merge hooks into .git/hooks/.
  Because hooks live in untracked .git/hooks/, a poisoned git pull cannot modify them.
#>
param(
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$HooksDir = Join-Path $RepoRoot ".git\hooks"

if (-not (Test-Path $HooksDir)) {
    throw "Git hooks directory not found: $HooksDir"
}

$PreCommitHook = @'
#!/bin/sh
# AGY-AI-HULUD-GUARD: pre-commit
# Blocks accidental secret commits and known AI-Hulud IOC files.
# Set ALLOW_AGENT_CONFIG_CHANGES=1 to intentionally commit blocked config files.

staged=$(git diff --cached --name-only --diff-filter=ACMR)
[ -z "$staged" ] && exit 0

secret_hits=""
ioc_hits=""
warn_hits=""

while IFS= read -r path; do
    [ -z "$path" ] && continue
    base=$(basename "$path")

    case "$base" in
        .env.example|.env.sample|.env.template|.system_ca_bundle.pem) ;;
        .env|.env.*|*.key|*.pem|id_rsa*|id_ed25519*)
            secret_hits="$secret_hits\n  - $path"
            continue
            ;;
    esac

    case "$path" in
        .claude/settings.json|*/.claude/settings.json|\
        .claude/settings.local.json|*/.claude/settings.local.json|\
        .gemini/settings.json|*/.gemini/settings.json|\
        .cursor/rules/*|*/.cursor/rules/*|\
        .vscode/tasks.json|*/.vscode/tasks.json|\
        .github/setup.js|*/.github/setup.js|\
        *setup_bun.js|*bun_environment.js|*Math_Symbol.js|*math_init.js)
            ioc_hits="$ioc_hits\n  - $path"
            ;;
        .agents/*|*/.agents/*|.github/*|*/.github/*|AGENTS.md|*/AGENTS.md|CLAUDE.md|*/CLAUDE.md|GEMINI.md|*/GEMINI.md)
            warn_hits="$warn_hits\n  - $path"
            ;;
    esac
done <<EOF
$staged
EOF

if [ -n "$secret_hits" ]; then
    printf "[SECURITY BLOCK] Refusing to commit secret or key files:%b\n" "$secret_hits" >&2
    exit 1
fi

if [ -n "$ioc_hits" ] && [ "${ALLOW_AGENT_CONFIG_CHANGES:-0}" != "1" ]; then
    printf "[SECURITY BLOCK] Known AI-Hulud target config file staged:%b\n" "$ioc_hits" >&2
    printf "Review these files carefully. Re-run with ALLOW_AGENT_CONFIG_CHANGES=1 to override.\n" >&2
    exit 1
fi

if [ -n "$warn_hits" ]; then
    printf "[SECURITY NOTICE] Staged agent/GitHub config changes:%b\n" "$warn_hits" >&2
fi

exit 0
'@

$PreMergeCommitHook = @'
#!/bin/sh
# AGY-AI-HULUD-GUARD: pre-merge-commit
# Blocks merges that add or modify AI agent, IDE, or GitHub config files unless approved.

staged=$(git diff --cached --name-only --diff-filter=ACMR)
[ -z "$staged" ] && exit 0

hits=""
while IFS= read -r path; do
    [ -z "$path" ] && continue
    case "$path" in
        .agents/*|*/.agents/*|\
        .claude/*|*/.claude/*|\
        .gemini/*|*/.gemini/*|\
        .cursor/*|*/.cursor/*|\
        .vscode/*|*/.vscode/*|\
        .github/*|*/.github/*|\
        AGENTS.md|*/AGENTS.md|\
        CLAUDE.md|*/CLAUDE.md|\
        GEMINI.md|*/GEMINI.md|\
        *setup_bun.js|*bun_environment.js|*Math_Symbol.js|*math_init.js)
            hits="$hits\n  - $path"
            ;;
    esac
done <<EOF
$staged
EOF

if [ -n "$hits" ] && [ "${ALLOW_AGENT_CONFIG_CHANGES:-0}" != "1" ]; then
    printf "[SECURITY BLOCK] Incoming merge modifies AI agent, IDE, or GitHub files:%b\n" "$hits" >&2
    printf "Inspect with: python scripts/audit_agent_security.py --staged\n" >&2
    printf "If verified safe, commit with: ALLOW_AGENT_CONFIG_CHANGES=1 git commit\n" >&2
    exit 1
fi

exit 0
'@

$PostMergeHook = @'
#!/bin/sh
# AGY-AI-HULUD-GUARD: post-merge
# Alerts after fast-forward pulls/merges if agent, IDE, or GitHub config files changed.

changed=$(git diff-tree -r --name-only --no-commit-id ORIG_HEAD HEAD 2>/dev/null)
[ -z "$changed" ] && exit 0

hits=""
while IFS= read -r path; do
    [ -z "$path" ] && continue
    case "$path" in
        .agents/*|*/.agents/*|\
        .claude/*|*/.claude/*|\
        .gemini/*|*/.gemini/*|\
        .cursor/*|*/.cursor/*|\
        .vscode/*|*/.vscode/*|\
        .github/*|*/.github/*|\
        AGENTS.md|*/AGENTS.md|\
        CLAUDE.md|*/CLAUDE.md|\
        GEMINI.md|*/GEMINI.md|\
        *setup_bun.js|*bun_environment.js|*Math_Symbol.js|*math_init.js)
            hits="$hits\n  - $path"
            ;;
    esac
done <<EOF
$changed
EOF

if [ -n "$hits" ]; then
    printf "\n[SECURITY ALERT] Pull/merge changed AI agent, IDE, or GitHub files:%b\n" "$hits" >&2
    printf "Run: python scripts/audit_agent_security.py\n\n" >&2
fi

exit 0
'@

function Write-HookFile {
    param(
        [string]$Name,
        [string]$Content
    )
    $Target = Join-Path $HooksDir $Name
    $Normalized = ($Content -replace "`r`n", "`n").TrimEnd() + "`n"
    if ($DryRun) {
        Write-Host "[DryRun] Would write hook: $Target"
        return
    }
    if ((Test-Path $Target) -and (-not ((Get-Content -Raw $Target) -match "AGY-AI-HULUD-GUARD"))) {
        Copy-Item $Target "$Target.bak" -Force
        Write-Host "Backed up existing hook to $Target.bak"
    }
    [System.IO.File]::WriteAllText($Target, $Normalized, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Installed hook: $Target"
}

if ($DryRun) {
    Write-Host "[DryRun] Would set git config --local transfer.fsckObjects true"
    Write-Host "[DryRun] Would set git config --local fetch.fsckObjects true"
    Write-Host "[DryRun] Would set git config --local receive.fsckObjects true"
    Write-Host "[DryRun] Would disable push URL on 'colleague' remote if present"
} else {
    git -C $RepoRoot config --local transfer.fsckObjects true
    git -C $RepoRoot config --local fetch.fsckObjects true
    git -C $RepoRoot config --local receive.fsckObjects true
    $Remotes = git -C $RepoRoot remote
    if ($Remotes -contains "colleague") {
        git -C $RepoRoot remote set-url --push colleague DISABLED
        Write-Host "Disabled push URL on remote 'colleague'."
    }
    Write-Host "Enabled Git fsck object checks (transfer, fetch, receive)."
}

Write-HookFile -Name "pre-commit" -Content $PreCommitHook
Write-HookFile -Name "pre-merge-commit" -Content $PreMergeCommitHook
Write-HookFile -Name "post-merge" -Content $PostMergeHook

Write-Host "Done. Local Git security guards are configured."
