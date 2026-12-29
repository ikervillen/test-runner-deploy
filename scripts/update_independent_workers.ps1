param(
    [Parameter(Mandatory = $true)][string]$Bundle,
    [Parameter(Mandatory = $true)][string]$Image,
    [Parameter(Mandatory = $true)][string]$Revision,
    [Parameter(Mandatory = $true)][string]$GoldRevision,
    [switch]$LiveFlowOnly,
    [switch]$FreshLive,
    [switch]$ApplicationLive,
    [switch]$IncludeIngestion,
    [switch]$CleanupBeforeLive,
    [switch]$RecoverDanta,
    [switch]$CorporateLan,
    [switch]$FrontendOnly,
    [switch]$ApplicationOnly,
    [switch]$GoldOnly,
    [switch]$AuditArCatalog,
    [switch]$IncludeGoldHistory,
    [switch]$IncludeBackend,
    [switch]$GuardWindowsDisk,
    [switch]$VerifyLiveAr,
    [switch]$Immediate
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$profile = Get-Content -LiteralPath (Join-Path $root 'deployment/independent.example.json') -Raw | ConvertFrom-Json
$sitePath = $env:FENIX_SITE
$hasSite = $sitePath -and (Test-Path -LiteralPath $sitePath -PathType Leaf)
if (($ApplicationOnly -or $FrontendOnly) -and -not $hasSite) {
    throw 'FENIX_SITE debe apuntar al JSON de sitio del servidor para actualizar el frontend.'
}
if (-not $hasSite) { $sitePath = Join-Path $root 'deployment/site.example.json' }
$site = Get-Content -LiteralPath $sitePath -Raw | ConvertFrom-Json
$context = if ($hasSite) { $site.docker_context } else { $env:FENIX_DOCKER_CONTEXT }
if (-not $context) { throw 'No se ha configurado el contexto Docker.' }
$project = $profile.project
if ($FreshLive -and -not $LiveFlowOnly) { throw 'FreshLive requiere LiveFlowOnly.' }
if ($IncludeIngestion -and -not $ApplicationLive) { throw 'IncludeIngestion requiere ApplicationLive.' }
if ($RecoverDanta -and (!$ApplicationLive -or !$IncludeIngestion -or $CleanupBeforeLive)) {
    throw 'DANTA requiere Live completo sin limpieza.'
}
if ($CleanupBeforeLive -and -not ($ApplicationLive -and $IncludeIngestion)) {
    throw 'CleanupBeforeLive requiere el despliegue Live completo.'
}
if ($CorporateLan -and -not ($ApplicationLive -or $ApplicationOnly -or $FrontendOnly)) {
    throw 'CorporateLan requiere un despliegue de la aplicación.'
}
if ($FrontendOnly -or $ApplicationOnly) {
    if (($FrontendOnly -and $ApplicationOnly) -or $ApplicationLive -or $LiveFlowOnly -or $GoldOnly -or $IncludeGoldHistory -or $IncludeBackend -or $Immediate) {
        throw 'El despliegue de la aplicación no admite opciones de workers.'
    }
    $services = @('frontend')
    if ($ApplicationOnly) { $services += 'backend' }
} elseif ($ApplicationLive) {
    if ($LiveFlowOnly -or $GoldOnly -or $IncludeGoldHistory -or $IncludeBackend -or $Immediate) {
        throw 'ApplicationLive conserva la generación Live existente.'
    }
    $services = @('gold-live', 'backend')
    if ($IncludeIngestion) { $services += 'ingesta-live' }
} elseif ($LiveFlowOnly) {
    if ($GoldOnly -or $IncludeGoldHistory -or $IncludeBackend -or $Immediate) {
        throw 'LiveFlowOnly configura el flujo completo y detiene History con drenaje.'
    }
    $services = @('gold-live', 'ingesta-live', 'backend')
} elseif ($GoldOnly) {
    $services = @('gold-live')
    if ($IncludeGoldHistory) { $services += 'gold-history' }
    if ($IncludeBackend) { $services += 'backend' }
} else {
    if ($IncludeGoldHistory) { throw 'IncludeGoldHistory requiere GoldOnly.' }
    $services = @('ingesta-live', 'ingesta-history', 'gold-live')
}

function Invoke-Docker {
    & docker --context $context @args
    if ($LASTEXITCODE -ne 0) { throw "Docker falló al ejecutar $($args[0])." }
}

function Assert-WindowsDiskReserve {
    if (!$GuardWindowsDisk) { return }
    $free = (Get-PSDrive -Name C -PSProvider FileSystem -ErrorAction Stop).Free
    Write-Output "Windows C: free_bytes=$free"
    if ($free -le 5GB) { throw 'Windows C: reached the 5 GiB reserve.' }
}

function Get-FrontendBinding($Backend) {
    if (-not $hasSite) { throw 'FENIX_SITE debe apuntar al JSON de sitio del servidor.' }
    $address = if ($CorporateLan) { '192.168.10.37' } else { [string]$site.frontend_bind_address }
    if ([string]::IsNullOrWhiteSpace($address)) {
        throw 'Configura explícitamente frontend_bind_address en el JSON de sitio.'
    }
    if ($address -eq '127.0.0.1') { return "${address}:$($profile.api_port):8080" }
    $ip = $null
    if (-not [Net.IPAddress]::TryParse($address, [ref]$ip) -or
        $ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        $ip.ToString() -cne $address -or $address -eq '0.0.0.0') {
        throw 'frontend_bind_address debe ser una IPv4 específica asignada al servidor.'
    }
    if ($Backend.Config.Env -cnotcontains 'APP_AUTH_MODE=disabled') {
        throw 'El acceso directo por LAN requiere confirmar el modo sin autenticación. El modo proxy requiere su pasarela corporativa.'
    }
    $nic = Get-NetIPAddress -AddressFamily IPv4 -IPAddress $address -ErrorAction Stop
    if ($CorporateLan) {
        # Aiala TCP/8011 is authorized and filtered by the corporate network.
        Write-Host "Fenix LAN: $address TCP/$($profile.api_port), control de acceso corporativo."
        return "${address}:$($profile.api_port):8080"
    }
    $connection = Get-NetConnectionProfile -InterfaceIndex $nic.InterfaceIndex -ErrorAction Stop
    $network = switch ([string]$connection.NetworkCategory) {
        'DomainAuthenticated' { 'Domain' }
        'Private' { 'Private' }
        default { throw 'La interfaz LAN debe usar un perfil de red Domain o Private.' }
    }
    $subnet = [string]$site.frontend_remote_subnet
    if ($subnet -notmatch '^(\d{1,3}\.){3}\d{1,3}/(\d{1,2})$' -or [int]$Matches[2] -notin (8..32)) {
        throw 'Configura frontend_remote_subnet con el CIDR IPv4 autorizado.'
    }
    $prefix = [int]$Matches[2]
    $networkAddress = $subnet.Split('/')[0]
    $mask = (0..3 | ForEach-Object {
        $bits = [Math]::Min(8, [Math]::Max(0, $prefix - (8 * $_)))
        [int](256 - [Math]::Pow(2, 8 - $bits))
    }) -join '.'
    $firewall = Get-NetFirewallProfile -PolicyStore ActiveStore -Name $network
    $rule = Get-NetFirewallRule -PolicyStore ActiveStore -Name 'Fenix-Frontend-LAN-8011'
    $ports = Get-NetFirewallPortFilter -AssociatedNetFirewallRule $rule
    $addresses = Get-NetFirewallAddressFilter -AssociatedNetFirewallRule $rule
    if ($firewall.Enabled -ne 'True' -or $firewall.DefaultInboundAction -eq 'Allow' -or
        $rule.Enabled -ne 'True' -or $rule.Direction -ne 'Inbound' -or $rule.Action -ne 'Allow' -or
        "$($rule.Profile)" -cne $network -or $ports.Protocol -notin @('TCP','6') -or
        ($ports.LocalPort -join ',') -ne [string]$profile.api_port -or
        ($addresses.LocalAddress -join ',') -ne $address -or
        ($addresses.RemoteAddress -join ',') -notin @($subnet, "$networkAddress/$mask")) {
        throw 'El firewall efectivo no acredita el puerto, la interfaz y la subred autorizados para Fenix.'
    }
    return "${address}:$($profile.api_port):8080"
}

function Get-Worker([string]$Service, [switch]$AllowStopped, [switch]$AllowMissing) {
    $filters = @('--filter', "label=com.docker.compose.project=$project",
        '--filter', "label=com.docker.compose.service=$Service", '--format', '{{.ID}}')
    $ids = @(Invoke-Docker ps @filters)
    if ($ids.Count -gt 1) {
        throw "Hay $($ids.Count) contenedores en ejecucion para ${Service}: $($ids -join ', ')."
    }
    if ($AllowStopped -and $ids.Count -eq 0) {
        $ids = @(Invoke-Docker ps --all @filters)
        if ($ids.Count -gt 1) {
            # A failed Compose recreation may keep an old container under a prefixed name.
            $expectedName = "$project-$Service-1"
            $canonical = @(Invoke-Docker ps --all --filter "name=^/$expectedName$" @filters)
            if ($canonical.Count -eq 1) { $ids = $canonical }
        }
    }
    if ($AllowMissing -and $ids.Count -eq 0) { return $null }
    if ($ids.Count -ne 1) {
        throw "Se esperaba un contenedor identificable para ${Service}. Encontrados: $($ids.Count) [$($ids -join ', ')]."
    }
    $items = ((Invoke-Docker inspect $ids[0]) -join "`n") | ConvertFrom-Json
    return @($items)[0]
}


function Get-GoldVolumeWriters([string]$Volume) {
    $ids = @(Invoke-Docker ps --filter "volume=$Volume" --format '{{.ID}}')
    foreach ($id in $ids) {
        $items = ((Invoke-Docker inspect $id) -join "`n") | ConvertFrom-Json
        $container = @($items)[0]
        if (@($container.Mounts | Where-Object {
            $_.Type -ceq 'volume' -and $_.Name -ceq $Volume -and $_.RW -eq $true
        }).Count) {
            $container
        }
    }
}

function Assert-GoldVolumeIdle([string]$Volume) {
    $writers = @(Get-GoldVolumeWriters $Volume)
    if ($writers.Count) {
        throw "El volumen Gold $Volume sigue montado en escritura por $($writers.Name -join ', ')."
    }
}

function Test-FenixTechnicalTarget([string]$Target) {
    return $Target -cmatch '^(/pipelines/live/exchange(/(lots|silver|bronze|lot-reviews)(/[a-zA-Z0-9_-]+)*)?|(/pipelines/live)?/gold/(inputs|published/evidence|checkpoint/auxiliary)(/(data|index(/(tree|ack))?))?)\z'
}

function Copy-FenixTechnicalBinds($Worker, $Definition, [string]$Service) {
    # Carry only exact Docker Desktop binds already mounted by this service.
    $actual = @(Get-BackendMounts $Worker | Where-Object {
        $_.type -ceq 'bind' -and (Test-FenixTechnicalTarget $_.target)
    })
    foreach ($declared in $Definition.volumes) {
        if ($declared.type -ceq 'bind' -and (Test-FenixTechnicalTarget $declared.target) -and
            $declared.target -cnotin $actual.target) {
            throw "Montaje sin acreditar en $Service $($declared.target)"
        }
    }
    foreach ($item in $actual) {
        $target = $item.target
        $exchange = $target.StartsWith('/pipelines/live/exchange')
        $owner = if ($exchange) { 'ingesta-live' } else { 'gold-live' }
        if (($exchange -and $Service -cnotin @('ingesta-live','gold-live')) -or
            (-not $exchange -and $Service -cnotin @('backend','gold-live')) -or
            $item.writable -ne ($Service -ceq $owner)) {
            throw "Permisos de montaje incorrectos en $Service $target"
        }
        if ($item.identity -cnotmatch '^/run/desktop/mnt/host/([a-z])/(.+)$') {
            throw "Origen NTFS no reconocido en $target"
        }
        $source = $Matches[1].ToUpperInvariant() + ':/' + $Matches[2]
        if ($source -match '(^|/)\.\.?(/|$)|[\x00-\x1f$]') { throw "Ruta insegura en $target" }
        $prior = @($Definition.volumes | Where-Object target -ceq $target)
        if ($prior.Count -gt 1) { throw "Montaje ambiguo en $target" }
        if ($prior.Count -eq 1 -and $prior[0].type -ceq 'bind') {
            $saved = Get-BackendMounts ([pscustomobject]@{ Mounts=@([pscustomobject]@{
                Type='bind'; Source=$prior[0].source; Destination=$target; RW=(-not $prior[0].read_only)
            }) })
            if ($saved.identity -cne $item.identity -or $saved.writable -ne $item.writable) {
                throw "El bind activo difiere del Compose en $target"
            }
            $binding = $prior[0]
        } else {
            if ($prior.Count -and ($target -cne '/pipelines/live/exchange' -or
                $prior[0].source -cne 'live-exchange')) { throw "Colision de montaje en $target" }
            $binding = [pscustomobject]@{type='bind';source=$source;target=$target;read_only=(-not $item.writable)}
            $Definition.volumes = @($Definition.volumes | Where-Object target -cne $target) + @($binding)
        }
        if (-not $binding.bind) {
            $binding | Add-Member -NotePropertyName bind -NotePropertyValue ([pscustomobject]@{}) -Force
        }
        $binding.bind | Add-Member -NotePropertyName create_host_path -NotePropertyValue $false -Force
    }
}

function Assert-FenixTechnicalBinds($Before, $After) {
    $expected = @(Get-BackendMounts $Before | Where-Object { Test-FenixTechnicalTarget $_.target })
    $actual = @(Get-BackendMounts $After | Where-Object { Test-FenixTechnicalTarget $_.target })
    if ((ConvertTo-Json -InputObject $expected -Compress) -cne (ConvertTo-Json -InputObject $actual -Compress)) {
        throw 'El despliegue cambio las rutas o permisos del almacenamiento tecnico.'
    }
}

function Get-BackendMounts($Backend) {
    foreach ($mount in $Backend.Mounts | Sort-Object Destination) {
        # A named volume's Docker identity is Name. Source is a daemon/driver path.
        $identity = if ($mount.Type -ceq 'volume') { $mount.Name } else { $mount.Source }
        if ($mount.Type -ceq 'bind') {
            # Docker Desktop can report the same Windows bind in either namespace.
            if ($identity -cmatch '^([A-Za-z]):[/\\](.*)\z') {
                $identity = '/run/desktop/mnt/host/{0}/{1}' -f $Matches[1].ToLowerInvariant(), $Matches[2].Replace('\', '/')
            } elseif ($identity -cmatch '^/run/desktop/mnt/host/([A-Za-z])/(.*)\z') {
                $identity = '/run/desktop/mnt/host/{0}/{1}' -f $Matches[1].ToLowerInvariant(), $Matches[2]
            }
        }
        [pscustomobject]@{
            type = $mount.Type
            identity = $identity
            target = $mount.Destination
            writable = $mount.RW
        }
    }
}

function Assert-ApplicationBackend($Before, $After, [string]$ImageId) {
    $expectedT0 = @($Before.Config.Env | Where-Object { $_ -clike 'FENIX_LIVE_T0=*' })
    $actualT0 = @($After.Config.Env | Where-Object { $_ -clike 'FENIX_LIVE_T0=*' })
    $expectedMounts = @(Get-BackendMounts $Before)
    $actualMounts = @(Get-BackendMounts $After)
    $expectedJson = ConvertTo-Json -InputObject $expectedMounts -Compress
    $actualJson = ConvertTo-Json -InputObject $actualMounts -Compress
    if ($After.Image -cne $ImageId -or $expectedT0.Count -ne 1 -or $actualT0.Count -ne 1 -or
        $actualT0[0] -cne $expectedT0[0] -or $expectedJson -cne $actualJson -or
        $After.Config.Env -cnotcontains 'APP_GOLD_HISTORY_ENABLED=false') {
        Write-Warning "Backend image expected=$ImageId actual=$($After.Image)"
        Write-Warning "Backend T0 expected=[$($expectedT0 -join ', ')] actual=[$($actualT0 -join ', ')]"
        Write-Warning "Backend mounts expected=$expectedJson actual=$actualJson"
        Write-Warning "Backend mount paths expected=[$($Before.Mounts.Source -join ', ')] actual=[$($After.Mounts.Source -join ', ')]"
        Write-Warning "Backend History disabled=$($After.Config.Env -ccontains 'APP_GOLD_HISTORY_ENABLED=false')"
        throw 'El backend actualizado difiere de la imagen, T0, montajes o modo Live aprobados.'
    }
}

function Find-SavedCompose {
    $directory = Join-Path $env:LOCALAPPDATA 'FenixIngesta/independent'
    if (-not (Test-Path -LiteralPath $directory -PathType Container)) {
        throw "No existe el directorio de Compose guardados: $directory"
    }
    $files = @(Get-ChildItem -LiteralPath $directory -Directory |
        Where-Object { $_.Name -cmatch '^[0-9a-f]{7,40}$' } |
        ForEach-Object { Get-ChildItem -LiteralPath $_.FullName -Filter 'compose*.json' -File } |
        Where-Object { $_.Name -cmatch '^compose(?:\.[0-9a-f]{7,40})?\.json$' } |
        Sort-Object LastWriteTimeUtc, FullName -Descending)
    foreach ($file in $files) {
        try { $saved = Get-Content -LiteralPath $file.FullName -Raw | ConvertFrom-Json }
        catch { continue }
        if ($saved.name -cne $project -or
            @($services | Where-Object { -not $saved.services.$_ }).Count -or
            -not $saved.services.'ingesta-history' -or -not $saved.services.'gold-history') {
            continue
        }
        $bind = @($saved.services.'ingesta-live'.volumes | Where-Object {
            $_.type -eq 'bind' -and $_.target -ceq $profile.input_target -and $_.read_only
        })
        if ($bind.Count -ne 1 -or
            $bind[0].source.Replace('\', '/').TrimEnd('/') -ine $site.input_bind.Replace('\', '/').TrimEnd('/')) {
            continue
        }
        $config = @($saved.services.'ingesta-live'.volumes | Where-Object {
            $_.type -eq 'bind' -and $_.target -ceq $profile.configuration_target -and $_.read_only
        })
        if ($config.Count -ne 1 -or
            -not (Test-Path -LiteralPath (Join-Path $config[0].source $profile.pipelines_file) -PathType Leaf)) {
            continue
        }
        return $file.FullName
    }
    throw "No hay un Compose guardado del proyecto $project con el origen Fenix autorizado."
}

if ($Revision -cnotmatch '^[a-f0-9]{40}$' -or $GoldRevision -cnotmatch '^[a-f0-9]{40}$' -or
    $Image -cnotmatch '^ghcr\.io/ikervillen/test-runner-deploy@sha256:[a-f0-9]{64}$') {
    throw 'La imagen y ambas revisiones deben estar fijadas.'
}
if ($AuditArCatalog -and (-not $GoldOnly -or $IncludeGoldHistory -or $Immediate)) {
    throw 'AuditArCatalog requiere actualizar exclusivamente Gold Live.'
}
if ($Immediate -and -not $GoldOnly) { throw 'El reemplazo inmediato queda limitado a los workers Gold.' }
if ($IncludeBackend -and (-not $GoldOnly -or -not $IncludeGoldHistory -or -not $Immediate)) {
    throw 'IncludeBackend requiere actualizar inmediatamente ambos workers Gold.'
}
$workers = @{}
foreach ($service in $services) {
    $workers[$service] = Get-Worker $service -AllowStopped:($LiveFlowOnly -or $ApplicationLive) `
        -AllowMissing:$LiveFlowOnly
}
$activeFile = $null
foreach ($service in $services) {
    $candidateFile = $workers[$service].Config.Labels.'com.docker.compose.project.config_files'
    if ($candidateFile -and (Test-Path -LiteralPath $candidateFile -PathType Leaf)) {
        $activeFile = $candidateFile
        break
    }
}
if (-not $activeFile -and $LiveFlowOnly) { $activeFile = Find-SavedCompose }
if (-not $activeFile -or -not (Test-Path -LiteralPath $activeFile -PathType Leaf)) {
    throw "No se encuentra el Compose activo de $($services[0])."
}
$compose = Get-Content -LiteralPath $activeFile -Raw | ConvertFrom-Json
if ($compose.name -cne $project) { throw 'El Compose activo pertenece a otro proyecto.' }
Write-Output "Compose base: $activeFile"
$previousServices = @{}
$tag = "fenix-independent:sha-$Revision"
if ($FreshLive -and @($services | Where-Object { -not $workers[$_] }).Count) {
    throw 'La generación limpia requiere un Compose anterior verificable para rollback.'
}
$initializeGold = $false
$initializer = $null
if ($LiveFlowOnly) {
    $present = @(Invoke-Docker volume ls --format '{{.Name}}')
    $goldName = $compose.volumes.'live-gold'.name
    if (-not $goldName) { throw 'Falta definir el volumen Gold Live.' }
    if ($goldName -cnotin $present) {
        if ($goldName -cne $profile.volumes.live.gold) {
            throw "No se puede inicializar un volumen Gold Live distinto del perfil: $goldName."
        }
        $initializer = $compose.services.initialize
        $goldMount = @($initializer.volumes | Where-Object {
            $_.type -eq 'volume' -and $_.source -ceq 'live-gold' -and -not $_.read_only
        })
        if ($goldMount.Count -ne 1 -or -not $goldMount[0].target) {
            throw 'El Compose no define la inicializacion de Gold Live.'
        }
        $initializeGold = $true
    }
    $historyGold = $compose.volumes.'history-gold'.name
    if ($historyGold -and $historyGold -cnotin $present) {
        # Live supports starting without a published historical reference.
        foreach ($service in $services) {
            $compose.services.$service.volumes = @($compose.services.$service.volumes |
                Where-Object { $_.type -ne 'volume' -or $_.source -cne 'history-gold' })
        }
    }
}
foreach ($service in $services) {
    if ($FrontendOnly -or $ApplicationOnly) { break }
    $definition = $compose.services.$service
    if (-not $definition) { throw "El Compose activo no contiene $service." }
    $namedMounts = @($definition.volumes | Where-Object { $_.type -eq 'volume' })
    $expected = @($namedMounts | ForEach-Object {
        "$($compose.volumes.($_.source).name):$($_.target)"
    } | Sort-Object)
    if (-not $workers[$service]) {
        if (-not $expected.Count) { throw "El Compose no acredita los volúmenes de $service." }
        foreach ($mount in $namedMounts) {
            if ($initializeGold -and $mount.source -ceq 'live-gold') { continue }
            $volume = $compose.volumes.($mount.source).name
            if (-not $volume) { throw "Falta definir el volumen $($mount.source)." }
            $labels = ((Invoke-Docker volume inspect $volume --format '{{json .Labels}}') -join '') | ConvertFrom-Json
            if ($labels.'com.docker.compose.project' -cne $project -or
                $labels.'com.docker.compose.volume' -cne $mount.source) {
                throw "El volumen $volume no pertenece a $project/$($mount.source)."
            }
        }
        $definition.image = $tag
        continue
    }
    $serviceFile = $workers[$service].Config.Labels.'com.docker.compose.project.config_files'
    $ownCompose = Get-Content -LiteralPath $serviceFile -Raw | ConvertFrom-Json
    $ownId = (Invoke-Docker image inspect $ownCompose.services.$service.image --format '{{.Id}}') -join ''
    if ($ownCompose.name -cne $project -or $ownId -cne $workers[$service].Image) {
        throw "La imagen actual de $service difiere de su Compose."
    }
    if ($ApplicationLive) {
        $previousServices[$service] = @{ compose = $serviceFile; image = $ownId }
        $definition = $ownCompose.services.$service
        $compose.services.PSObject.Properties[$service].Value = $definition
        Copy-FenixTechnicalBinds $workers[$service] $definition $service
        $expected = @($definition.volumes | Where-Object type -eq 'volume' | ForEach-Object {
            $volume = $ownCompose.volumes.($_.source).name
            if ($volume -cne $compose.volumes.($_.source).name) {
                throw "El Compose de $service pertenece a otra generación."
            }
            "${volume}:$($_.target)"
        } | Sort-Object)
    }
    if (-not $ApplicationLive -and $service -in @('gold-live','backend','ingesta-live')) {
        Copy-FenixTechnicalBinds $workers[$service] $definition $service
        $expected = @($definition.volumes | Where-Object type -eq 'volume' | ForEach-Object {
            "$($compose.volumes.($_.source).name):$($_.target)"
        } | Sort-Object)
    }
    $mounted = @($workers[$service].Mounts | Where-Object { $_.Type -eq 'volume' } | ForEach-Object {
        "$($_.Name):$($_.Destination)"
    } | Sort-Object)
    if (-not $expected.Count -or ($expected -join "`n") -cne ($mounted -join "`n")) {
        throw "Los volúmenes de $service difieren del Compose activo."
    }
    $definition.image = $tag
}

$archive = Join-Path $Bundle 'image.tar.gz'
$proof = Get-Content -LiteralPath (Join-Path $Bundle 'image.json') -Raw | ConvertFrom-Json
if ($proof.registry_ref -cne $Image -or $proof.local_tag -cne $tag -or
    $proof.image_id -cnotmatch '^sha256:[a-f0-9]{64}$' -or
    $proof.archive_sha256 -cnotmatch '^[a-f0-9]{64}$' -or
    (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() -cne $proof.archive_sha256) {
    throw 'El artefacto de imagen no coincide con su comprobante.'
}
Assert-WindowsDiskReserve
Invoke-Docker image load --input $archive
Assert-WindowsDiskReserve
$loaded = @(((Invoke-Docker image inspect $tag) -join "`n") | ConvertFrom-Json)[0]
if ($loaded.Id -cne $proof.image_id -or
    $loaded.Config.Labels.'org.opencontainers.image.revision' -cne $Revision -or
    $loaded.Config.Labels.'es.fenix.ingesta.gold.revision' -cne $GoldRevision) {
    throw 'Docker ha cargado una imagen distinta de la revisión aprobada.'
}

if ($FrontendOnly -or $ApplicationOnly) {
    $frontend = $compose.services.frontend
    if (-not $frontend.image -or -not $compose.services.backend) {
        throw 'Falta el frontend o el backend en el Compose activo.'
    }
    $oldId = (Invoke-Docker image inspect $frontend.image --format '{{.Id}}') -join ''
    if ($workers.frontend.Image -cne $oldId) {
        throw 'La imagen del frontend activo difiere de su Compose.'
    }
    $frontendTag = "fenix-quality:sha-$Revision"
    $frontendId = (Invoke-Docker image inspect $frontendTag --format '{{.Id}}') -join ''
    if ($frontendId -cne $proof.frontend_id -or $frontendId -cnotmatch '^sha256:[a-f0-9]{64}$') {
        throw 'La imagen del frontend no coincide con el artefacto aprobado.'
    }
    $frontend.image = $frontendTag
    $frontend.ports = @(Get-FrontendBinding (Get-Worker 'backend'))
    $rollbackBackend = $null
    if ($ApplicationOnly) {
        $oldBackend = $workers.backend
        $rollbackBackend = $oldBackend.Config.Labels.'com.docker.compose.project.config_files'
        $oldCompose = Get-Content -LiteralPath $rollbackBackend -Raw | ConvertFrom-Json
        $backend = $oldCompose.services.backend
        Copy-FenixTechnicalBinds $oldBackend $backend backend
        $oldBackendImage = (Invoke-Docker image inspect $backend.image --format '{{.Id}}') -join ''
        if ($oldCompose.name -cne $project -or $oldBackend.Image -cne $oldBackendImage -or
            $backend.PSObject.Properties['ports'] -or
            $oldBackend.Config.Env -cnotcontains 'APP_GOLD_HISTORY_ENABLED=false') {
            throw 'La configuración efectiva del backend no coincide con la aplicación Live.'
        }
        $t0 = @($oldBackend.Config.Env | Where-Object { $_ -clike 'FENIX_LIVE_T0=*' })
        if ($t0.Count -ne 1 -or @($oldBackend.Mounts | Where-Object RW).Count) {
            throw 'El backend debe conservar T0 y los montajes de solo lectura.'
        }
        foreach ($mount in @($backend.volumes | Where-Object Type -ceq 'volume')) {
            $source = $mount.source
            $name = $oldCompose.volumes.$source.name
            $runtimeMount = @($oldBackend.Mounts | Where-Object {
                $_.Type -ceq 'volume' -and $_.Destination -ceq $mount.target
            })
            if (-not $name -or $runtimeMount.Count -ne 1 -or $runtimeMount[0].Name -cne $name -or
                $compose.volumes.$source.name -cne $name) {
                throw "Volumen backend $source en $($mount.target): esperado=$name, activo=$($runtimeMount.Name), candidato=$($compose.volumes.$source.name)."
            }
        }
        $backend.image = $tag
        $backend | Add-Member -NotePropertyName cpu_shares -NotePropertyValue 256 -Force
        $compose.services.backend = $backend
    }
    $candidate = Join-Path (Split-Path -Parent $activeFile) "compose.$($Revision.Substring(0, 12)).json"
    [IO.File]::WriteAllText($candidate, ($compose | ConvertTo-Json -Depth 40), [Text.UTF8Encoding]::new($false))
    Invoke-Docker compose -p $project -f $candidate config --quiet
    $frontendAttempted = $false
    try {
        if ($ApplicationOnly) {
            Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
                --wait --wait-timeout 90 backend
            Assert-ApplicationBackend $oldBackend (Get-Worker 'backend') $proof.image_id
        }
        $frontendAttempted = $true
        Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
            --wait --wait-timeout 90 frontend
        if ((Get-Worker 'frontend').Image -cne $frontendId) {
            throw 'La imagen frontend activa difiere.'
        }
    } catch {
        if ($ApplicationOnly) {
            Invoke-Docker compose -p $project -f $rollbackBackend up -d --no-deps --no-build --pull never `
                --wait --wait-timeout 90 backend
        }
        if ($frontendAttempted) {
            Invoke-Docker compose -p $project -f $activeFile up -d --no-deps --no-build --pull never --force-recreate frontend
        }
        throw
    }
    Write-Output "Frontend activo: $frontendTag | puerto: $($frontend.ports[0]) | rollback: $activeFile"
    if ($rollbackBackend) { Write-Output "Rollback backend: $rollbackBackend" }
    return
}

if ($LiveFlowOnly) {
    $hostInfo = ((Invoke-Docker info --format '{{json .}}') -join '') | ConvertFrom-Json
    $t0 = $null
    if ($FreshLive) {
        $zone = [TimeZoneInfo]::FindSystemTimeZoneById('Romance Standard Time')
        $clock = [TimeZoneInfo]::ConvertTime([DateTimeOffset]::UtcNow, $zone).DateTime
        $t0 = $clock.Date.AddMinutes(([math]::Floor($clock.TimeOfDay.TotalMinutes / 10) + 1) * 10).ToString('yyyy-MM-ddTHH:mm:ss')
    }
    $payload = @{ compose = $compose; host = $hostInfo; start = $t0; revision = $Revision } | ConvertTo-Json -Depth 40 -Compress
    $transform = @'
import json, sys
from pathlib import Path
from deployment.independent import configure_fresh_live, configure_live_only, read, validate_host

# Windows PowerShell can send a UTF-8 BOM to a native process.
data = json.load(sys.stdin.buffer)
profile = read(Path('/opt/app/deployment/independent.example.json'))
validate_host(profile, data['host'])
compose = configure_live_only(data['compose'], profile)
if data['start']:
    compose = configure_fresh_live(compose, data['revision'], data['start'])
print(json.dumps(compose))
'@
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    $configured = $payload | docker --context $context run --rm -i --pull never --network none --read-only `
        --entrypoint python $tag -B -c $transform
    if ($LASTEXITCODE -ne 0) { throw 'El host no puede aplicar el perfil Live.' }
    $compose = ($configured -join '') | ConvertFrom-Json
}

if ($ApplicationLive) {
    if ($IncludeIngestion) {
        $compose.services.'gold-live' | Add-Member -NotePropertyName 'pids_limit' -NotePropertyValue 256 -Force
    }
    foreach ($service in @('ingesta-history', 'gold-history')) {
        $running = @(Invoke-Docker ps --filter "label=com.docker.compose.project=$project" `
            --filter "label=com.docker.compose.service=$service" --format '{{.ID}}')
        if ($running.Count) { throw "History debe estar detenido: $service." }
    }
    $t0 = @($workers['gold-live'].Config.Env | Where-Object { $_ -clike 'FENIX_LIVE_T0=*' })
    if ($t0.Count -ne 1 -or $workers['backend'].Config.Env -cnotcontains $t0[0]) {
        throw 'Gold y el backend deben pertenecer a la misma generación Live.'
    }
    if ($IncludeIngestion -and $workers['ingesta-live'].Config.Env -cnotcontains $t0[0]) {
        throw 'Ingesta no pertenece a la misma generación Live.'
    }
    if ($IncludeIngestion) {
        if ($RecoverDanta) {
            $ingestion = $compose.services.'ingesta-live'
            $inputMount = @($ingestion.volumes | Where-Object {
                $_.type -eq 'bind' -and $_.target -ceq $profile.input_target -and $_.read_only
            })
            $liveArgs = @($ingestion.command)
            if ($inputMount.Count -ne 1 -or $liveArgs[0] -cne 'worker' -or
                $liveArgs -cnotcontains '--source' -or $liveArgs -cnotcontains '--pipelines' -or
                $liveArgs -cnotcontains '--lane' -or $liveArgs -cnotcontains 'live') {
                throw 'No se ha acreditado el montaje de entrada o el comando de Ingesta Live.'
            }
            $dantaRoot = "$($profile.input_target)/DANTA"
            $recoveryArgs = @($liveArgs | Select-Object -Skip 1)
        }
        $ingestionEnv = $compose.services.'ingesta-live'.environment
        $ingestionEnv | Add-Member -NotePropertyName FENIX_RELEASE -NotePropertyValue 'off' -Force
        $ingestionEnv | Add-Member -NotePropertyName FENIX_HISTORY_ENABLED -NotePropertyValue '0' -Force
    }
    $backend = $compose.services.backend
    if ($backend.environment.APP_GOLD_HISTORY_ENABLED -cne 'false') {
        throw 'El backend debe tener History desactivado.'
    }
    if (@($backend.volumes | Where-Object {
        -not $_.read_only -or ($_.type -eq 'volume' -and $_.source -cne 'live-gold') -or
        ($_.type -eq 'bind' -and $_.target -cne $profile.configuration_target -and -not (Test-FenixTechnicalTarget $_.target))
    }).Count) {
        throw 'El backend debe montar exclusivamente Gold Live en lectura.'
    }
    $backend.PSObject.Properties.Remove('ports')
    $portIndex = [Array]::IndexOf(@($backend.command), '--port')
    if ($portIndex -lt 0 -or $backend.command[$portIndex+1] -notmatch '^\d{1,5}$') {
        throw 'No se pudo acreditar el puerto interno del backend.'
    }
    $backendPort = [int]$backend.command[$portIndex+1]
    if ($backendPort -lt 1 -or $backendPort -gt 65535) { throw 'Puerto interno inválido.' }
    $health = "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$backendPort/api/health', timeout=2)"
    $backend.healthcheck = @{
        test=@('CMD','python','-c',$health)
        interval='15s'; timeout='5s'; retries=3
    }
    $compose.services.PSObject.Properties.Remove('frontend')
}

function Update-LiveFrontend {
    $frontendTag = "fenix-quality:sha-$Revision"
    $frontendId = (Invoke-Docker image inspect $frontendTag --format '{{.Id}}') -join ''
    if ($frontendId -cne $proof.frontend_id -or $frontendId -cnotmatch '^sha256:[a-f0-9]{64}$') {
        throw 'La imagen del frontend no coincide con el artefacto aprobado.'
    }
    $ports = @(Get-FrontendBinding (Get-Worker 'backend'))
    $oldFrontend = Get-Worker 'frontend' -AllowStopped -AllowMissing
    if ($oldFrontend) {
        $oldFrontendFile = $oldFrontend.Config.Labels.'com.docker.compose.project.config_files'
        $oldFrontendCompose = Get-Content -LiteralPath $oldFrontendFile -Raw | ConvertFrom-Json
        $oldFrontendId = (Invoke-Docker image inspect $oldFrontendCompose.services.frontend.image --format '{{.Id}}') -join ''
        if ($oldFrontendCompose.name -cne $project -or $oldFrontendId -cne $oldFrontend.Image) {
            throw 'La imagen actual del frontend difiere de su Compose.'
        }
        $rollback.services['frontend'] = @{ compose = $oldFrontendFile; image = $oldFrontendId }
        [IO.File]::WriteAllText($rollbackFile, ($rollback | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false))
    }
    $frontend = @{
        image=$frontendTag; ports=$ports; restart='unless-stopped'; read_only=$true
        cpus=0.5; mem_limit='256m'; pids_limit=64
        environment=@{BACKEND_PORT=[string]$backendPort; NGINX_ENVSUBST_TEMPLATE_DIR='/opt/fenix/templates'}
        tmpfs=@('/var/cache/nginx:size=32m,nosuid,nodev', '/var/run:size=8m,nosuid,nodev', '/etc/nginx/conf.d:size=1m,nosuid,nodev')
        healthcheck=@{test=@('CMD-SHELL','wget -q -O /dev/null http://127.0.0.1:8080/'); interval='15s'; timeout='3s'; retries=3}
        logging=@{driver='local'; options=@{'max-size'='10m'; 'max-file'='3'}}
    }
    $frontendCompose = Get-Content -LiteralPath $candidate -Raw | ConvertFrom-Json
    $frontendCompose.services | Add-Member -NotePropertyName 'frontend' -NotePropertyValue $frontend -Force
    $frontendFile = Join-Path $activeDirectory "frontend.$($Revision.Substring(0, 12)).json"
    [IO.File]::WriteAllText($frontendFile, ($frontendCompose | ConvertTo-Json -Depth 40), [Text.UTF8Encoding]::new($false))
    Invoke-Docker compose -p $project -f $frontendFile config --quiet
    Invoke-Docker compose -p $project -f $frontendFile up -d --no-deps --no-build --pull never `
        --wait --wait-timeout 90 frontend
    $activeFrontend = Get-Worker 'frontend'
    if ($activeFrontend.Image -cne $frontendId) { throw 'La imagen frontend activa difiere.' }
    $activePorts = @($activeFrontend.HostConfig.PortBindings.'8080/tcp' | Where-Object { $_ })
    if ($activePorts.Count -ne 1 -or
        "$($activePorts[0].HostIp):$($activePorts[0].HostPort):8080" -cne $ports[0]) {
        throw 'El frontend activo no conserva el binding autorizado.'
    }
    Write-Output "Aplicación disponible en el puerto publicado: $($ports[0]) | $($t0[0]) | rollback: $activeFile"
}

foreach ($name in @('gold-live', 'gold-history')) {
    if ($name -notin $services) { continue }
    $goldService = $compose.services.$name
    $goldService.environment | Add-Member -NotePropertyName FENIX_GOLD_HEARTBEAT -NotePropertyValue '/tmp/fenix-gold-heartbeat' -Force
    $goldService.healthcheck.test = @('CMD', '/bin/sh', '/opt/app/deployment/gold_health.sh')
    $goldService.healthcheck.timeout = '2s'
    $goldService | Add-Member -NotePropertyName cpu_shares -NotePropertyValue 1024 -Force
}
if ('backend' -in $services) {
    $compose.services.backend | Add-Member -NotePropertyName cpu_shares -NotePropertyValue 256 -Force
}

$activeDirectory = Split-Path -Parent $activeFile
$candidate = Join-Path $activeDirectory "compose.$($Revision.Substring(0, 12)).json"
[IO.File]::WriteAllText($candidate, ($compose | ConvertTo-Json -Depth 40), [Text.UTF8Encoding]::new($false))
Invoke-Docker compose -p $project -f $candidate config --quiet
if ($ApplicationLive) {
    $rollbackFile = Join-Path $activeDirectory "rollback.$($Revision.Substring(0, 12)).json"
    $rollback = @{
        revision = $Revision; gold_revision = $GoldRevision; t0 = $t0[0]
        project = $project; context = $context; services = $previousServices; candidate = $candidate
        writer_activation_attempted = $false
    }
    [IO.File]::WriteAllText($rollbackFile, ($rollback | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false))
    Write-Output "Rollback acreditado: $rollbackFile"
}
if ($LiveFlowOnly) {
    if ($FreshLive) {
        $volumes = @{}
        $existingVolumes = @(Invoke-Docker volume ls --format '{{.Name}}')
        foreach ($property in $compose.volumes.PSObject.Properties) {
            if ($property.Name -notlike 'live-*') { continue }
            if ($property.Value.name -cin $existingVolumes) { throw "La generación ya existe: $($property.Value.name)" }
            $volumes[$property.Name] = $property.Value
        }
        if ($volumes.Count -ne 6) { throw 'Se requieren seis volúmenes Live nuevos.' }
        $bootstrap = $compose.services.initialize
        $bootstrap.image = $tag
        $initialization = @{name=$project; services=@{initialize=$bootstrap}; volumes=$volumes}
        $initFile = "$candidate.initialize.json"
        [IO.File]::WriteAllText($initFile, ($initialization | ConvertTo-Json -Depth 40), [Text.UTF8Encoding]::new($false))
        Invoke-Docker compose -p $project -f $initFile run --rm --no-deps --pull never initialize
        Write-Output "T0 industrial: $t0 | rollback: $activeFile"
    } elseif ($initializeGold) {
        $initializer.image = $tag
        $initializer.command = @('--uid', [string]$profile.uid, '--gid', [string]$profile.gid, $goldMount[0].target)
        $initializer.volumes = @($goldMount[0])
        $initialization = @{
            name = $project
            services = @{ initialize = $initializer }
            volumes = @{ 'live-gold' = $compose.volumes.'live-gold' }
        }
        $initFile = Join-Path $activeDirectory 'initialize-live-gold.json'
        [IO.File]::WriteAllText($initFile, ($initialization | ConvertTo-Json -Depth 40), [Text.UTF8Encoding]::new($false))
        try {
            Write-Output "Inicializando Gold Live desde Silver confirmado: $goldName"
            Invoke-Docker compose -p $project -f $initFile run --rm --no-deps --pull never initialize
        } finally {
            Remove-Item -LiteralPath $initFile -ErrorAction SilentlyContinue
        }
    }
    Invoke-Docker compose -p $project -f $candidate --profile history stop `
        --timeout ([int]$site.drain_seconds) ingesta-history gold-history
    foreach ($service in @('ingesta-history', 'gold-history')) {
        $running = @(Invoke-Docker ps --filter "label=com.docker.compose.project=$project" `
            --filter "label=com.docker.compose.service=$service" --format '{{.ID}}')
        if ($running.Count) { throw "No se ha detenido $service." }
    }
    try {
        Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
            --timeout ([int]$site.drain_seconds) @services
        if ($FreshLive) {
            foreach ($service in $services) {
                $newWorker = Get-Worker $service
                if ($newWorker.Image -cne $proof.image_id -or
                    $newWorker.Config.Env -cnotcontains "FENIX_LIVE_T0=$t0") {
                    throw "Imagen o T0 inesperado en $service."
                }
                foreach ($mount in @($compose.services.$service.volumes | Where-Object type -eq 'volume')) {
                    $name = $compose.volumes.($mount.source).name
                    if (-not @($newWorker.Mounts | Where-Object { $_.Name -ceq $name -and $_.Destination -ceq $mount.target }).Count) {
                        throw "Montaje inesperado en $service/$($mount.target)."
                    }
                }
            }
        }
    } catch {
        if ($FreshLive) {
            Invoke-Docker compose -p $project -f $activeFile up -d --no-deps --no-build --pull never `
                --timeout ([int]$site.drain_seconds) @services
        }
        throw
    }
} elseif ($ApplicationLive) {
    $goldMount = @($compose.services.'gold-live'.volumes | Where-Object {
        $_.type -ceq 'volume' -and $_.source -ceq 'live-gold' -and -not $_.read_only
    })
    $goldVolume = $compose.volumes.'live-gold'.name
    if ($goldMount.Count -ne 1 -or -not $goldVolume) { throw 'El montaje Gold no está acreditado.' }
    $recoveryWriter = $null
    foreach ($writer in @(Get-GoldVolumeWriters $goldVolume)) {
        if ($writer.Id -ceq $workers['gold-live'].Id) { continue }
        if ($writer.Name -cne '/fenix-gold-live-recovery' -or
            $writer.Config.Env -cnotcontains $t0[0] -or
            -not @($writer.Mounts | Where-Object {
                $_.Type -ceq 'volume' -and $_.Name -ceq $goldVolume -and
                $_.Destination -ceq $goldMount[0].target -and $_.RW -eq $true
            }).Count) {
            throw "Escritor Gold no acreditado para el relevo: $($writer.Name)."
        }
        $recoveryWriter = $writer
    }
    $restartPolicy = 'no'
    if ($recoveryWriter) {
        $policy = $recoveryWriter.HostConfig.RestartPolicy
        if ($policy.Name) { $restartPolicy = $policy.Name }
        if ($restartPolicy -cnotin @('no', 'always', 'unless-stopped', 'on-failure')) {
            throw 'No se reconoce la política de reinicio del contenedor temporal.'
        }
        if ($restartPolicy -ceq 'on-failure' -and [int]$policy.MaximumRetryCount -gt 0) {
            $restartPolicy += ":$([int]$policy.MaximumRetryCount)"
        }
    }
    $recoveryStopAttempted = $false
    $writerCutover = $false
    $writerStopped = $false
    $ingestionUpdated = $false
    if ($RecoverDanta) {
        # Validate the actual read-only bind before draining either writer.
        Invoke-Docker compose -p $project -f $candidate run --rm -T --no-deps --pull never `
            --entrypoint python ingesta-live -B -c `
            'import os,sys;sys.exit(0 if os.path.isdir(sys.argv[1]) else 1)' $dantaRoot
    }
    $cleanupPending = [bool]$CleanupBeforeLive
    try {
        if ($recoveryWriter) {
            Invoke-Docker update --restart=no $recoveryWriter.Id | Out-Null
            $recoveryStopAttempted = $true
            Invoke-Docker stop --time ([int]$site.drain_seconds) $recoveryWriter.Id
        }
        if ($CleanupBeforeLive) {
            # Use the verified candidate by ID. Keep the existing containers and
            # their actual mounts until the offline collector confirms completion.
            foreach ($service in @('frontend','backend','gold-live','ingesta-live')) {
                $owner = Get-Worker $service -AllowStopped
                if ($owner.State.Running) {
                    Invoke-Docker stop --time ([int]$site.drain_seconds) $owner.Id
                }
            }
            Assert-GoldVolumeIdle $goldVolume
            & (Join-Path $PSScriptRoot 'Invoke-FenixTechnicalCleanup.ps1') `
                -Project $project -Context $context -VerifiedImage $loaded.Id -Apply -Limit 2147483647
            $cleanupPending = $false
        }
        Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
            --wait --wait-timeout 90 backend
        $writerStopped = $true
        Invoke-Docker compose -p $project -f $activeFile stop --timeout ([int]$site.drain_seconds) gold-live
        Assert-GoldVolumeIdle $goldVolume
        $pendingGold = (Invoke-Docker compose -p $project -f $candidate run --rm --no-deps --pull never `
            --entrypoint python gold-live -B -m deployment.gold_cutover $goldMount[0].target) -join ''
        if ($pendingGold -and $pendingGold -cnotmatch '^[a-f0-9]{64}$') {
            throw 'El preflight Gold no devolvio una operacion reconocida.'
        }
        if ($pendingGold) { Write-Output "Gold reanudara la publicacion pendiente $pendingGold." }
        if ($IncludeIngestion) {
            $ingestionUpdated = $true
            if ($RecoverDanta) {
                Invoke-Docker stop --time ([int]$site.drain_seconds) $workers['ingesta-live'].Id
                Assert-GoldVolumeIdle $goldVolume
                Write-Output 'DANTA: importando CSV historicos por lotes, sin esperas de estabilidad.'
                $dantaTurn = 0
                while ($true) {
                    $dantaTurn++
                    $raw = Invoke-Docker compose -p $project -f $candidate run --rm -T --no-deps --pull never `
                        --entrypoint python ingesta-live -B -u -m ingesta_delta_lake.pipeline_runtime recover `
                        @recoveryArgs --recovery-root $dantaRoot --turns 32 --skip-force-recalc
                    $line = @($raw | Where-Object { $_ -match '^\{' }) | Select-Object -Last 1
                    if (-not $line) { throw 'DANTA no devolvio el informe de recuperacion.' }
                    $report = $line | ConvertFrom-Json
                    Write-Output ("DANTA lote {0}: captured={1} pending={2} sources_complete={3}" -f `
                        $dantaTurn, $report.captured, $report.pending_files, $report.sources_complete)
                    if ($report.sources_complete) { break }
                    $processed = 0
                    if ($report.processed) {
                        $processed = @($report.processed.PSObject.Properties | ForEach-Object { [int]$_.Value } |
                            Measure-Object -Sum).Sum
                    }
                    if (-not $report.captured -and -not $processed) {
                        throw 'DANTA no avanzo en este lote y no se puede reanudar sin perder el corte.'
                    }
                    Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
                        --wait --wait-timeout 360 --timeout ([int]$site.drain_seconds) ingesta-live
                    Invoke-Docker compose -p $project -f $candidate stop --timeout ([int]$site.drain_seconds) ingesta-live
                    $workers['ingesta-live'] = Get-Worker 'ingesta-live' -AllowStopped
                }
            }
            Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
                --wait --wait-timeout 360 --timeout ([int]$site.drain_seconds) ingesta-live
        }
        Assert-WindowsDiskReserve
        Assert-GoldVolumeIdle $goldVolume
        if ($RecoverDanta) {
            Invoke-Docker compose -p $project -f $candidate up --no-start --no-deps --no-build --pull never `
                --force-recreate --timeout ([int]$site.drain_seconds) gold-live
            Assert-GoldVolumeIdle $goldVolume
            Write-Output 'Gold Live permanece detenido hasta verificar CATALOGO_PRODUCCIONES.'
        } else {
            $rollback.writer_activation_attempted = $true
            [IO.File]::WriteAllText($rollbackFile, ($rollback | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false))
            $writerCutover = $true
            Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
                --timeout ([int]$site.drain_seconds) gold-live
        }
        foreach ($service in $services) {
            $actual = if ($RecoverDanta -and $service -ceq 'gold-live') {
                Get-Worker $service -AllowStopped
            } else {
                Get-Worker $service
            }
            if ($RecoverDanta -and $service -ceq 'gold-live' -and $actual.State.Running) {
                throw 'Gold Live debe permanecer detenido hasta verificar CATALOGO_PRODUCCIONES.'
            }
            if ($actual.Image -cne $proof.image_id -or $actual.Config.Env -cnotcontains $t0[0]) {
                throw "La actualización no conserva la imagen aprobada y T0 en $service."
            }
            Assert-FenixTechnicalBinds $workers[$service] $actual
            $oldMounts = @($workers[$service].Mounts | Where-Object Type -eq 'volume' |
                ForEach-Object { "$($_.Name):$($_.Destination)" } | Sort-Object)
            $newMounts = @($actual.Mounts | Where-Object Type -eq 'volume' |
                ForEach-Object { "$($_.Name):$($_.Destination)" } | Sort-Object)
            if (($oldMounts -join ';') -cne ($newMounts -join ';')) {
                throw "Se modificaron los montajes de $service."
            }
        }
        if ($IncludeIngestion -and -not $RecoverDanta) {
            $activeGold = Get-Worker 'gold-live'
            if ($activeGold.HostConfig.PidsLimit -ne 256) { throw 'Gold Live no tiene un límite de 256 PIDS.' }
            Write-Output 'Gold Live: 256 PIDS verificados.'
        }
        if ($pendingGold -and -not $RecoverDanta) {
            $activeGold = Get-Worker 'gold-live'
            $journal = "$($goldMount[0].target)/published/operations/$pendingGold.json"
            $deadline = [DateTimeOffset]::UtcNow.AddSeconds(600)
            do {
                $status = (Invoke-Docker exec $activeGold.Id python -B -c `
                    'from pathlib import Path; import json, sys; print(json.loads(Path(sys.argv[1]).read_bytes())[sys.argv[2]])' $journal state) -join ''
                if ($status -ceq 'ACKNOWLEDGED') { break }
                if ($status -cnotin @('PREPARED', 'VERIFIED')) {
                    throw "Estado inesperado de Gold para $pendingGold (estado $status)."
                }
                Start-Sleep -Seconds 10
            } while ([DateTimeOffset]::UtcNow -lt $deadline)
            if ($status -cne 'ACKNOWLEDGED') {
                throw "Gold no confirmo la publicacion pendiente $pendingGold (estado $status)."
            }
            Write-Output "Gold confirmo la publicacion recuperada $pendingGold."
        } elseif ($pendingGold) {
            Write-Output "Gold reanudara la publicacion pendiente $pendingGold cuando se autorice Gold Live."
        }
        Update-LiveFrontend
        if ($VerifyLiveAr -and -not $RecoverDanta) { & (Join-Path $PSScriptRoot 'verify_live_ar.ps1') }
    } catch {
        if ($cleanupPending) { throw }
        if ($writerCutover -and $recoveryStopAttempted) {
            Invoke-Docker compose -p $project -f $candidate stop --timeout ([int]$site.drain_seconds) gold-live
            Assert-GoldVolumeIdle $goldVolume
        }
        if ($recoveryStopAttempted) {
            $writers = @(Get-GoldVolumeWriters $goldVolume)
            if (@($writers | Where-Object Id -cne $recoveryWriter.Id).Count) {
                throw 'Otro escritor mantiene el volumen Gold. El contenedor temporal sigue detenido.'
            }
            Invoke-Docker update "--restart=$restartPolicy" $recoveryWriter.Id | Out-Null
            if (-not $writers.Count) { Invoke-Docker start $recoveryWriter.Id }
        }

        if ($writerCutover) {
            Write-Warning "Se conserva el lector compatible con el escritor nuevo. Compose: $candidate"
            throw
        }
        $restore = @('backend')
        if ($ingestionUpdated) { $restore += 'ingesta-live' }
        if ($writerStopped -and -not $recoveryWriter -and -not $RecoverDanta) { $restore += 'gold-live' }
        foreach ($service in $restore) {
            if ($service -ceq 'gold-live') { Assert-GoldVolumeIdle $goldVolume }
            Invoke-Docker compose -p $project -f $previousServices[$service].compose up -d `
                --no-deps --no-build --pull never --timeout ([int]$site.drain_seconds) $service
        }
        throw
    }
} elseif ($AuditArCatalog) {
    $oldGold = $workers['gold-live']
    $t0 = @($oldGold.Config.Env | Where-Object { $_ -clike 'FENIX_LIVE_T0=*' })
    if ($t0.Count -ne 1) { throw 'No se puede acreditar el T0 de Gold Live.' }
    foreach ($service in @('gold-history', 'ingesta-history')) {
        $running = @(Invoke-Docker ps --filter "label=com.docker.compose.project=$project" `
            --filter "label=com.docker.compose.service=$service" --format '{{.ID}}')
        if ($running.Count) { throw "History debe permanecer detenido: $service." }
    }
    $gold = $compose.services.'gold-live'
    $index = [Array]::IndexOf(@($gold.command), '--catalogs')
    if ($index -lt 0 -or -not $gold.command[$index+1]) {
        throw 'El Compose no declara el catálogo efectivo de Gold.'
    }
    $catalogPath = $gold.command[$index+1]
    $configMount = @($gold.volumes | Where-Object {
        $_.target -ceq $profile.configuration_target -and $_.read_only
    })
    if ($configMount.Count -ne 1 -or -not $catalogPath.StartsWith("$($configMount[0].target)/")) {
        throw 'El catálogo debe estar en el montaje de configuración de solo lectura.'
    }
    $audit = 'from pathlib import Path; import sys; from app.gold.catalogs import load_independent_bundle; load_independent_bundle(Path(sys.argv[1]), audit=True)'
    Invoke-Docker compose -p $project -f $candidate run --rm --no-deps --pull never `
        --entrypoint python gold-live -B -c $audit $catalogPath
    $goldMount = @($gold.volumes | Where-Object source -ceq 'live-gold')
    if ($goldMount.Count -ne 1) { throw 'El montaje Gold no está acreditado.' }
    $check = 'from pathlib import Path; import json, sys; root = Path(sys.argv[1]) / ''published'' / ''operations''; assert all(json.loads(p.read_text())[''state''] == ''ACKNOWLEDGED'' for p in root.glob(''*.json'')), ''Gold still has an unfinished publication'''
    try {
        Invoke-Docker compose -p $project -f $activeFile stop --timeout ([int]$site.drain_seconds) gold-live
        Invoke-Docker compose -p $project -f $candidate run --rm --no-deps --pull never `
            --entrypoint python gold-live -B -c $check $goldMount[0].target
    } catch {
        Invoke-Docker compose -p $project -f $activeFile up -d --no-deps --no-build --pull never gold-live
        throw
    }
    Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
        --timeout ([int]$site.drain_seconds) gold-live
    $actual = Get-Worker 'gold-live'
    Assert-FenixTechnicalBinds $oldGold $actual
    $oldMounts = @($oldGold.Mounts | Where-Object Type -eq 'volume' | ForEach-Object {
        "$($_.Name):$($_.Destination)"
    } | Sort-Object)
    $newMounts = @($actual.Mounts | Where-Object Type -eq 'volume' | ForEach-Object {
        "$($_.Name):$($_.Destination)"
    } | Sort-Object)
    if ($actual.Config.Env -cnotcontains $t0[0] -or ($oldMounts -join ';') -cne ($newMounts -join ';')) {
        throw 'El nuevo Gold no conserva el T0 o sus volúmenes.'
    }
    Write-Output "Gold Live | $($t0[0]) | Compose anterior: $activeFile"
} elseif ($Immediate) {
    $order = if ($IncludeBackend) { @('backend', 'gold-history', 'gold-live') } else { $services }
    foreach ($service in $order) {
        Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
            --force-recreate --timeout 0 $service
    }
} else {
    $originalOperations = 'import json; from pathlib import Path; print(",".join(p.stem for p in Path("/pipelines/live/gold/published/operations").glob("*.json") if json.loads(p.read_text())["state"] != "ACKNOWLEDGED"))'
    $originalPending = ($originalOperations | docker --context $context exec -i ($workers['gold-live'].Id) python -) -join ''
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo leer el registro actual de Gold.' }
    $started = [DateTimeOffset]::UtcNow.ToString('o')
    Invoke-Docker compose -p $project -f $candidate up -d --no-deps --no-build --pull never `
        --timeout ([int]$site.drain_seconds) @services
}
foreach ($service in $services) {
    $worker = if ($RecoverDanta -and $service -ceq 'gold-live') {
        Get-Worker $service -AllowStopped
    } else {
        Get-Worker $service
    }
    if ($RecoverDanta -and $service -ceq 'gold-live' -and $worker.State.Running) {
        throw 'Gold Live debe permanecer detenido hasta verificar CATALOGO_PRODUCCIONES.'
    }
    if ($worker.Image -cne $proof.image_id) {
        throw "No se ha reemplazado $service con la imagen aprobada."
    }
    if ($LiveFlowOnly -and $service -in @('ingesta-live', 'gold-live')) {
        if ($worker.HostConfig.NanoCpus -ne 2000000000 -or $worker.HostConfig.Memory -ne 4GB) {
            throw "El presupuesto efectivo no coincide en $service."
        }
    }
    Write-Output "${service} | $($worker.Id.Substring(0, 12)) | $tag"
}
Invoke-Docker compose -p $project -f $candidate ps --all
if (-not $Immediate -and -not $LiveFlowOnly -and -not $ApplicationLive -and -not $AuditArCatalog) {
    "FENIX_VERIFY_CONTEXT=$context", "FENIX_VERIFY_PROJECT=$project", "FENIX_VERIFY_SINCE=$started", `
        "FENIX_VERIFY_PENDING=$originalPending" | Out-File -FilePath $env:GITHUB_ENV -Encoding utf8 -Append
}
