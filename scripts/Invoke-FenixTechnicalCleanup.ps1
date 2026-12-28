# Reuse only the stopped Live owners' exact image and storage paths.
[CmdletBinding()]
param(
    [string]$Project = 'fenix-aiala-independent',
    [string]$Context = 'desktop-linux',
    [ValidatePattern('^sha256:[a-f0-9]{64}$')][string]$VerifiedImage,
    [ValidateRange(1,2147483647)][int]$Limit = 50000,
    [switch]$Apply
)
$ErrorActionPreference = 'Stop'
function Get-FenixStoppedOwner([string]$Service) {
    $ids = @(docker --context $Context ps -aq --filter "label=com.docker.compose.project=$Project" --filter "label=com.docker.compose.service=$Service")
    if ($LASTEXITCODE -ne 0 -or $ids.Count -ne 1) { throw "Se requiere un solo contenedor $Service" }
    $json = docker --context $Context inspect $ids[0]
    if ($LASTEXITCODE -ne 0) { throw "No se pudo inspeccionar $Service" }
    $owner = @(($json -join "`n") | ConvertFrom-Json)[0]
    if ($owner.State.Status -cne 'exited') { throw "$Service debe estar detenido" }
    return $owner
}

$gold = Get-FenixStoppedOwner 'gold-live'
$intake = Get-FenixStoppedOwner 'ingesta-live'
$null = Get-FenixStoppedOwner 'backend'
if ($gold.Image -cne $intake.Image) { throw 'Imagenes de Live distintas' }
$cmd = @('run','--rm','--pull','never','--network','none','--read-only',
    '--tmpfs','/tmp:rw,nosuid,nodev,size=64m,mode=1777','--entrypoint','python')
foreach ($store in @('gold','exchange','checkpoint')) {
    $owner = if ($store -eq 'gold') { $gold } else { $intake }
    $base = "/pipelines/live/$store"
    $mounts = @($owner.Mounts | Where-Object { $_.Destination -ceq $base -or $_.Destination.StartsWith("$base/") })
    if (@($mounts | Where-Object Destination -ceq $base).Count -ne 1) { throw "Falta $base" }
    foreach ($mount in $mounts) {
        $dest = $mount.Destination
        if (-not $mount.RW -or $mount.Type -cnotin @('bind','volume') -or $dest -match '[,\r\n]') {
            throw "Montaje no compatible en $dest"
        }
        if ($mount.Type -eq 'volume') {
            $source = $mount.Name
            $null = docker --context $Context volume inspect $source
            if ($LASTEXITCODE -ne 0) { throw "Volumen ausente en $dest" }
        } else {
            $source = $mount.Source
            if ($source -cmatch '^/run/desktop/mnt/host/([a-z])/(.+)$') {
                $source = $Matches[1].ToUpperInvariant() + ':/' + $Matches[2]
            }
        }
        if (-not $source -or $source -match '[,\r\n]') { throw "Origen no compatible en $dest" }
        $spec = "type=$($mount.Type),source=$source,target=$dest"
        if (-not $Apply) { $spec += ',readonly' }
        $cmd += @('--mount',$spec)
    }
}
$image = if ($VerifiedImage) { $VerifiedImage } else { $gold.Image }
$cmd += @($image,'-B','-m','app.gold.technical_cleanup','--limit',"$Limit")
if ($Apply) { $cmd += '--apply' }
$lastReport = $null
docker --context $Context @cmd | ForEach-Object {
    Write-Output $_
    if ($VerifiedImage -and $_ -match '^\s*\{') { $lastReport = $_ | ConvertFrom-Json }
}
if ($LASTEXITCODE -ne 0) { throw "Limpieza interrumpida ($LASTEXITCODE)" }
if ($VerifiedImage -and $Apply -and
    ($lastReport.mode -cne 'apply' -or $lastReport.status -cne 'complete')) {
    throw 'La limpieza extraordinaria no ha terminado. Se conserva Live detenido.'
}
