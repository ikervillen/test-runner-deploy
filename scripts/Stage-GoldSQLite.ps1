[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Image,
    [string]$Context = 'desktop-linux',
    [string]$Project = 'fenix-aiala-independent',
    [string]$TargetVolume = 'fenix-gold-native-stage',
    [long]$MaxBytes = 1000000000
)

$ErrorActionPreference = 'Stop'
if ($MaxBytes -lt 128MB) { throw 'El presupuesto de SQLite es inferior a 128 MiB.' }
if ((Get-PSDrive -Name C).Free -lt ($MaxBytes + 128MB)) {
    throw 'C: no tiene el margen necesario para la base compacta y sus temporales.'
}
$filters = @('--filter', "label=com.docker.compose.project=$Project", '--filter', 'label=com.docker.compose.service=gold-live')
$gold = @(docker --context $Context ps -a -q @filters)
if ($LASTEXITCODE -ne 0 -or $gold.Count -ne 1) { throw 'Gold Live no identificado de forma inequívoca.' }
$running = docker --context $Context inspect --format '{{.State.Running}}' $gold[0]
if ($LASTEXITCODE -ne 0 -or $running -ne 'false') { throw 'La copia nativa requiere Gold Live detenido.' }
$environment = @(docker --context $Context inspect --format '{{range .Config.Env}}{{println .}}{{end}}' $gold[0])
if ($LASTEXITCODE -ne 0) { throw 'No se pudo leer el T0 del contenedor detenido.' }
$t0 = @($environment | Where-Object { $_ -match '^FENIX_LIVE_T0=.+' })
if ($t0.Count -ne 1) { throw 'No se pudo identificar un único T0 activo.' }

$sourceMounts = @(docker --context $Context inspect --format '{{range .Mounts}}{{println .Name}}{{end}}' $gold[0])
if ($LASTEXITCODE -ne 0 -or $sourceMounts -contains $TargetVolume) {
    throw 'El volumen de staging debe ser independiente del contenedor original.'
}

$arguments = @(
    'run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
    '--cap-drop', 'ALL', '--memory', '768m', '--cpus', '0.5', '--pids-limit', '64',
    '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m,mode=1777',
    '--env', $t0[0], '--env', 'TMPDIR=/tmp',
    '--env', 'RAYON_NUM_THREADS=1', '--env', 'TOKIO_WORKER_THREADS=1',
    '--env', 'OPENBLAS_NUM_THREADS=1', '--env', 'PYTHONDONTWRITEBYTECODE=1',
    '--volumes-from', "$($gold[0]):ro",
    '--mount', "type=volume,source=$TargetVolume,target=/stage",
    '--entrypoint', 'python', $Image, '-m', 'app.gold.cli', 'stage-native-sqlite',
    '--root', '/pipelines/live/gold/published', '--destination', '/stage', '--max-bytes', "$MaxBytes"
)
docker --context $Context @arguments
if ($LASTEXITCODE -ne 0) { throw 'Copia interrumpida. El mismo comando conserva el progreso confirmado.' }
