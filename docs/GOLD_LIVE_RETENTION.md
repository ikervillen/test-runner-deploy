# Retención del Histórico acumulado de Gold Live

## Contrato de conservación

Conservar indefinidamente todos los cierres horarios desde el T0 industrial del
24/11/2026 a las 10:20. Una revisión efectiva conserva el resultado oficial, su
estado y cobertura, los componentes y detalles MIA/AQL/DAR/ZC, las referencias y
muestras MIA, los contadores ZC, la producción física, la configuración y la
identidad de las evidencias. Una retirada conserva su marca y motivo. Una versión
retirada queda fuera de las vistas de resultados oficiales.

La implementación actual lee el Histórico acumulado de Gold Live y usa pins
Delta completos. La protección de Live de `maintenance.py` se mantiene hasta
acreditar el archivo y el cambio de lector. Ingesta History y Gold History
quedan fuera de este mecanismo.

## Archivo compacto con el escritor Gold existente

1. Añadir una escritura auxiliar al cierre de una publicación Gold acreditada.
   Exportar únicamente cierres afectados, a partir de los identificadores que
   conoce la operación, con presupuesto por turno. La clave del registro es el
   UUID/hash del resultado y el hash canónico de su revisión semántica. Cambios
   exclusivos de fecha técnica, fragmentación o identificador de publicación
   conservan la revisión ya registrada.
2. Guardar los registros en fragmentos Delta o Parquet inmutables agrupados por
   día, con un índice acotado por día y una raíz pequeña. Reutilizar configuración,
   referencias y evidencias identificadas por hash. Registrar retiradas antes
   de hacer visible un cambio que invalide una revisión anterior. Mantener cada
   revisión acreditada accesible para auditoría.
3. Publicar los fragmentos y recibos después de validar hashes, conteos, unicidad
   y correspondencia con los resultados originales. Confirmar el índice mediante
   sustitución atómica. El lector puede seguir usando el camino actual durante
   el llenado inicial. La carga inicial recorre solo cierres desde T0 y sus
   dependencias, por días y desde un cursor reanudable. Conserva las revisiones
   distintas que solo estén en publicaciones originales. Ningún score se
   recalcula. Acreditar igualdad por posición, hora, revisión y componente antes
   de cambiar el lector.

## Mantenimiento en caliente

* Conservar el pin activo, el anterior para rollback, las operaciones no
  confirmadas, los pins requeridos por lectores y cualquier evidencia de
  incidencias abiertas o recuperaciones pendientes. Una revisión usada como
  base por un score sigue protegida aunque el score tenga más de ocho horas.
* Adoptar como primer objetivo una ventana técnica de 30 días para publicaciones
  sustituidas. El plazo se extiende para cualquier referencia retenida, para el
  horizonte de rollback aprobado y para lectores con una concesión vigente.
  Las concesiones tienen expiración y el escritor comprueba el puntero y las
  concesiones bajo el bloqueo de publicación antes de materializar candidatos.
  Separar inventario y borrado en operaciones independientes. Tratar huecos de
  log y arranques con journal incompleto como bloqueos.
* Excluir del inventario de descarte cada objeto alcanzable desde las raíces
  retenidas, incluidos `index/tree`, recibos, archivos Delta, CDF y evidencias.
  Tratar los antiguos `index/ack` como metadatos técnicos tras verificar que
  todas las versiones de rollback pueden usar las páginas retenidas. Proteger
  las revisiones de avisos AR abiertos hasta su cierre y acreditación.
* Compactar por pequeños grupos de archivos dentro de una partición, con
  presupuesto para entrada, salida temporal, log y margen de seguridad. Exigir
  margen tanto dentro de Docker como en C: antes de cada operación. Con 10,11 GiB
  libres en C:, aplazar reescrituras grandes. Medir bytes recuperados dentro de
  Linux de forma separada de los bytes libres que contabiliza Windows.

## Medición y punto de autorización

Los excesos brutos comunicados suman 1.582,78 MiB en las dos tablas de mayor
amplificación, antes de descontar versiones, archivos, recibos y revisiones
todavía necesarios. Los 1,37 GiB de árbol y acuses necesitan un inventario de
alcanzabilidad independiente. Estas cifras son techos de investigación.
Medir por hora con la telemetría de escritura, usando los mismos seis cortes,
y volver a medir una vez acreditado el archivo y retiradas las dependencias
técnicas. Un VHDX no disperso puede conservar su tamaño físico incluso cuando hay
espacio reutilizable dentro de Linux.

Activar el cambio de lector, compactación y eliminación solo tras aprobar el
procedimiento y verificar restauración de una revisión antigua, una retirada,
un aviso abierto, una recuperación, un fallo a mitad de escritura y lectores
concurrentes. Este documento mantiene la conservación actual.

## Implementación

`app.gold.live_retention` copia los cierres horarios desde el T0 a fragmentos
Parquet inmutables por día. La migración es por cursor y presupuesto. El lector
oficial sigue la publicación actual hasta que `adopt_reader` comprueba la
acreditación de esa misma publicación. `inventory` solo mide archivos Delta no
alcanzables y acuses antiguos; no borra, no ejecuta VACUUM y no fija 30 días
(`retention_days` queda vacío). Un journal incompleto o un hueco de log bloquea
la medición.
