param([switch]$Preflight)
$ErrorActionPreference = 'Stop'
$revision = 'cdd420b14962c1f865185560262da5a37beae2b1'
$gold = '9dcf1050a89a0b1250182437a2aced48f2f91fe7'
$source = 'sha256:1f793519ce5820cf1fbd0afa5f475af336372082c504edef504cff49cc61ede1'
$frontend = 'sha256:e63944c9fe0ad61e5e5f765c3fb163179546486353cf4881f224429561ff4caf'
$project = 'fenix-aiala-independent'
$tag = "fenix-independent:sha-$revision"
$site = Get-Content -LiteralPath $env:FENIX_SITE -Raw | ConvertFrom-Json
$context = $site.docker_context
if (!$context -or $site.drain_seconds -le 0) { throw 'Site configuration unavailable' }
function Invoke-Engine {
    & docker --context $context @args
    if ($LASTEXITCODE) { throw "Engine failed: $($args[0])" }
}
function Get-Instance($name) {
    $items = @(Invoke-Engine ps -aq --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=$name")
    if ($items.Count -ne 1) { throw "Expected one instance of $name" }
    return @(((Invoke-Engine inspect $items[0]) -join "`n" | ConvertFrom-Json))[0]
}
function Assert-Free($extra) {
    $free = (Get-PSDrive C).Free
    Write-Host "C free bytes $free"
    if ($free -lt (5GB + $extra)) { throw 'Windows reserve would be at risk' }
}
function Get-MountSignature($worker) {
    return (@($worker.Mounts | ForEach-Object { "$($_.Type)|$($_.Name)|$($_.Source)|$($_.Destination)|$($_.RW)" } | Sort-Object) -join ';')
}
function Get-Sha($path) { (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() }
function Invoke-ExistingCompose($name) {
    $file = $files[$name]
    Invoke-Engine compose -p $project -f $file up -d --force-recreate --no-deps --no-build --pull never --timeout $site.drain_seconds $name
}
$workers = @{}
$files = @{}
$services = @('gold-live','ingesta-live','backend')
Assert-Free 3GB
foreach ($name in ($services + 'frontend')) {
    $w = Get-Instance $name
    $workers[$name] = $w
    $file = $w.Config.Labels.'com.docker.compose.project.config_files'
    $files[$name] = $file
    $compose = Get-Content -Raw -LiteralPath $file | ConvertFrom-Json
    $expected = if ($name -eq 'frontend') { $frontend } else { $source }
    $expectedTag = if ($name -eq 'frontend') { "fenix-quality:sha-$revision" } else { $tag }
    if ($compose.name -cne $project -or $compose.services.$name.image -cne $expectedTag -or
        $w.Image -cne $expected -or (Invoke-Engine image inspect $expectedTag --format '{{.Id}}') -cne $expected) {
        throw "$name differs from approved image or Compose"
    }
    if ($name -ne 'frontend') {
        if ($w.Config.Labels.'org.opencontainers.image.revision' -cne $revision -or
            $w.Config.Labels.'es.fenix.ingesta.gold.revision' -cne $gold) { throw "Revision mismatch $name" }
        $epoch = @($w.Config.Env | Where-Object { $_ -clike 'FENIX_LIVE_T0=*' })
        if ($epoch.Count -ne 1 -or ($t0 -and $epoch[0] -cne $t0)) { throw "T0 mismatch $name" }
        $t0 = $epoch[0]
        if ("FENIX_LIVE_T0=$($compose.services.$name.environment.FENIX_LIVE_T0)" -cne $t0) { throw 'T0 differs from Compose' }
        $actual = @($w.Mounts | Where-Object Type -eq volume | ForEach-Object { "$($_.Name)|$($_.Destination)|$($_.RW)" } | Sort-Object)
        $declared = @($compose.services.$name.volumes | Where-Object type -eq volume | ForEach-Object {
            "$($compose.volumes.($_.source).name)|$($_.target)|$(-not $_.read_only)"
        } | Sort-Object)
        if (!$actual.Count -or ($actual -join ';') -cne ($declared -join ';')) { throw "Mount mismatch $name" }
        Invoke-Engine compose -p $project -f $file config --quiet
    }
    Write-Host "$name original image verified $expected"
}
$volume = @($workers['gold-live'].Mounts | Where-Object { $_.Destination -eq '/pipelines/live/gold' -and $_.RW })
if ($volume.Count -ne 1 -or !$volume[0].Name) { throw 'Gold volume not identified' }
$volumeName = $volume[0].Name
if ($Preflight) { return }
$bundle = Join-Path $env:RUNNER_TEMP "fenix-verified-$env:GITHUB_RUN_ID"
$archive = Join-Path $bundle 'recovery.tar.gz'
$proofPath = Join-Path $bundle 'proof.json'
if ((Get-Sha $proofPath) -cne $env:PROOF_SHA) { throw 'Proof mismatch' }
$proof = Get-Content -Raw -LiteralPath $proofPath | ConvertFrom-Json
if ((Get-Sha $archive) -cne $proof.sha -or $proof.tag -cne "fenix-independent:verified-$env:GITHUB_RUN_ID") { throw 'Bundle mismatch' }
Assert-Free (3 * [long]$proof.size)
Invoke-Engine image load -i $archive
$image = @(((Invoke-Engine image inspect $proof.tag) -join "`n" | ConvertFrom-Json))[0]
if ($image.Id -ceq $source -or $image.RootFS.Layers.Count -ne 1 -or $image.RootFS.Layers[0] -cne $proof.layer -or
    $image.Config.Labels.'org.opencontainers.image.revision' -cne $revision -or
    $image.Config.Labels.'es.fenix.ingesta.gold.revision' -cne $gold) { throw 'Unverified recovery image' }
$probe = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'check_recovery_delta.py')
$result = $probe | docker --context $context run --rm -i --pull never --read-only --network none --cap-drop ALL --memory 768m --cpus 1 --pids-limit 128 --tmpfs /tmp:rw,noexec,nosuid,nodev,size=128m,mode=1777 -e "EXPECTED_NATIVE=$($proof.native)" -e "EXPECTED_DEPS=$($proof.dependencies)" --entrypoint python $proof.tag -B -
if ($LASTEXITCODE) { throw 'Dependency integrity or real Delta transaction failed' }
$verified = $result | ConvertFrom-Json
if ($verified.native -cne $proof.native -or $verified.dependencies -cne $proof.dependencies) { throw 'Probe mismatch' }
Write-Host "Verified native library, dependencies and two Delta commits: $result"
Assert-Free 512MB

function Get-Publication {
    $json = Invoke-Engine run --rm --pull never --network none --read-only --cap-drop ALL --mount "type=volume,source=$volumeName,target=/gold,readonly" --entrypoint cat $proof.tag /gold/published/current.json
    $pin = (($json -join "`n") | ConvertFrom-Json).publication_id
    if ($pin -cnotmatch '^[a-f0-9]{64}$') { throw 'Unknown Gold pointer' }
    return $pin
}
foreach ($name in $services) {
    if ((Get-Instance $name).Id -cne $workers[$name].Id) { throw "Concurrent transition $name" }
}
foreach ($name in @('ingesta-live','gold-live')) {
    Invoke-Engine stop --time $site.drain_seconds $workers[$name].Id
    if ((Get-Instance $name).State.Running) { throw "Drain failed $name" }
}
foreach ($id in @(Invoke-Engine ps -q --filter "volume=$volumeName")) {
    $instance = @(((Invoke-Engine inspect $id) -join "`n" | ConvertFrom-Json))[0]
    if (@($instance.Mounts | Where-Object { $_.Name -ceq $volumeName -and $_.RW }).Count) { throw 'Concurrent Gold writer' }
}
$before = Get-Publication
Invoke-Engine run --rm --pull never --network none --read-only --cap-drop ALL --mount "type=volume,source=$volumeName,target=/gold,readonly" --entrypoint python $proof.tag -B -m deployment.gold_cutover /gold
$since = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
Invoke-Engine image tag $proof.tag $tag
foreach ($name in @('backend','ingesta-live','gold-live')) {
    Invoke-ExistingCompose $name
    $worker = Get-Instance $name
    if ($worker.Image -cne $image.Id -or $worker.Config.Env -cnotcontains $t0 -or
        (Get-MountSignature $worker) -cne (Get-MountSignature $workers[$name])) { throw "Unexpected runtime $name" }
}
# Refresh nginx DNS after the backend container replacement, without changing its image.
Invoke-Engine restart $workers['frontend'].Id
$deadline = [DateTimeOffset]::UtcNow.AddMinutes(22)
do {
    Start-Sleep -Seconds 15
    $ready = $true
    foreach ($name in ($services + 'frontend')) {
        $worker = Get-Instance $name
        if (!$worker.State.Running -or $worker.State.OOMKilled -or $worker.RestartCount -gt $workers[$name].RestartCount -or
            ($name -ne 'frontend' -and $worker.RestartCount -gt 0)) { throw "Unexpected stop/restart $name" }
        if ($worker.State.Health.Status -ne 'healthy') { $ready = $false }
    }
    if ($ready) {
        $after = Get-Publication
        if ($after -cne $before) {
            $api = (Invoke-Engine exec $workers['frontend'].Id wget -q -O - -T 10 http://127.0.0.1:8080/api/live/scores) -join ''
            if (($api | ConvertFrom-Json).publication_id -ceq $after) { break }
        }
    }
    if ([DateTimeOffset]::UtcNow -gt $deadline) { throw 'No new Gold publication confirmed by API' }
} while ($true)
foreach ($name in ($services + 'frontend')) {
    $w = Get-Instance $name
    $ErrorActionPreference = 'Continue'
    $lines = docker --context $context logs --since $since --tail 500 $w.Id 2>&1
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -or ($lines -match 'Traceback|SIGSEGV|Segmentation fault|panic:|FileNotFoundError|EvidenceBytesMismatch|"level":\s*"error"')) { throw "Log error $name" }
    Write-Host "$name health=$($w.State.Health.Status) restarts=$($w.RestartCount)"
}
Write-Host "Gold and API publication $before -> $after"
Assert-Free 0
