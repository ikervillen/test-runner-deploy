# Recuperación offline de Gold Live

Pega el bloque en PowerShell en el servidor Windows, con el motor Docker operativo. Gold Live y el resto de consumidores del volumen tienen que estar parados. No hace falta Ubuntu, una imagen nueva ni dependencias nuevas.

El contenedor temporal reutiliza la imagen, el Python y el `uv.lock` ya instalados. Si esa imagen ya es la revisión Gold de esta PR, no escribe nada en C:. Si la revisión es otra y el lock coincide, superpone solo el código fijado desde un ZIP temporal y lo borra al salir. El volumen Gold no se copia: se monta en su sitio. `--pull never` y `--rm` evitan capas y contenedores residuales. El scratch del proceso es un tmpfs de 64 MiB en RAM.

Pon `$Apply = $false` para el diagnóstico en solo lectura. Con `$Apply = $true` el bloque exige 5 GiB libres en C: antes de escribir y vuelve a medir C: al terminar. Repite el mismo bloque para reanudar. Después valida el histórico desde T0 y el simulador antes de devolver el servicio.

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $Context = 'desktop-linux'
    $Project = 'fenix-aiala-independent'
    $GoldRevision = 'e781a20e0392b3ac5650c009d936837ecaaebe48'
    $Turns = 24
    $Apply = $true

    function Invoke-Docker {
        & docker --context $Context @args
        if ($LASTEXITCODE -ne 0) { throw "Docker fallo al ejecutar $($args[0])." }
    }
    function Assert-GoldOffline([string]$Volume) {
        if (@(Invoke-Docker ps -q --filter "volume=$Volume").Count -ne 0) {
            throw 'Hay un contenedor activo con acceso al volumen Gold. Deten los escritores y lectores.'
        }
    }

    $owners = @(Invoke-Docker ps -a -q --filter "label=com.docker.compose.project=$Project" `
        --filter 'label=com.docker.compose.service=gold-live')
    if ($owners.Count -ne 1) { throw 'No se ha identificado un unico contenedor Gold Live.' }
    $gold = Invoke-Docker inspect --format '{{json .}}' $owners[0] | ConvertFrom-Json
    if ($gold.State.Status -cne 'exited') { throw 'Gold Live debe estar detenido.' }
    $mount = @($gold.Mounts | Where-Object {
        $_.Type -ceq 'volume' -and $_.RW -eq $true -and $_.Destination -cmatch '/live/gold/?$'
    })
    if ($mount.Count -ne 1 -or $mount[0].Name -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]+$') {
        throw 'No se ha identificado el volumen existente de Gold Live.'
    }
    $volume = $mount[0].Name
    $null = Invoke-Docker volume inspect $volume
    Assert-GoldOffline $volume
    $t0 = @($gold.Config.Env | Where-Object { $_ -clike 'FENIX_LIVE_T0=?*' })
    if ($t0.Count -ne 1 -or $gold.Config.User -cnotmatch '^[1-9][0-9]*:[1-9][0-9]*$') {
        throw 'No se ha podido conservar el T0 o el usuario efectivo de Gold Live.'
    }
    $image = Invoke-Docker image inspect --format '{{json .}}' $gold.Image | ConvertFrom-Json
    $imageRevision = $image.Config.Labels.'es.fenix.ingesta.gold.revision'
    $memory = [long]$gold.HostConfig.Memory
    if ($memory -le 0 -or $memory -gt 4GB) { $memory = 4GB }

    $scratch = $null
    try {
        $runtime = @(
            'run', '--rm', '--name', "$Project-gold-recover", '--pull', 'never',
            '--network', 'none', '--read-only', '--no-healthcheck', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges:true', '--user', $gold.Config.User,
            '--memory', "$memory", '--memory-swap', "$memory", '--cpus', '1', '--pids-limit', '256',
            '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777',
            '--env', $t0[0], '--env', 'TMPDIR=/tmp',
            '--env', 'RAYON_NUM_THREADS=1', '--env', 'TOKIO_WORKER_THREADS=1',
            '--env', 'OPENBLAS_NUM_THREADS=1'
        )
        if ($imageRevision -cne $GoldRevision) {
            if ($imageRevision -cnotmatch '^[0-9a-f]{40}$') { throw 'La imagen Gold carece de revision acreditada.' }
            $api = 'https://api.github.com/repos/ikervillen/test-runner-deploy/contents/uv.lock'
            $installed = Invoke-RestMethod -Uri "${api}?ref=$imageRevision"
            $required = Invoke-RestMethod -Uri "${api}?ref=$GoldRevision"
            if (!$installed.sha -or $installed.sha -cne $required.sha) {
                throw 'Las dependencias de la imagen no coinciden con las del codigo de recuperacion.'
            }
            $scratch = Join-Path ([IO.Path]::GetTempPath()) "fenix-gold-recover-$([guid]::NewGuid())"
            $null = New-Item -ItemType Directory -Path $scratch
            $zip = Join-Path $scratch 'gold.zip'
            Invoke-WebRequest -UseBasicParsing -Uri "https://codeload.github.com/ikervillen/test-runner-deploy/zip/$GoldRevision" -OutFile $zip
            Expand-Archive -LiteralPath $zip -DestinationPath $scratch
            Remove-Item -LiteralPath $zip -Force
            $source = @(Get-ChildItem -LiteralPath $scratch -Directory)
            if ($source.Count -ne 1) { throw 'El ZIP Gold no tiene un unico directorio raiz.' }
            $code = Join-Path $source[0].FullName 'backend/app'
            $config = Join-Path $source[0].FullName 'config'
            if (!(Test-Path -LiteralPath (Join-Path $code 'gold/offline_storage.py') -PathType Leaf)) {
                throw 'El contexto Gold fijado no contiene recover-storage.'
            }
            $runtime += @(
                '--mount', "type=bind,source=$code,target=/opt/quality/backend/app,readonly",
                '--mount', "type=bind,source=$config,target=/opt/quality/config,readonly"
            )
        }
        $goldMount = "type=volume,source=$volume,target=/recovery-gold,volume-nocopy"
        $command = @('--entrypoint', '/opt/venv/bin/python', $image.Id, '-B', '-m',
            'app.gold', 'recover-storage', '--root', '/recovery-gold', '--offline')
        Invoke-Docker @runtime --mount "$goldMount,readonly" @command
        if ($Apply) {
            $free = (Get-PSDrive -Name C -PSProvider FileSystem).Free
            Write-Host "C: $free bytes libres antes de la recuperacion."
            if ($free -lt 5GB) { throw 'La recuperacion requiere al menos 5 GiB libres en C:.' }
            Assert-GoldOffline $volume
            Invoke-Docker @runtime --mount $goldMount @command --apply --turns $Turns
            $free = (Get-PSDrive -Name C -PSProvider FileSystem).Free
            Write-Host "C: $free bytes libres despues de la recuperacion."
            if ($free -lt 5GB) { throw 'C: ha quedado por debajo de la reserva. No repitas la operacion.' }
        }
    } finally {
        if ($scratch -and (Test-Path -LiteralPath $scratch -PathType Container)) {
            Remove-Item -LiteralPath $scratch -Recurse -Force
        }
    }
}
```
