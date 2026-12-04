# Reuse the running API environment in memory. Never echo credentials/config.
$ErrorActionPreference = 'Stop'
$fixtureConfig = docker inspect etl-agent-api-1 | ConvertFrom-Json
$fixtureRoot = (Get-Location).Path
$fixtureArgs = @('run', '--rm', '--network', 'etl-agent_default', '--volumes-from', 'etl-agent-api-1')
foreach ($fixtureEntry in $fixtureConfig.Config.Env) { $fixtureArgs += @('--env', $fixtureEntry) }
$fixtureArgs += @('--env', 'PYTHONPATH=/app:/tests', '--volume', ($fixtureRoot + '/backend/app:/app/app:ro'), '--volume', ($fixtureRoot + '/scripts:/tests:ro'), $fixtureConfig.Config.Image, 'python', '/tests/verify_schedules_http.py')
& docker @fixtureArgs
exit $LASTEXITCODE
