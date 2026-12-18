# Pruebas V8 — 11/12/2026

## Backend

94 pruebas automatizadas aprobadas sobre bases temporales. Incluyen los 72 casos V7 y los casos nuevos de ventas/inscripciones, cuotas y matrícula, comisiones, conservación de registros anteriores, permisos, carpetas, plantillas y borradores Gmail.

Se comprobó que:

- Una comisión pertenezca al curso; las inactivas no admiten nuevas ventas.
- El nombre de comisión guardado en una venta se conserve al renombrar el grupo.
- El importe de matrícula no supere al total y no se vuelva a sumar a los resúmenes.
- Las cuotas sean 3, 6 o 12 y solo correspondan a crédito.
- Los datos complementarios queden protegidos por los permisos de ventas y no se copien a la auditoría general.
- Las ventas antiguas sigan devolviéndose sin detalles inventados.
- Los nombres cortos de escuela no reemplacen nombres académicos.
- Las plantillas validen variables, respeten curso y estado archivado y no generen entregas al preparar un borrador.
- Los mensajes largos tengan una alternativa de copiar y pegar, sin perder su texto.
- Una base anterior pueda agregar las tablas V8 sin reemplazar registros.

## Frontend

9 pruebas automatizadas aprobadas: permisos, sesiones/conexión, conversión de datos de inscripción y presentación de orígenes/nombres de escuela.

Compilación de producción aprobada, con tipos y lint. Revisión de dependencias sin vulnerabilidades conocidas reportadas al terminar la actualización compatible del lockfile.

## Navegación local

Se usó una instancia aislada, sin datos reales, en puertos 8018/3018:

1. Ingreso y visualización de tareas vencidas en Resumen.
2. Creación de carpeta y plantilla asociada a un curso.
3. Cambio del origen de un lead y personalización de su borrador Gmail.
4. Creación y edición de una comisión con horario y fecha.
5. Cambio del nombre visible de una escuela, conservando el nombre de curso.
6. Alta de venta ficticia con DNI, email, matrícula, crédito en seis cuotas, comisión y fecha; consulta posterior del detalle persistido.
7. Uso del texto de una plantilla en un paso de secuencia.
8. Lectura de una notificación y actualización inmediata del contador.

No se abrió Gmail ni se enviaron correos reales. No se confirmó un pago real ni se crearon accesos al campus. No se modificó la base del usuario durante las pruebas. La advertencia de deprecación AnyIO del entorno de pruebas sigue sin generar fallos.
