# Recuperación offline de Gold Live

Usa el contexto Gold fijado en la PR #183, el checkout de Ingesta correspondiente y un entorno Linux con las dependencias bloqueadas. Prepara estos tres elementos en almacenamiento con espacio libre, fuera del volumen productivo.

Con Docker Desktop cerrado y el disco desasociado, identifica el VHDX de datos exacto. En PowerShell elevado, adjunta el disco con `wsl.exe --mount $Vhdx --vhd --bare`. Identifica el dispositivo con `wsl.exe -d $Distro -- lsblk -o NAME,SIZE,FSTYPE,UUID,MOUNTPOINTS`. Monta el dispositivo o la partición ext4 verificada desde la distribución de mantenimiento. [Montaje de discos y VHD en WSL 2](https://learn.microsoft.com/en-us/windows/wsl/wsl2-mount-disk)

Bajo el montaje, identifica el directorio `_data` del volumen `live-gold` de la generación existente. Debe contener `published/current.json` y `checkpoint/identity.json`. Haz accesibles las rutas del código y del entorno Linux para el propietario del volumen, UID 10001.

```powershell
$Distro = 'Ubuntu'
$GoldVolume = Read-Host 'Ruta Linux absoluta al _data de Gold Live montado'
$GoldCode = Read-Host 'Ruta Linux absoluta al checkout Gold fijado en la PR'
$IngestaCode = Read-Host 'Ruta Linux absoluta al checkout de Ingesta de la PR'
$Python = Read-Host 'Ruta Linux absoluta al Python del entorno Gold'
$PythonPath = '{0}/backend:{1}/src' -f $GoldCode, $IngestaCode
$T0 = '2026-11-24T10:20:00'
$FreeC = (Get-PSDrive -Name C -PSProvider FileSystem -ErrorAction Stop).Free
Write-Output "C: $FreeC bytes libres"

$op = @('sudo','setpriv','--reuid=10001','--regid=10001','--clear-groups',
        'env',"PYTHONPATH=$PythonPath","FENIX_LIVE_T0=$T0",
        $Python,'-B','-m','app.gold','recover-storage','--root',$GoldVolume,'--offline')
wsl.exe -d $Distro -- @op
if ($LASTEXITCODE -ne 0) { throw 'El diagnóstico offline ha fallado' }
if ($FreeC -lt 5GB) { throw 'Libera 5 GiB en C: antes de ejecutar fases con escritura' }
wsl.exe -d $Distro -- @op --apply --turns 24
if ($LASTEXITCODE -ne 0) { throw 'La recuperación se ha detenido. Revisa la causa antes de repetir.' }
```

La primera invocación lee el puntero, las tablas y las operaciones pendientes. La segunda reanuda el cambio de formato, acredita por tramos los resultados y materializa las revisiones del archivo. Cada turno conserva su progreso. Repite la última invocación hasta que las pasadas de limpieza dejen de recuperar archivos. Una operación Gold ordinaria pendiente debe terminar con su escritor compatible. Cualquier base histórica contradictoria detiene la retirada y conserva la versión que la acredita.

La operación escribe únicamente las bases trasladadas, las revisiones de negocio y sus recibos. La sustitución de calculation_bases exige 5 GiB libres en el filesystem del volumen, más el mayor de 64 MiB o el tamaño de sus Parquet vigentes. El ahorro que muestra la herramienta corresponde al filesystem Linux. Comprueba C: de nuevo después de desasociar el VHDX.

Live mantiene la publicación actual, la anterior, las últimas 24 horas y los pines acreditados de lectores y operaciones. La pasada offline permite retirar datos técnicos más recientes después de acreditar la independencia y comprobar que el propietario y los lectores están detenidos. El comando aplica la selección de VACUUM de Delta y excluye los archivos de los pines conservados. El objetivo de 2 GiB debe medirse sobre el volumen real.

Tras validar el histórico desde T0 y el simulador, desmonta el filesystem y desasocia el VHDX. La puesta en producción posterior debe utilizar las imágenes Gold y Backend del mismo conjunto aprobado, con Ingesta en su configuración vigente y History desactivado.
