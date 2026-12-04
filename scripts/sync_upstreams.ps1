[CmdletBinding()]
param(
    [string]$EtlUpstream = $env:ETL_UPSTREAM_DIR,
    [string]$EtlRef = "main",
    [string]$RagUpstream = $env:RAG_UPSTREAM_DIR,
    [switch]$IncludeEtlArtifacts
)

$ErrorActionPreference = "Stop"
if (-not $EtlUpstream -or -not $RagUpstream) {
    throw "Please specify -EtlUpstream and -RagUpstream (or set ETL_UPSTREAM_DIR / RAG_UPSTREAM_DIR)."
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ServicesDir = Join-Path $RepoRoot "services"
$EtlTarget = Join-Path $ServicesDir "etl-control-plane"
$RagTarget = Join-Path $ServicesDir "rag-knowledge"
$ManifestPath = Join-Path $ServicesDir "UPSTREAM_MANIFEST.json"

function Assert-DirectoryExists([string]$Path, [string]$Label) {
    if (-not (Test-Path -LiteralPath $Path -PathType Container)) {
        throw "Upstream directory for $Label not found: $Path"
    }
}

function Invoke-GitStrict {
    param(
        [string]$RepoPath,
        [string[]]$GitArgs
    )
    $output = & git -C $RepoPath @GitArgs
    if ($LASTEXITCODE -ne 0) {
        throw "git command failed (exit $LASTEXITCODE): git -C $RepoPath $($GitArgs -join ' ')"
    }
    return $output
}

function Replace-DirectoryAtomic {
    param(
        [string]$StagingPath,
        [string]$TargetPath
    )
    $rollbackPath = $null
    if (Test-Path -LiteralPath $TargetPath) {
        $rollbackPath = $TargetPath + ".prev-" + [System.Guid]::NewGuid().ToString("N")
        Move-Item -LiteralPath $TargetPath -Destination $rollbackPath -Force
    }
    try {
        Move-Item -LiteralPath $StagingPath -Destination $TargetPath -Force
        if ($rollbackPath -and (Test-Path -LiteralPath $rollbackPath)) {
            Remove-Item -LiteralPath $rollbackPath -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    catch {
        if ($rollbackPath -and (Test-Path -LiteralPath $rollbackPath) -and -not (Test-Path -LiteralPath $TargetPath)) {
            Move-Item -LiteralPath $rollbackPath -Destination $TargetPath -Force -ErrorAction SilentlyContinue
        }
        throw
    }
}

Assert-DirectoryExists $EtlUpstream "etl-control-plane"
Assert-DirectoryExists $RagUpstream "rag-knowledge"

New-Item -ItemType Directory -Force -Path $ServicesDir | Out-Null

# ---------------------------------------------------------------------------
# 1. Upstream 1: Managed ETL Control Plane (git archive main, zero intrusion)
# ---------------------------------------------------------------------------
Write-Host "[1/2] Exporting ETL Control Plane ($EtlRef) via git archive..." -ForegroundColor Cyan

$EtlCommit = (Invoke-GitStrict -RepoPath $EtlUpstream -GitArgs @("rev-parse", $EtlRef) | Out-String).Trim()
$EtlShortCommit = (Invoke-GitStrict -RepoPath $EtlUpstream -GitArgs @("rev-parse", "--short", $EtlRef) | Out-String).Trim()
$EtlCommitTime = (Invoke-GitStrict -RepoPath $EtlUpstream -GitArgs @("show", "-s", "--format=%cI", $EtlRef) | Out-String).Trim()

$TempTar = Join-Path ([System.IO.Path]::GetTempPath()) ("etl-archive-" + [System.Guid]::NewGuid().ToString("N") + ".tar")
$EtlStaging = Join-Path $ServicesDir (".etl-staging-" + [System.Guid]::NewGuid().ToString("N"))

$EtlExcluded = @(
    ".git",
    ".env",
    ".env.*",
    "*.env",
    ".runtime",
    ".venv",
    ".worktrees",
    ".scratch",
    ".pnpm-store",
    ".dsh-permission-recovery"
)

try {
    New-Item -ItemType Directory -Force -Path $EtlStaging | Out-Null
    & git -C $EtlUpstream archive --format=tar --output=$TempTar $EtlRef
    if ($LASTEXITCODE -ne 0) {
        throw "git archive failed for ETL upstream ($EtlUpstream @ $EtlRef)"
    }
    & tar -xf $TempTar -C $EtlStaging
    if ($LASTEXITCODE -ne 0) {
        throw "tar extraction failed for ETL upstream"
    }

    if (-not $IncludeEtlArtifacts) {
        $EtlArtifactsDir = Join-Path $EtlStaging "artifacts"
        if (Test-Path -LiteralPath $EtlArtifactsDir) {
            Remove-Item -LiteralPath $EtlArtifactsDir -Recurse -Force
        }
        $EtlExcluded += "artifacts/"
    }

    foreach ($rel in @(".env", ".runtime", ".venv", ".worktrees", ".scratch")) {
        $candidate = Join-Path $EtlStaging $rel
        if (Test-Path -LiteralPath $candidate) {
            Remove-Item -LiteralPath $candidate -Recurse -Force
        }
    }
    Get-ChildItem -LiteralPath $EtlStaging -Recurse -File -Force | Where-Object {
        $_.Name -like ".env.*" -or $_.Name -like "*.env"
    } | Where-Object { $_.Name -ne ".env.example" } | Remove-Item -Force -ErrorAction SilentlyContinue

    Replace-DirectoryAtomic -StagingPath $EtlStaging -TargetPath $EtlTarget
}
finally {
    if (Test-Path -LiteralPath $TempTar) {
        Remove-Item -LiteralPath $TempTar -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $EtlStaging) {
        Remove-Item -LiteralPath $EtlStaging -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$EtlFileCount = (Get-ChildItem -LiteralPath $EtlTarget -Recurse -File).Count
Write-Host "    Exported $EtlFileCount files to services/etl-control-plane (commit $EtlShortCommit)." -ForegroundColor Green

# ---------------------------------------------------------------------------
# 2. Upstream 2: RAG Knowledge Base (filtered working-tree copy preserving
#    local fusion adaptations in app.py, config.py, managed_knowledge, etc.)
# ---------------------------------------------------------------------------
Write-Host "[2/2] Importing RAG Knowledge Base working tree with strict exclusion filter..." -ForegroundColor Cyan

$RagBranch = (Invoke-GitStrict -RepoPath $RagUpstream -GitArgs @("rev-parse", "--abbrev-ref", "HEAD") | Out-String).Trim()
$RagCommit = (Invoke-GitStrict -RepoPath $RagUpstream -GitArgs @("rev-parse", "HEAD") | Out-String).Trim()
$RagShortCommit = (Invoke-GitStrict -RepoPath $RagUpstream -GitArgs @("rev-parse", "--short", "HEAD") | Out-String).Trim()
$RagCommitTime = (Invoke-GitStrict -RepoPath $RagUpstream -GitArgs @("show", "-s", "--format=%cI", "HEAD") | Out-String).Trim()
$RagDirtyLines = @(Invoke-GitStrict -RepoPath $RagUpstream -GitArgs @("status", "--porcelain"))

# Preserve all local fusion adaptation files if re-syncing on top of an adapted copy
$PreservedFiles = @(
    "src\knowledge_platform\app.py",
    "src\knowledge_platform\config.py",
    "src\knowledge_platform\db.py",
    "src\knowledge_platform\knowledge\request_budget.py",
    "src\knowledge_platform\managed_knowledge",
    "src\knowledge_platform\migrations\0020_managed_knowledge.sql",
    "src\knowledge_platform\migrations\0021_managed_knowledge_bm25_lowercase.sql",
    "tests\test_managed_knowledge.py",
    "pyproject.toml",
    "Dockerfile.api",
    "Dockerfile.api.dockerignore",
    "Dockerfile.web",
    ".dockerignore"
)

$BackupRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("rag-adapt-backup-" + [System.Guid]::NewGuid().ToString("N"))
$RagStaging = Join-Path $ServicesDir (".rag-staging-" + [System.Guid]::NewGuid().ToString("N"))
$HasBackup = $false

$RagExcludedDirs = @(
    ".git",
    ".implementation",
    ".local",
    ".permission-recovery",
    ".pytest_cache",
    ".scratch",
    ".venv",
    ".worktrees",
    "knowledge-final-delivery-15-17",
    "node_modules",
    "dist",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    "pgdata",
    "postgres-data"
)

$RagExcludedFiles = @(
    ".env",
    ".env.*",
    "*.env",
    ".env.local",
    ".dsh-write-probe",
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    "*.sqlite",
    "*.sqlite3",
    "*.db",
    "database.env"
)

try {
    if (Test-Path -LiteralPath $RagTarget) {
        foreach ($rel in $PreservedFiles) {
            $src = Join-Path $RagTarget $rel
            if (Test-Path -LiteralPath $src) {
                $HasBackup = $true
                $dst = Join-Path $BackupRoot $rel
                $dstParent = Split-Path -Parent $dst
                New-Item -ItemType Directory -Force -Path $dstParent | Out-Null
                Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force
            }
        }
    }

    New-Item -ItemType Directory -Force -Path $RagStaging | Out-Null
    $RobocopyArgs = @(
        $RagUpstream,
        $RagStaging,
        "/E",
        "/R:1",
        "/W:1",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
        "/NC",
        "/NS",
        "/XD"
    ) + $RagExcludedDirs + @("/XF") + $RagExcludedFiles

    & robocopy @RobocopyArgs | Out-Null
    # Robocopy exit codes 0-7 indicate success; >= 8 indicates failure
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy failed for RAG upstream with exit code $LASTEXITCODE"
    }

    if ($HasBackup) {
        foreach ($rel in $PreservedFiles) {
            $src = Join-Path $BackupRoot $rel
            if (Test-Path -LiteralPath $src) {
                $dst = Join-Path $RagStaging $rel
                $dstParent = Split-Path -Parent $dst
                New-Item -ItemType Directory -Force -Path $dstParent | Out-Null
                Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force
            }
        }
    }

    # Verify critical fusion integration markers survive upstream sync
    $AppPy = Join-Path $RagStaging "src\knowledge_platform\app.py"
    $ConfigPy = Join-Path $RagStaging "src\knowledge_platform\config.py"
    if ((Test-Path -LiteralPath $AppPy) -and (-not (Select-String -LiteralPath $AppPy -Pattern "managed_knowledge_router" -Quiet))) {
        throw "Verification failed: managed_knowledge_router missing from $AppPy after sync"
    }
    if ((Test-Path -LiteralPath $ConfigPy) -and (-not (Select-String -LiteralPath $ConfigPy -Pattern "managed_knowledge_token" -Quiet))) {
        throw "Verification failed: managed_knowledge_token missing from $ConfigPy after sync"
    }

    Replace-DirectoryAtomic -StagingPath $RagStaging -TargetPath $RagTarget
}
finally {
    if (Test-Path -LiteralPath $BackupRoot) {
        Remove-Item -LiteralPath $BackupRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $RagStaging) {
        Remove-Item -LiteralPath $RagStaging -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$RagFileCount = (Get-ChildItem -LiteralPath $RagTarget -Recurse -File).Count
Write-Host "    Copied $RagFileCount files to services/rag-knowledge (branch $RagBranch @ $RagShortCommit, $($RagDirtyLines.Count) working-tree entries preserved)." -ForegroundColor Green

# ---------------------------------------------------------------------------
# 3. Write services/UPSTREAM_MANIFEST.json
# ---------------------------------------------------------------------------
$Manifest = [ordered]@{
    schema_version = "1.0"
    synced_at_utc  = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    note           = "Generated by scripts/sync_upstreams.ps1. Upstream source directories are read-only and never modified."
    upstreams      = [ordered]@{
        "etl-control-plane" = [ordered]@{
            source_module      = "etl-control-plane"
            target_path        = "services/etl-control-plane"
            import_method      = "git archive"
            git_ref            = $EtlRef
            git_commit         = $EtlCommit
            git_commit_short   = $EtlShortCommit
            git_commit_time    = $EtlCommitTime
            file_count         = $EtlFileCount
            excluded_patterns  = $EtlExcluded
            zero_intrusion     = $true
        }
        "rag-knowledge" = [ordered]@{
            source_module               = "rag-knowledge"
            target_path                 = "services/rag-knowledge"
            import_method               = "filtered_working_tree_copy"
            git_branch                  = $RagBranch
            git_commit                  = $RagCommit
            git_commit_short            = $RagShortCommit
            git_commit_time             = $RagCommitTime
            working_tree_entries        = $RagDirtyLines.Count
            file_count                  = $RagFileCount
            excluded_directories        = $RagExcludedDirs
            excluded_file_patterns      = $RagExcludedFiles
            preserves_local_adaptations = $PreservedFiles
        }
    }
}

$ManifestJson = $Manifest | ConvertTo-Json -Depth 6
[System.IO.File]::WriteAllText($ManifestPath, $ManifestJson + "`n", (New-Object System.Text.UTF8Encoding($false)))

Write-Host "[OK] Wrote manifest to services/UPSTREAM_MANIFEST.json" -ForegroundColor Green
