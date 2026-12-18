# Operación V7 — Academia Numen

Esta entrega trabaja sobre el CRM existente. No integra el campus, WhatsApp ni proveedores de pago. El correo SMTP existente sigue desactivado hasta disponer de proveedor y validar una entrega autorizada.

## Cambios visibles

- **Mi cuenta**: cambio de contraseña con verificación de la actual; cierre de todas las sesiones. Contraseñas nuevas de al menos 12 caracteres.
- **Usuarios**: editar nombre, rol y estado; restablecer la contraseña de otro usuario con los permisos adecuados. Los cambios de rol/estado y contraseña invalidan sus tokens anteriores.
- **Estado del sistema**: conexión a la base, revisión de configuración sin mostrar secretos, modo demo, recuentos y pendientes operativos. No equivale a una certificación de seguridad ni prueba la entrega de un proveedor.
- **Ventas**: moneda conservada por operación y referencia normalizada; no se registran ventas para cursos inactivos; importes de hasta 12 dígitos con 2 decimales. La confirmación sigue siendo manual.
- **Leads**: nombres obligatorios, longitudes acotadas y bloqueo del cambio de estado cuando hay una venta confirmada. Contactos y notas no admiten textos vacíos.
- **Accesos**: no se puede quitar el último administrador general activo ni quitar acceso a un vendedor con leads abiertos o tareas pendientes sin resolver/reasignar.

## Actualización local y publicación

1. Respaldar la base antes de actualizar el servicio.
2. Instalar primero el backend y reiniciarlo. El arranque agrega `user_session_versions`, `security_audit` y `sale_currencies`; no reemplaza tablas antiguas ni carga ejemplos.
3. Publicar después el frontend. Requiere las nuevas rutas de backend.
4. Conservar `.env`, la base SQLite y el volumen `/data` de Railway. No copiar bases locales sobre Railway.
5. No hacen falta nuevas variables obligatorias. Mantener `DEMO_MODE=true`, `EMAIL_DELIVERY_ENABLED=false`, `AI_ENABLED=false` y `AUTOMATION_ENABLED=false` mientras se usa la demostración.
6. Vercel debe mantener `NEXT_PUBLIC_API_URL` apuntando al backend público; Railway debe mantener `CORS_ORIGINS` con solo el origen del frontend.

El backend conserva los tokens existentes hasta que se cambia contraseña/rol/estado o se solicita cerrar sesiones. `ADMIN_PASSWORD` sigue sirviendo para el primer alta, no para actualizar una contraseña ya guardada.

Si se revierte a una versión anterior del backend, esa versión no conoce la revocación V7: rotar `JWT_SECRET` al hacer esa reversión para impedir que tokens antiguos vuelvan a ser aceptados.

## Recuperar una cuenta sin proveedor de correo

Una persona con `users.manage` puede restablecer contraseñas desde Usuarios. Solo un administrador general puede hacerlo sobre otro administrador general. Para la cuenta propia, usar Mi cuenta.

Si nadie puede ingresar, abrir la consola del backend con su configuración habitual:

```bash
python -m app.maintenance reset-password --email admin@numen.com
```

El programa solicita la nueva contraseña dos veces sin imprimirla ni incluirla en el historial de comandos. Invalida sesiones previas y registra una acción de recuperación, sin guardar la contraseña en la auditoría. No reactiva usuarios deshabilitados.

No hay recuperación pública por email mientras no exista un proveedor validado. Entregar las contraseñas restablecidas por un canal privado después de verificar la identidad del usuario.

## Copias de seguridad SQLite

Desde la carpeta del backend y con su entorno Python activo:

```bash
python -m app.maintenance backup --output backups/numen-antes-v7.db
python -m app.maintenance verify backups/numen-antes-v7.db
python -m app.maintenance restore-copy backups/numen-antes-v7.db --output backups/numen-restauracion-prueba.db
```

En Railway, usar una ruta persistente:

```bash
python -m app.maintenance backup --output /data/backups/numen-antes-v7.db
python -m app.maintenance verify /data/backups/numen-antes-v7.db
python -m app.maintenance restore-copy /data/backups/numen-antes-v7.db --output /data/backups/numen-restauracion-prueba.db
```

Elegir un nombre nuevo para cada copia: el programa rechaza archivos de destino existentes. Usa la API de respaldo de SQLite, que contempla cambios confirmados en WAL; no copia el archivo abierto a ciegas. Comprueba integridad, tablas del CRM, cantidades y genera un comprobante SHA-256. Los archivos se crean con permisos restringidos.

`restore-copy` crea un archivo separado y rechaza la base configurada como destino. No cambia el servicio en ejecución. Para una recuperación real hay que detener escrituras, verificar la copia, respaldar la base actual y planificar el cambio de archivo con el servicio detenido. No reemplazar SQLite mientras el backend está activo.

**Pendiente operativo:** configurar frecuencia, retención y copia fuera del volumen/servicio. Guardar una copia en `/data` ayuda frente a errores de aplicación, pero no cubre la pérdida de ese volumen. Los backups contienen información privada y hashes de contraseñas; no subirlos a GitHub ni compartirlos como archivos de demo. Esta herramienta es para SQLite; una futura migración a PostgreSQL requiere sus propias herramientas de backup.

## Proveedores pendientes

- Correo: completar los datos SMTP cuando exista proveedor; validar TLS, remitente, entrega y bajas con una cuenta de prueba autorizada antes de habilitar envíos. La presencia de configuración no garantiza entrega.
- WhatsApp: el CRM permite registrar contactos manualmente, pero todavía no envía ni recibe mensajes de la API oficial. Faltan proveedor/cuenta y desarrollo de esa integración.
- Pagos: el registro y la confirmación manual no consultan bancos ni pasarelas.

No se habilitaron servicios externos ni se realizaron cobros o envíos reales en esta entrega.
