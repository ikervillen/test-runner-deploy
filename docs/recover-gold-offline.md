# Recuperación offline de Gold Live

Pega el bloque en PowerShell en el servidor Windows, con el motor Docker operativo. Gold Live y el resto de consumidores del volumen tienen que estar parados. No hace falta Ubuntu, una imagen nueva ni dependencias nuevas.

El contenedor temporal reutiliza la imagen y el Python locales. Si la imagen tiene otra revisión Gold con el mismo lock de dependencias, monta el código fijado desde un ZIP temporal y lo borra al salir. Monta el volumen Gold existente. El espacio temporal interno está limitado a 64 MiB en RAM.

Pon `$Apply = $false` para el diagnóstico en solo lectura. Con `$Apply = $true` el bloque exige 5 GiB libres en C: antes de escribir y vuelve a medir C: al terminar. Repite el mismo bloque para reanudar. Después valida el histórico desde T0 y el simulador antes de devolver el servicio.

Si aparece `HISTORY_DATA_MISSING`, el campo `blocked` identifica la publicación, tabla, versión Delta y ruta ausente. El progreso también indica cuántos resultados se recuperaron mediante las bases acreditadas. Si falta evidencia única, la retirada queda detenida para esa dependencia hasta restaurar los archivos o disponer de una copia verificable. Los bytes liberados dentro de Docker se miden por separado del espacio físico de C:.

El mantenimiento ordinario separa los pines del archivo histórico de la limpieza de los inputs de Gold, la evidencia copiada y los registros técnicos. El cursor Delta conserva por tabla la versión mínima que el archivo puede necesitar y guarda el avance cuando se agota el turno. Las referencias recientes, los lectores y las operaciones activas mantienen sus protecciones. Los Parquet del log Delta y los datos originales de Bronze y Silver quedan fuera de este barrido.

El propietario de Exchange elimina lotes técnicos inalcanzables y compacta los documentos Silver y los descriptores Bronze de más de 24 horas. Los lectores conservan los mismos identificadores, verifican el mismo contenido y pueden leer las copias compactadas. El despliegue posterior debe coordinar Ingesta y Gold antes de permitir la compactación. Tras compactar, cualquier rollback debe usar lectores compatibles con los documentos comprimidos. El CSV original de Bronze permanece intacto.

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $Context = 'desktop-linux'
    $Project = 'fenix-aiala-independent'
    $GoldRevision = '120334a818ba65382b3f5076c9f0cc370f3c9086'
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
            $resolved = (Resolve-Path -LiteralPath $scratch).ProviderPath
            $temp = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([char]'\')
            if ((Split-Path -LiteralPath $resolved) -ne $temp) { throw 'Ruta temporal inesperada.' }
            Remove-Item -LiteralPath $resolved -Recurse -Force
        }
    }
}
```
