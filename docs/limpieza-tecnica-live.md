# Almacenamiento técnico de Fénix Live

El mantenimiento ordinario se ejecuta en huecos de los ciclos de Gold e Ingesta.
La antigüedad de 24 horas es una condición necesaria para retirar archivos
técnicos. Una referencia vigente los protege aunque sean más antiguos.

| Zona | Tratamiento |
| --- | --- |
| Gold industrial | La limpieza extraordinaria no entra en las seis tablas, el archivo de negocio ni sus configuraciones. |
| Gold inputs, evidence y checkpoint/auxiliary | Se siguen punteros, lectores, manifiestos recientes, índices y fragmentos. Se preservan los catálogos de defectos antes de retirar una evidencia. |
| Publicaciones y operaciones | Se retiran registros de ejecución y operaciones confirmadas prescindibles. Se mantienen los manifiestos de publicación que impiden repetir operaciones y los justificantes de migración. |
| Exchange | Se retiran manifiestos de lotes, páginas y registros sin referencias. Se comprimen documentos Silver con verificación de igualdad de bytes. El empaquetado ordinario de descriptores Bronze sigue limitado por el cursor de consumo. |

Gold cede el turno al cálculo antes de iniciar otro lote y reserva como máximo
dos segundos de presupuesto para el barrido por ciclo de mantenimiento.
Los trabajadores conservan en memoria el recorrido de cada directorio entre
turnos. Si se reinician, vuelven a acreditar lo que queda. Los manifiestos
compartidos se comprueban antes de retirar sus páginas o fragmentos. Si
cambian los lectores o el puntero durante la retirada, se interrumpe el lote.

## Limpieza extraordinaria

Requiere la imagen que incorpora este cambio, la generación Live original y
una ventana con Gold, Ingesta y backend ya detenidos y sin otros escritores.
El script no los detiene ni los arranca. Toma la imagen por identificador y
los montajes de los contenedores existentes. No descarga imágenes.

Desde la raíz del repositorio en el servidor, el diagnóstico usa montajes de
solo lectura. Ajustar `-Context` y `-Project` si la instalación usa otros nombres.

```powershell
.\scripts\Invoke-FenixTechnicalCleanup.ps1 -Context desktop-linux -Project fenix-aiala-independent
```

Con `-Apply` se trabaja directamente por zonas bajo bloqueo exclusivo.
El diagnóstico previo es opcional. Se comprueban los anclajes y los candidatos
de cada zona sin esperar a inventariar las demás.

```powershell
.\scripts\Invoke-FenixTechnicalCleanup.ps1 -Context desktop-linux -Project fenix-aiala-independent -Apply -Limit 50000
```

El progreso JSON se emite por zona, cada 512 archivos tratados y en puntos de
control cada cinco segundos. Durante el recuento se muestra `discovered_files`.
El total, el porcentaje y la estimación de segundos restantes quedan pendientes
hasta conocer el directorio. Después, `total_files`, `analyzed_files`, `percent`
y `eta_seconds` corresponden al directorio en curso. El último mensaje resume
la pasada. `deleted_files` y `released_gib` se acumulan por invocación.
 `files` cuenta candidatos
en diagnóstico y archivos tratados en aplicación. `candidate_gib` descuenta
enlaces físicos que seguirán vivos. `compression_input_gib` es el volumen de
entrada para compresión, sin atribuirle un ahorro anticipado. `released_gib`
contabiliza bloques liberados dentro del sistema de archivos cuando se conocen
y usa longitudes lógicas en los demás casos. Puede haber nuevas escrituras de
catálogos. La variación de espacio libre de Windows debe medirse por separado.

Con `paused`, repetir el mismo comando. En aplicación se guarda el avance en
`gold/checkpoint/technical-cleanup.json`. Si la publicación y los propietarios
siguen siendo los mismos se omiten las zonas terminadas y se retoma el último
directorio de hojas por nombre. Siempre se comprueban de nuevo las raíces
compartidas. El cursor se retira al completar la pasada. Si aparece `interrupted`, resolver la dependencia o el
error indicado antes de repetir. No se deben quitar bloqueos, recibos ni
punteros manualmente. El proceso no ejecuta VACUUM, recálculos ni compactación
del disco virtual.
