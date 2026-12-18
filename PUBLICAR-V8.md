# Publicar V8

Los cambios se aplican a las carpetas locales de Work. No se publican automáticamente desde este chat.

## Antes de publicar

Respaldar la base/volumen de Railway. No sustituir SQLite por un archivo de la computadora ni volver a ejecutar el cargador de demostración.

Si Railway sigue en V6, `app.maintenance` todavía no está disponible allí. Se puede crear una copia previa desde su consola con las librerías que ya tiene:

```bash
python - <<'PY'
from pathlib import Path
from datetime import datetime,timezone
from contextlib import closing
import os,sqlite3
from sqlalchemy.engine import make_url
from app.config import settings
url=make_url(settings.database_url)
if url.get_backend_name()!='sqlite':raise SystemExit('Usar respaldo de PostgreSQL')
source=Path(url.database).resolve()
if not source.is_file():raise SystemExit('No existe la base configurada')
directory=source.parent/'backups';directory.mkdir(exist_ok=True)
target=directory/('antes-v8-'+datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')+'.db')
fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as src:
    with closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
        assert dst.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
print('Copia verificada:',target)
PY
```

Conservar además una copia fuera del volumen según la política de respaldos. La copia contiene datos privados.

## Backend primero

Estas instrucciones incluyen V7 si todavía no se había subido:

```bash
cd /Users/rosmildolopes/Work/numen-crm-backend
git status --short
git add .env.example .gitignore README.md app tests OPERACION-V7.md PRUEBAS-V7.md CAMBIOS-V8.md PRUEBAS-V8.md
git commit -m "feat: agregar inscripciones, comisiones y biblioteca de emails V8"
git push origin main
```

Esperar al despliegue de Railway y comprobar `/health`. El arranque agrega tablas complementarias sin reemplazar las anteriores. Mantener las variables actuales y el volumen `/data`.

## Frontend después

```bash
cd /Users/rosmildolopes/Work/numen-crm-frontend
git status --short
git add README.md app components lib tests package.json package-lock.json next-env.d.ts OPERACION-V7.md PRUEBAS-V7.md CAMBIOS-V8.md PRUEBAS-V8.md
git commit -m "feat: renovar resumen, ventas, comunicaciones y notificaciones V8"
git push origin main
```

Esperar a Vercel. Mantener `NEXT_PUBLIC_API_URL` con la URL de Railway. No hacen falta credenciales Gmail para abrir la redacción en el navegador del usuario.

## Comprobación final

- Revisar Resumen y las tareas.
- Crear las comisiones reales en Cursos antes de seleccionarlas en ventas.
- Cargar las plantillas/carpetas reales en Comunicaciones y emails.
- Revisar un lead y su origen; preparar un borrador sin enviarlo si es una prueba.
- Revisar que las ventas anteriores mantengan su importe y que los datos faltantes aparezcan como “Sin completar”.

No cambiar `DEMO_MODE` ni habilitar servicios externos para esta actualización. No hay integración con campus.
