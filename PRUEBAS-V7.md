# Validación V7

Comprobaciones realizadas con una base temporal independiente de la instalación local y de Railway.

## Backend

72 pruebas automatizadas aprobadas: 56 anteriores y 16 casos nuevos (incluida parametrización).

Los casos nuevos cubren:

- Recorrido: crear lead/curso, asignar vendedor, registrar contacto, crear/reprogramar/completar tarea, registrar venta y confirmar manualmente.
- Restricción del vendedor al lead asignado y rechazo de confirmaciones de pago sin permiso.
- Confirmación repetida y concurrente: una sola actividad de confirmación y un solo evento local pendiente; ninguna llamada al campus.
- Referencia de pago sin espacios accidentales, rechazo de duplicados, importe y precisión válidos.
- Cursos inactivos rechazados por alta de lead, venta e importación.
- Conservación de moneda histórica para ventas nuevas y anteriores al cambio V7.
- Rechazo de campos obligatorios vacíos, notas y contactos en blanco.
- Cambio de contraseña y revocación de tokens previos, recuperación administrativa y restricciones sobre administradores generales.
- Revocación de sesiones al cambiar roles y protección del último administrador general.
- Protección de vendedores con trabajo pendiente antes de quitar acceso.
- Estado del sistema restringido a usuarios autorizados y sin secretos en la respuesta.
- Copia/restauración con integridad y recuentos, rechazo de sobrescritura, preservación del contenido con WAL activo.
- Ejecución de los comandos de mantenimiento y recuperación por consola sin imprimir contraseñas.

## Frontend

- Compilación de producción con comprobación de tipos y lint incorporadas por Next.js.
- 5 pruebas frontend aprobadas: 2 de permisos y 3 de conexión, sesión vencida y credenciales incorrectas.
- Instalación y revisión de dependencias; se corrigió cross-spawn mediante actualización compatible del lockfile.
- Navegación de la instancia local aislada: ingreso, Estado del sistema, Mi cuenta y administración del usuario propio. Formularios y controles visibles.

La contraseña se cambió/restableció en pruebas automatizadas aisladas; no se cambió la contraseña del usuario real.

## Límites

No se publicó V7 en Vercel/Railway ni se alteró su base. No se validaron proveedores de correo, WhatsApp ni pasarelas porque no están disponibles. No se conectó el campus. Las copias se probaron con bases temporales, no con una recuperación destructiva de la base del usuario. Hay un aviso de deprecación de AnyIO en la dependencia de pruebas; no genera fallos.
