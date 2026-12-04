[CmdletBinding()]
param(
    [ValidateSet('up', 'down', 'status', 'logs')]
    [string]$Action = 'up',
    [string]$ModelPath = $env:BGE_MODEL_PATH
)

$ErrorActionPreference = 'Stop'
if (-not $ModelPath) {
    # Share the ignored model copy across the main checkout and all Git worktrees.
    $commonDir = & git -C $PSScriptRoot rev-parse --path-format=absolute --git-common-dir
    if ($LASTEXITCODE -ne 0) { throw 'Cannot find the repository; specify -ModelPath.' }
    $ModelPath = Join-Path (Split-Path $commonDir -Parent) '.local/models/bge-m3'
}
$ModelPath = (Resolve-Path -LiteralPath $ModelPath).Path
foreach ($file in @('config.json', 'tokenizer.json', 'pytorch_model.bin')) {
    if (-not (Test-Path -LiteralPath (Join-Path $ModelPath $file) -PathType Leaf)) {
        throw "Incomplete model copy: missing $file in $ModelPath"
    }
}

$previousModelPath = $env:BGE_MODEL_PATH
try {
    $env:BGE_MODEL_PATH = $ModelPath
    $composeArgs = @('compose', '-f', (Join-Path $PSScriptRoot 'compose.yaml'))
    switch ($Action) {
        'up' { $composeArgs += @('up', '-d', '--wait', '--wait-timeout', '300') }
        'down' { $composeArgs += 'down' }
        'status' { $composeArgs += 'ps' }
        'logs' { $composeArgs += @('logs', '--tail', '100') }
    }
    & docker @composeArgs
    if ($LASTEXITCODE -ne 0) { throw "docker compose $Action failed ($LASTEXITCODE)" }
    if ($Action -eq 'up') {
        Write-Host 'BGE-M3 ready: http://127.0.0.1:18081/v1/embeddings (model=bge-m3, dim=1024, max tokens=512)'
    }
} finally {
    $env:BGE_MODEL_PATH = $previousModelPath
}
