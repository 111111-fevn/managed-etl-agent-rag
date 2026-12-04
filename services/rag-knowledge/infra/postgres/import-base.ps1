# PowerShell 7 / Windows fallback when Docker daemon registry access fails.
param(
  [string] $CacheDirectory = (Join-Path $PSScriptRoot '../../.implementation/postgres-image-cache')
)
$ErrorActionPreference = 'Stop'
$cacheRoot = [System.IO.Path]::GetFullPath($CacheDirectory)
$importRoot = Join-Path $cacheRoot 'postgres-oci'
New-Item -ItemType Directory -Force "$importRoot/blobs/sha256" | Out-Null
$tokenRaw = curl.exe --ssl-revoke-best-effort -fLsS --retry 2 --connect-timeout 15 --max-time 60 'https://public.ecr.aws/token/?scope=repository%3Adocker%2Flibrary%2Fpostgres%3Apull&service=public.ecr.aws'
if ($LASTEXITCODE -ne 0) { throw 'ECR token fetch failed' }
$registryToken = ($tokenRaw | ConvertFrom-Json).token
$imageDigest = '73bedc9eaa0121b92b9b26bb52e5141b3f6f37479c7ef913c0160455763ca80a'
$manifestPath = "$importRoot/blobs/sha256/$imageDigest"
curl.exe --ssl-revoke-best-effort -fLsS --retry 2 --connect-timeout 15 --max-time 60 -H "Authorization: Bearer $registryToken" -H 'Accept: application/vnd.oci.image.manifest.v1+json' "https://public.ecr.aws/v2/docker/library/postgres/manifests/sha256:$imageDigest" -o $manifestPath
if ($LASTEXITCODE -ne 0) { throw 'Manifest fetch failed' }
if ((Get-FileHash $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant() -ne $imageDigest) { throw 'Manifest checksum mismatch' }
$manifest = Get-Content $manifestPath -Raw | ConvertFrom-Json
foreach ($blob in @($manifest.config) + @($manifest.layers)) {
  $blobHex = $blob.digest.Replace('sha256:', '')
  $blobPath = "$importRoot/blobs/sha256/$blobHex"
  $blobValid = (Test-Path $blobPath) -and ((Get-FileHash $blobPath -Algorithm SHA256).Hash.ToLowerInvariant() -eq $blobHex)
  if (!$blobValid) {
    Write-Output "Download blob $blobHex ($($blob.size) bytes)"
    curl.exe --ssl-revoke-best-effort -fLsS --retry 3 --connect-timeout 15 --max-time 300 -H "Authorization: Bearer $registryToken" "https://public.ecr.aws/v2/docker/library/postgres/blobs/sha256:$blobHex" -o $blobPath
    if ($LASTEXITCODE -ne 0) { throw "Blob fetch failed: $blobHex" }
  }
  if ((Get-FileHash $blobPath -Algorithm SHA256).Hash.ToLowerInvariant() -ne $blobHex) { throw "Blob checksum mismatch: $blobHex" }
}
'{"imageLayoutVersion":"1.0.0"}' | Set-Content "$importRoot/oci-layout" -Encoding utf8NoBOM
$index = @{schemaVersion=2; manifests=@(@{mediaType='application/vnd.oci.image.manifest.v1+json'; digest="sha256:$imageDigest"; size=(Get-Item $manifestPath).Length; annotations=@{'org.opencontainers.image.ref.name'='knowledge-platform-postgres-base:17.11-bookworm'}})}
$index | ConvertTo-Json -Depth 6 | Set-Content "$importRoot/index.json" -Encoding utf8NoBOM
$archivePath = Join-Path $cacheRoot 'postgres-base.oci.tar'
tar -cf $archivePath -C $importRoot oci-layout index.json blobs
if ($LASTEXITCODE -ne 0) { throw 'OCI archive creation failed' }
docker load -i $archivePath
if ($LASTEXITCODE -ne 0) { throw 'OCI image import failed' }
# Docker/containerd may preserve an unqualified OCI annotation verbatim.
docker tag "sha256:$imageDigest" docker.io/library/knowledge-platform-postgres-base:17.11-bookworm
if ($LASTEXITCODE -ne 0) { throw 'Imported image tagging failed' }
docker image inspect knowledge-platform-postgres-base:17.11-bookworm --format '{{.Id}} {{.Architecture}} {{.Os}}'
if ($LASTEXITCODE -ne 0) { throw 'Imported base image validation failed' }
