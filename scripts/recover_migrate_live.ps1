param(
    [switch]$Preflight,
    [string]$GoldContext = '.quality-context',
    [string]$InstalledGoldContext = '.gold-installed'
)
$ErrorActionPreference = 'Stop'
$RestoredRevision = 'beabec97931250f0b0689920f216ab2ddf58c6bf'
$RestoredGold = '3a116f0a9ec888fb66afd44428865d93475c2f13'
$RecoverGold = '9dcf1050a89a0b1250182437a2aced48f2f91fe7'
$TargetRevision = $env:GITHUB_SHA
$Project = 'fenix-aiala-independent'
$Reserve = 5GB
$site = Get-Content -LiteralPath $env:FENIX_SITE -Raw | ConvertFrom-Json
$context = $site.docker_context
if (!$context -or $site.drain_seconds -le 0) { throw 'Site configuration unavailable' }
if ($TargetRevision -and $TargetRevision -cnotmatch '^[a-f0-9]{40}$') {
    throw 'Target revision is not pinned'
}

function Invoke-Engine {
    & docker --context $context @args
    if ($LASTEXITCODE) { throw "Engine failed: $($args[0])" }
}
function Get-Instance([string]$Name) {
    $items = @(Invoke-Engine ps -aq --filter "label=com.docker.compose.project=$Project" --filter "label=com.docker.compose.service=$Name")
    if ($items.Count -ne 1) { throw "Expected one instance of $Name" }
    return @(((Invoke-Engine inspect $items[0]) -join "`n" | ConvertFrom-Json))[0]
}
function Assert-Free {
    $free = [int64](Get-PSDrive -Name C -PSProvider FileSystem -ErrorAction Stop).Free
    Write-Host "C free_bytes=$free"
    if ($free -lt $Reserve) { throw 'Windows C: has less than 5 GiB free.' }
    return $free
}
function Get-LockHash([string]$Root) {
    $lock = Join-Path $Root 'uv.lock'
    if (!(Test-Path -LiteralPath $lock -PathType Leaf)) { throw "Missing uv.lock in $Root" }
    return (Get-FileHash -LiteralPath $lock -Algorithm SHA256).Hash.ToLowerInvariant()
}

