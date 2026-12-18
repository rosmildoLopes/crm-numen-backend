# CRM Academia Numen — V8

## Pedido implementado

- **Resumen:** tareas pendientes debajo de los indicadores, con vencidas destacadas y acceso a la agenda. Se respeta el alcance del usuario y se refresca cada minuto.
- **Leads:** origen visible en lista y detalle (preinscripción web, WhatsApp, Meta, otros). Alta y edición para usuarios con permiso. Los orígenes anteriores se conservan; el CRM no infiere un origen que no recibe.
- **Gmail:** redacción libre o desde una plantilla, vista previa personalizada y botón que abre la redacción en Gmail. No usa OAuth, no envía automáticamente, no confirma una entrega y no accede al buzón. Requiere una cuenta de Gmail iniciada por el usuario. Para textos largos ofrece copiar y pegar el cuerpo.
- **Comunicaciones:** una entrada del menú reúne Plantillas y carpetas, Secuencias, y Entregas/automatización. La dirección anterior `/secuencias` sigue funcionando.
- **Plantillas:** crear y renombrar carpetas; crear, editar, asociar a un curso y archivar plantillas. Se pueden copiar a un paso de secuencia sin modificar el historial de los pasos existentes. Variables permitidas: `{first_name}`, `{last_name}`, `{course_name}`.
- **Ventas:** DNI/documento, email de inscripción, matrícula sí/no e importe, débito/crédito/transferencia, cuotas de crédito 3/6/12, comisión de cursada, curso y fecha de inscripción. Detalle ampliado, edición y búsqueda por esos datos.
- **Cursos:** comisiones como grupos de cursada, con nombre, horario, inicio y disponibilidad. Nombres cortos editables por escuela; los nombres académicos de los cursos y de la escuela se conservan.
- **Notificaciones:** segundo lugar del menú; contador rojo con texto accesible y actualización inmediata al marcar como leída.

## Decisiones confirmadas

“Comisión” significa **grupo de cursada**, no remuneración del vendedor. Solo se acorta el nombre visible de la **escuela**. No se renombraron carreras ni cursos del catálogo original.

El importe total de una venta incluye la matrícula si corresponde: el detalle de matrícula es informativo y no vuelve a sumarse al total. La confirmación sigue siendo manual y no consulta un banco.

## Conservación de datos

Se agregan tablas complementarias: `course_presentations`, `course_cohorts`, `sale_details`, `mail_folders`, `mail_library_templates`. El arranque las crea si faltan, sin cambiar las columnas anteriores ni reemplazar registros.

Las ventas antiguas siguen funcionando y muestran “Sin completar” para campos desconocidos. No se inventaron DNI, comisiones ni fechas de inscripción para los ejemplos existentes.

Los cambios locales conservan `.env`, bases SQLite y Git. No hay que ejecutar nuevamente el cargador de demo ni sustituir la base de Railway.

## Permisos y privacidad

- Administrar cursos/comisiones requiere `courses.manage`.
- Administrar carpetas/plantillas y ver secuencias/entregas requiere `communications.manage`.
- Los vendedores solo preparan borradores para leads asignados y editan los datos de sus ventas pendientes. Las ventas confirmadas requieren `sales.manage` para modificar la inscripción.
- El DNI y el email de inscripción se guardan en el detalle protegido de la venta; no se agregan al texto general de auditoría ni a los CSV existentes.
- Las comisiones deben pertenecer al curso; una comisión inactiva no admite nuevas ventas. Si cambia su nombre, las ventas guardadas conservan el nombre que se registró.

## Validación

- Pruebas automatizadas sobre bases temporales independientes del usuario.
- Pruebas anteriores V7 conservadas.
- Validación de matrícula, cuotas, curso/comisión, permisos y compatibilidad con ventas sin datos complementarios.
- Personalización y codificación de borradores Gmail sin generar entregas.
- Navegación local: crear carpeta y plantilla, actualizar origen, revisar borrador, crear comisión con horario e inicio, abreviar escuela, registrar una inscripción con matrícula y seis cuotas, usar una plantilla en un paso y marcar una notificación leída.

No se abrió una cuenta externa ni se envió un email real durante la prueba.

## Límites

Gmail se abre para redactar; el envío y la verificación de entrega quedan en Gmail. El origen del lead es un dato informado/editable: no se conectaron formularios web, Meta ni WhatsApp. No se integró el campus. Los proveedores de correo, pagos y WhatsApp siguen pendientes.

La V8 se entrega localmente. Vercel y Railway siguen con su despliegue anterior hasta subir los cambios y completar la publicación.
