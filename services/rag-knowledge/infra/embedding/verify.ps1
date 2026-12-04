[CmdletBinding()]
param(
    [string]$BaseUrl = 'http://127.0.0.1:18081',
    [string]$OutputPath
)

$ErrorActionPreference = 'Stop'
$BaseUrl = $BaseUrl.TrimEnd('/')
$texts = @(
    '如何重置知识库账户的密码？',
    '忘记登录密码时，可以通过账户安全页面重设密码。',
    'How can I recover access to my knowledge base account?',
    'Use the account security page to recover access when you cannot sign in.',
    '今天的足球比赛在体育场举行。',
    'The football match takes place at the stadium today.'
)
function Request-Embeddings($Inputs) {
    $body = @{ model = 'bge-m3'; input = $Inputs; encoding_format = 'float' } | ConvertTo-Json -Depth 5
    Invoke-RestMethod -Method Post -Uri "$BaseUrl/v1/embeddings" -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 180
}
function Get-Cosine($A, $B) {
    [double]$dot = 0; [double]$aa = 0; [double]$bb = 0
    for ($i = 0; $i -lt $A.Count; $i++) {
        $dot += $A[$i] * $B[$i]
        $aa += $A[$i] * $A[$i]
        $bb += $B[$i] * $B[$i]
    }
    $dot / [Math]::Sqrt($aa * $bb)
}

Invoke-RestMethod -Uri "$BaseUrl/health" -TimeoutSec 15 | Out-Null
$timer = [System.Diagnostics.Stopwatch]::StartNew()
$response = Request-Embeddings $texts
$timer.Stop()
$data = @($response.data | Sort-Object index)
if ($data.Count -ne $texts.Count) { throw 'Response embedding count does not match input count.' }
foreach ($item in $data) {
    if ($item.embedding.Count -ne 1024) { throw "Expected dim=1024; index=$($item.index), got $($item.embedding.Count)" }
    foreach ($value in $item.embedding) {
        if ([double]::IsNaN($value) -or [double]::IsInfinity($value)) { throw 'Embedding contains a non-finite value.' }
    }
    $norm = [Math]::Sqrt(($item.embedding | ForEach-Object { $_ * $_ } | Measure-Object -Sum).Sum)
    if ([Math]::Abs($norm - 1) -gt 0.001) { throw "Expected normalized embedding; norm=$norm" }
}
$similarities = [ordered]@{
    chinese_related = Get-Cosine $data[0].embedding $data[1].embedding
    chinese_unrelated = Get-Cosine $data[0].embedding $data[4].embedding
    english_related = Get-Cosine $data[2].embedding $data[3].embedding
    english_unrelated = Get-Cosine $data[2].embedding $data[5].embedding
    cross_language_related = Get-Cosine $data[0].embedding $data[2].embedding
    cross_language_unrelated = Get-Cosine $data[0].embedding $data[5].embedding
}
foreach ($pair in @(@('chinese_related', 'chinese_unrelated'), @('english_related', 'english_unrelated'), @('cross_language_related', 'cross_language_unrelated'))) {
    if ($similarities[$pair[0]] -le $similarities[$pair[1]] + 0.1) {
        throw "Semantic similarity margin failed: $($pair[0]) vs $($pair[1])"
    }
}
$repeat = Request-Embeddings @($texts[0])
$repeatCosine = Get-Cosine $data[0].embedding $repeat.data[0].embedding
if ($repeatCosine -lt 0.99999) { throw 'Repeated input is not stable.' }

# More than 512 tokens must fail explicitly, never silently truncate.
$longBody = @{ model = 'bge-m3'; input = ('hello ' * 600) } | ConvertTo-Json
$longResponse = Invoke-WebRequest -Method Post -Uri "$BaseUrl/v1/embeddings" -ContentType 'application/json' -Body $longBody -SkipHttpErrorCheck -TimeoutSec 30
if ($longResponse.StatusCode -notin @(400, 413, 422)) {
    throw "Over-limit input should fail, got HTTP $($longResponse.StatusCode)."
}
if ($longResponse.Content -notmatch '512|tokens|length') { throw 'Over-limit response does not explain the length constraint.' }

$result = [ordered]@{
    verified_at = (Get-Date).ToString('o')
    endpoint = "$BaseUrl/v1/embeddings"
    request_model = 'bge-m3'
    response_model = $response.model
    dimensions = 1024
    inputs = $texts
    similarities = $similarities
    repeat_cosine = $repeatCosine
    batch_elapsed_seconds = [Math]::Round($timer.Elapsed.TotalSeconds, 3)
    usage = $response.usage
    long_input_status = [int]$longResponse.StatusCode
    long_input_error = $longResponse.Content
    first_vector_prefix = @($data[0].embedding | Select-Object -First 8)
    passed = $true
}
$json = $result | ConvertTo-Json -Depth 6
if ($OutputPath) {
    $parent = Split-Path $OutputPath -Parent
    if ($parent -and -not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    Set-Content -LiteralPath $OutputPath -Value $json -Encoding utf8
}
$json