$free = Assert-Free
$workers = @{}
$services = @('gold-live', 'ingesta-live', 'backend', 'frontend')
foreach ($name in $services) {
    $worker = Get-Instance $name
    $workers[$name] = $worker
    $file = $worker.Config.Labels.'com.docker.compose.project.config_files'
    if (!$file -or !(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing Compose for $name" }
    $compose = Get-Content -Raw -LiteralPath $file | ConvertFrom-Json
    if ($compose.name -cne $Project) { throw "Compose project mismatch $name" }
    if ($name -ne 'frontend') {
        $revision = $worker.Config.Labels.'org.opencontainers.image.revision'
        $gold = $worker.Config.Labels.'es.fenix.ingesta.gold.revision'
        $restored = ($revision -ceq $RestoredRevision -and $gold -ceq $RestoredGold)
        $current = ($TargetRevision -and $revision -ceq $TargetRevision -and $gold -ceq $RecoverGold)
        if (-not ($restored -or $current)) { throw "Revision mismatch $name" }
        $epoch = @($worker.Config.Env | Where-Object { $_ -clike 'FENIX_LIVE_T0=?*' })
        if ($epoch.Count -ne 1 -or ($t0 -and $epoch[0] -cne $t0)) { throw "T0 mismatch $name" }
        $t0 = $epoch[0]
        if ("FENIX_LIVE_T0=$($compose.services.$name.environment.FENIX_LIVE_T0)" -cne $t0) {
            throw "T0 differs from Compose $name"
        }
        $actual = @($worker.Mounts | Where-Object Type -eq volume | ForEach-Object { "$($_.Name)|$($_.Destination)|$($_.RW)" } | Sort-Object)
        $declared = @($compose.services.$name.volumes | Where-Object type -eq volume | ForEach-Object {
            "$($compose.volumes.($_.source).name)|$($_.target)|$(-not $_.read_only)"
        } | Sort-Object)
        if (!$actual.Count -or ($actual -join ';') -cne ($declared -join ';')) { throw "Mount mismatch $name" }
        Invoke-Engine compose -p $Project -f $file config --quiet
        $imageId = (Invoke-Engine image inspect $worker.Image --format '{{.Id}}') -join ''
        if ($imageId -cne $worker.Image) { throw "Image identity mismatch $name" }
    }
    Write-Host "$name restored_or_target image=$($worker.Image) running=$($worker.State.Running)"
}
$gold = $workers['gold-live']
$mount = @($gold.Mounts | Where-Object {
    $_.Type -ceq 'volume' -and $_.RW -eq $true -and $_.Destination -cmatch '/live/gold/?$'
})
if ($mount.Count -ne 1 -or $mount[0].Name -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]+$') {
    throw 'Gold Live volume not identified'
}
$volume = $mount[0].Name
$null = Invoke-Engine volume inspect $volume
if ($gold.Config.User -cnotmatch '^[1-9][0-9]*:[1-9][0-9]*$') { throw 'Gold Live user is not pinned' }
$image = @(((Invoke-Engine image inspect $gold.Image) -join "`n" | ConvertFrom-Json))[0]
$imageGold = $image.Config.Labels.'es.fenix.ingesta.gold.revision'
if ($imageGold -cne $gold.Config.Labels.'es.fenix.ingesta.gold.revision') {
    throw 'Gold image label differs from the running container'
}
Write-Host "preflight revision=$($gold.Config.Labels.'org.opencontainers.image.revision') gold=$imageGold volume=$volume free=$free"
if ($Preflight) { return }

$recoverRoot = (Resolve-Path -LiteralPath $GoldContext).ProviderPath
$installedRoot = (Resolve-Path -LiteralPath $InstalledGoldContext).ProviderPath
if ((Get-Content -LiteralPath (Join-Path $recoverRoot 'GOLD_REVISION') -Raw).Trim() -cne 'ad88dc3d0bdedfbc4da3de06da74e3801b9b64f7') {
    throw 'Recovery Gold source differs'
}
if (!(Test-Path -LiteralPath (Join-Path $recoverRoot 'backend/app/gold/offline_storage.py') -PathType Leaf)) {
    throw 'Recovery Gold context does not contain recover-storage'
}
if ((Get-LockHash $recoverRoot) -cne (Get-LockHash $installedRoot)) {
    throw 'Gold dependency lock differs from the restored image'
}

$stopped = New-Object System.Collections.Generic.List[string]
$wrote = $false
try {
    foreach ($name in @('backend', 'gold-live', 'ingesta-live')) {
        if ($workers[$name].State.Running) {
            Invoke-Engine stop --time $site.drain_seconds $workers[$name].Id
            $stopped.Add($name)
        }
        if ((Get-Instance $name).State.Running) { throw "Drain failed $name" }
    }
    foreach ($id in @(Invoke-Engine ps -q --filter "volume=$volume")) {
        $instance = @(((Invoke-Engine inspect $id) -join "`n" | ConvertFrom-Json))[0]
        if (@($instance.Mounts | Where-Object { $_.Name -ceq $volume -and $_.RW }).Count) {
            throw 'Gold writer still active'
        }
    }

    $memory = [long]$gold.HostConfig.Memory
    if ($memory -le 0 -or $memory -gt 4GB) { $memory = 4GB }
    $runtime = @(
        'run', '--rm', '--name', "$Project-gold-recover", '--pull', 'never',
        '--network', 'none', '--read-only', '--no-healthcheck', '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges:true', '--user', $gold.Config.User,
        '--memory', "$memory", '--memory-swap', "$memory", '--cpus', '1', '--pids-limit', '256',
        '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777',
        '--env', $t0, '--env', 'TMPDIR=/tmp',
        '--env', 'RAYON_NUM_THREADS=1', '--env', 'TOKIO_WORKER_THREADS=1',
        '--env', 'OPENBLAS_NUM_THREADS=1'
    )
    if ($imageGold -cne $RecoverGold) {
        $runtime += @(
            '--mount', "type=bind,source=$(Join-Path $recoverRoot 'backend/app'),target=/opt/quality/backend/app,readonly",
            '--mount', "type=bind,source=$(Join-Path $recoverRoot 'config'),target=/opt/quality/config,readonly"
        )
    }
    $goldMount = "type=volume,source=$volume,target=/recovery-gold,volume-nocopy"
    $command = @('--entrypoint', '/opt/venv/bin/python', $image.Id, '-B', '-m',
        'app.gold', 'recover-storage', '--root', '/recovery-gold', '--offline')

    $dry = (Invoke-Engine @runtime --mount "$goldMount,readonly" @command) -join "`n"
    Write-Host $dry
    $preview = $dry | ConvertFrom-Json
    if ($preview.status -cne 'DRY_RUN') { throw "Unexpected dry-run status $($preview.status)" }
    $tableCount = @($preview.tables).Count
    if ($tableCount -notin 6, 36) { throw "Unexpected Gold table count $tableCount" }
    if (@($preview.pending).Count) { throw "Pending Gold operations: $($preview.pending -join ',')" }
    Assert-Free | Out-Null

    $wrote = $true
    $terminal = @('MAINTAINED', 'INDEPENDENT')
    $retry = @('PARTIAL', 'VERIFYING', 'IMPORTING_REVISIONS', 'ARCHIVE_CATCHUP')
    $outcome = $null
    for ($round = 1; $round -le 8; $round++) {
        Assert-Free | Out-Null
        $raw = (Invoke-Engine @runtime --mount $goldMount @command --apply --turns 24) -join "`n"
        Write-Host $raw
        $outcome = $raw | ConvertFrom-Json
        if ($outcome.status -in $terminal) { break }
        if ($outcome.status -notin $retry) { throw "Recovery stopped: $($outcome.status)" }
    }
    if ($outcome.status -notin $terminal) { throw "Recovery did not finish: $($outcome.status)" }

    $probe = @'
import json
from pathlib import Path
from app.gold.industrial import INDUSTRIAL, industrial_id, is_industrial
from app.gold.publications import Snapshot
root = Path("/recovery-gold/published")
snap = Snapshot.open(root, require_gold_contract=True, scoped=True)
if not is_industrial(snap.manifest):
    raise SystemExit("Gold publication is not industrial")
names = [ref["name"] for ref in snap.manifest["tables"]]
if set(names) != set(INDUSTRIAL) or len(names) != 6:
    raise SystemExit("Gold publication does not expose the six industrial tables")
if any(not str(ref.get("uri", "")).startswith("tables/industrial/") for ref in snap.manifest["tables"]):
    raise SystemExit("Industrial table URI is outside tables/industrial")
journals = sorted((root / "operations").glob("migrate-*.json"))
if journals:
    journal = json.loads(journals[-1].read_text(encoding="utf-8"))
    if journal.get("kind") == "industrial-migration" and journal.get("state") != "ACKNOWLEDGED":
        raise SystemExit("Industrial migration journal is not acknowledged")
print(json.dumps({
    "status": "INDUSTRIAL",
    "publication_id": snap.publication_id,
    "contract_id": industrial_id(),
    "tables": names,
}, sort_keys=True))
'@
    $proof = ($probe | docker --context $context run --rm -i --pull never --network none --read-only --cap-drop ALL --user $gold.Config.User --mount "$goldMount,readonly" --mount "type=bind,source=$(Join-Path $recoverRoot 'backend/app'),target=/opt/quality/backend/app,readonly" --entrypoint /opt/venv/bin/python $image.Id -B -) -join "`n"
    if ($LASTEXITCODE) { throw 'Industrial contract accreditation failed' }
    Write-Host $proof
    Assert-Free | Out-Null
} catch {
    if (-not $wrote) {
        foreach ($name in $stopped) {
            try { Invoke-Engine start $workers[$name].Id } catch { Write-Host "Could not restart $name" }
        }
    }
    throw
}
