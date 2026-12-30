param(
    [switch]$Preflight,
    [string]$GoldContext = '.quality-context',
    [string]$InstalledGoldContext = '.gold-installed'
)
$ErrorActionPreference = 'Stop'
$RestoredRevision = 'beabec97931250f0b0689920f216ab2ddf58c6bf'
$RestoredGold = '3a116f0a9ec888fb66afd44428865d93475c2f13'
$RecoverGold = 'd3072e7143477b8e8678853c0257dd63504743d8'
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
    if ($free -le $Reserve) { throw 'Insufficient physical C: headroom above 5 GiB.' }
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
        if (@($instance.Mounts | Where-Object { $_.Name -ceq $volume }).Count) {
            throw 'Gold volume still in use'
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

    $extraRead = @()
    $extraWrite = @()
    foreach ($child in $gold.Mounts) {
        if (-not $child.Destination.StartsWith('/pipelines/live/gold/')) { continue }
        $relative = $child.Destination.Substring('/pipelines/live/gold/'.Length)
        if ($child.Type -cne 'bind' -or -not $child.RW -or
            $relative -cnotmatch '^(inputs|published/evidence|checkpoint/auxiliary)(/(data|index(/(tree|ack))?))?\z' -or
            $child.Source -match '[,"\r\n]') { throw "Unsupported recovery mount $relative" }
        $spec = "type=bind,source=$($child.Source),target=/recovery-gold/$relative"
        $extraRead += @('--mount', "$spec,readonly")
        $extraWrite += @('--mount', $spec)
    }
    $dry = (Invoke-Engine @runtime --mount "$goldMount,readonly" @extraRead @command) -join "`n"
    Write-Host $dry
    $preview = $dry | ConvertFrom-Json
    if ($preview.status -cne 'DRY_RUN') { throw "Unexpected dry-run status $($preview.status)" }
    $tableCount = @($preview.tables).Count
    if ($tableCount -notin 6, 36) { throw "Unexpected Gold table count $tableCount" }
    Assert-Free | Out-Null
    $tool = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'live_cutover.py')).ProviderPath
    $equivalence = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'cutover_equivalence.py')).ProviderPath
    $name = "$Project-gold-recover-$env:GITHUB_RUN_ID-$env:GITHUB_RUN_ATTEMPT"
    $runtime[3] = $name
    $arguments = @('--context', $context) + $runtime + $extraWrite + @(
        '--mount', $goldMount, '--mount', "type=bind,source=$tool,target=/cutover.py,readonly",
        '--mount', "type=bind,source=$equivalence,target=/cutover_equivalence.py,readonly",
        '--entrypoint', '/opt/venv/bin/python', $image.Id, '-B', '/cutover.py', '/recovery-gold', '11400'
    )
    $until = [DateTime]::UtcNow.AddMinutes(195)
    $runner = [PowerShell]::Create()
    $finished = $false
    $task = $null
    $lines = [System.Collections.Concurrent.ConcurrentQueue[string]]::new()
    function Receive-MigrationProgress {
        $line = ''
        while ($lines.TryDequeue([ref]$line)) { Write-Host $line }
    }
    try {
        $null = $runner.AddScript({
            param($cli, $outputQueue)
            & docker @cli 2>&1 | ForEach-Object {
                $outputQueue.Enqueue("$_")
                if ("$_" -ceq 'VERIFIED: 6 industrial tables, 0 pending legacy directories') { "$_" }
            }
            [int]$LASTEXITCODE
        }).AddArgument($arguments).AddArgument($lines)
        $wrote = $true
        $task = $runner.BeginInvoke()
        while (!$task.AsyncWaitHandle.WaitOne(500)) {
            Receive-MigrationProgress
            if ([IO.DriveInfo]::new('C').AvailableFreeSpace -le $Reserve -or [DateTime]::UtcNow -ge $until) {
                docker --context $context stop --time $site.drain_seconds $name
                if ($LASTEXITCODE -ne 0) { throw 'Cannot confirm migration stop' }
                if ($task.AsyncWaitHandle.WaitOne(5000)) {
                    foreach ($line in $runner.EndInvoke($task)) { Write-Host $line }
                }
                throw 'Physical disk or time guard reached; resume from durable journals'
            }
        }
        $result = @($runner.EndInvoke($task))
        Receive-MigrationProgress
        if ($runner.HadErrors -or !$result.Count -or $result[-1] -ne 0 -or !($result -match '^VERIFIED: 6 industrial tables, 0 pending legacy directories$')) { throw 'Industrial contract accreditation failed' }
        $finished = $true
    } finally {
        if (!$finished -and $task -and !$task.IsCompleted) {
            docker --context $context stop --time $site.drain_seconds $name
        }
        Receive-MigrationProgress
        $runner.Dispose()
    }
    Assert-Free | Out-Null
} catch {
    if (-not $wrote) {
        foreach ($name in $stopped) {
            try { Invoke-Engine start $workers[$name].Id } catch { Write-Host "Could not restart $name" }
        }
    }
    throw
}
