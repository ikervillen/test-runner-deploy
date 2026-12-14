# Migración de Gold a resultados compactos

## Preparación del escritor SQLite desde Gold detenido

El procedimiento prepara una base reanudable a partir del último pin Delta confirmado. Conserva el T0 del contenedor detenido, monta el origen en solo lectura y crea un volumen SQLite separado. Requiere que la imagen candidata esté disponible en el contexto Docker de producción.

```powershell
.\scripts\Stage-GoldSQLite.ps1 -Image '<imagen-candidata-local>'
```

El estado `STAGED` acredita la copia del pin informado. El informe indica cuántos resultados solo existen en el archivo Parquet y cuántas revisiones archivadas quedan por acreditar. La conmutación requiere verificar esas revisiones, retiradas y las bases de simulación ligadas a publicaciones anteriores. Esta fase deja el volumen como destino de preparación y conserva el almacenamiento de origen.

## 1. Copia acreditada

`compact-results` fija la publicación confirmada de Gold y el T0 del entorno. Lee por horas, con poda de archivos, y guarda cada resultado, su estado, sus componentes, detalles y bases en SQLite WAL. Las configuraciones y referencias iguales se comparten por huella. Los datos se importan también si el cierre es provisional o aún tiene un estado sin score.

Cada hora se confirma junto con su cursor. Una base ausente, un resultado que el simulador no reproduce o un presupuesto agotado dejan esa hora sin confirmar. El siguiente intento puede continuar desde el mismo archivo. El destino debe estar fuera de `published`. El valor por defecto limita la base principal a 1.000.000.000 bytes. El proceso comprueba además el espacio libre, el WAL y el tamaño de cada transacción. Ningún paso de esta fase borra Delta.

Ejecutar en el servidor Windows cuando la imagen aprobada incluya el subcomando. El proceso auxiliar monta los orígenes en lectura, usa el T0 efectivo de Gold y escribe únicamente en el volumen temporal de destino.

```powershell
$contexto = 'desktop-linux'
$proyecto = 'fenix-aiala-independent'
$gold = @(docker --context $contexto ps -q --filter "label=com.docker.compose.project=$proyecto" --filter "label=com.docker.compose.service=gold-live")
if ($LASTEXITCODE -ne 0 -or $gold.Count -ne 1) { throw 'Gold Live no identificado.' }
$imagen = docker --context $contexto inspect --format '{{.Image}}' $gold[0]
if ($LASTEXITCODE -ne 0 -or !$imagen) { throw 'Imagen de Gold no identificada.' }
$t0 = @(docker --context $contexto inspect --format '{{range .Config.Env}}{{println .}}{{end}}' $gold[0] |
    Where-Object { $_ -match '^FENIX_LIVE_T0=.+' })
if ($LASTEXITCODE -ne 0 -or $t0.Count -ne 1) { throw 'Falta el T0 efectivo de Gold.' }
$maxBytes = 1000000000
if ((Get-PSDrive C).Free -lt ($maxBytes + 128MB)) { throw 'Espacio insuficiente en C: para el presupuesto indicado.' }

$argsGold = @(
    'run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
    '--memory', '768m', '--cpus', '0.5', '--pids-limit', '64',
    '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m,mode=1777',
    '--env', $t0[0], '--env', 'TMPDIR=/tmp', '--env', 'PYTHONDONTWRITEBYTECODE=1',
    '--volumes-from', "$($gold[0]):ro",
    '--mount', 'type=volume,source=fenix-gold-compact,target=/compact',
    '--entrypoint', 'python', $imagen, '-m', 'app.gold.cli'
)
$datos = @('--root', '/pipelines/live/gold/published', '--target', '/compact/results.sqlite', '--max-bytes', "$maxBytes")
docker --context $contexto @argsGold compact-results @datos --hours 8 --until-complete
if ($LASTEXITCODE -ne 0) { throw 'Importación detenida. El mismo comando reanuda el cursor.' }
docker --context $contexto @argsGold compact-results-follow @datos --publications 4 --until-caught-up
if ($LASTEXITCODE -ne 0) { throw 'Puesta al día detenida. El mismo comando reanuda la última publicación aplicada.' }
```

`PINNED_COPY_COMPLETE` acredita la copia del pin informado. `simulator_verified` cuenta los cierres que reprodujeron el total y los pesos originales. `allocated_bytes` incluye la asignación del archivo, WAL y SHM cuando el sistema de archivos la informa. El número se mide dentro de Docker. La recuperación de espacio en C: requiere medir aparte la asignación del VHDX.

El backend admite la simulación individual desde este archivo si se monta expresamente y se fija `GOLD_COMPACT_RESULTS` al archivo. Las comprobaciones de autorización, retirada y cierre siguen pasando por el lector normal. Una copia de otro pin no se usa para la publicación actual.

## Alcanzar la publicación actual

`compact-results-follow` toma los cambios Delta desde el último pin confirmado y se detiene cuando alcanza la publicación actual. Cada publicación se aplica en una transacción. Las revisiones efectivas y retiradas conservan su versión anterior. Los cambios exclusivamente técnicos del resultado no duplican el contenido.

## 2. Contratos y orden de retirada

| Uso | Contratos | Condición de retirada |
|---|---|---|
| Resultado y detalle | `quality_scores`, `quality_score_components`, `mia_score_details`, `aql_score_details`, `dar_score_details`, `zc_score_details` | Mantener resultados efectivos, revisiones de negocio y retiradas. |
| Simulación y referencias | `mia_window_exposures`, `mia_window_bases`, `ar_window_exposures`, `ar_window_bases`, `zc_window_bases`, `mia_reference_sets`, `mia_reference_members`, `mia_reference_values` | Mantener las bases por resultado y las referencias compartidas. Verificar comparativas individuales y por lotes. |
| Contexto y estado | `productions`, `publication_scope_status`, `production_calculation_state` | Mantener producciones, pendientes y estado de recuperación. Separar estado técnico por generación de los cierres industriales. |
| Catálogos | `segment_catalog`, `defect_catalog`, `ar_status_catalog`, `ar_type_catalog`, `model_segment_catalog`, `dar_profile_members` | Compartir versiones aceptadas y conservar las asignadas a resultados históricos. |
| Hechos intermedios | `mia_rejections`, `mia_inspections`, `inspection_bases`, `ar_intervals`, `zc_observations`, `zc_production_links`, `production_assignments`, `production_capacity` | Sustituir primero sus lectores de escenarios, catálogos, reapertura y recuperación. Reconstruir desde Silver dentro del alcance solicitado. |
| Dimensiones | `dim_plant`, `dim_date`, `dim_machine`, `dim_model`, `dim_defect` | Derivar del contexto acreditado y conservar la vigencia histórica donde afecte a consultas. |

## 3. Cambio de escritor y retirada física

La copia y la puesta al día todavía no importan las revisiones que solo viven en publicaciones anteriores al pin de partida o en el archivo Parquet. Antes de cambiar el escritor, hay que migrar esas revisiones y retiradas, trasladar los cursores pendientes y acreditar que todos los lectores funcionan sin Delta.

La retirada exige una conmutación reversible verificada y una prueba de recuperación con Gold reiniciado, consultas concurrentes y llegadas tardías. Después se podrán acotar los checkpoints y liberar los objetos Delta, Exchange y Silver que ya no estén alcanzados por ningún lector, escritor, referencia o lote pendiente. El resultado debe medirse por bloques físicos liberados y por crecimiento del almacén compacto. La fase de copia no autoriza la eliminación de tablas, publicaciones, checkpoints ni versiones.
