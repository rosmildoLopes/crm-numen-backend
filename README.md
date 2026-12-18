# Academia Numen CRM V8

Tareas en Resumen, origen y borradores Gmail en Leads, plantillas por carpetas, comunicaciones unificadas, detalle de inscripciones, comisiones de cursada y notificaciones visibles.

- [Funciones y límites V8](CAMBIOS-V8.md)
- [Operación y respaldo](OPERACION-V7.md)

```bash
python -m pip install -r requirements.txt
python -m pytest -q
python -m uvicorn app.main:app --reload
```

Conservar `.env` y la base existente. Las tablas V8 son aditivas. Publicar primero el backend y luego el frontend. No hay nuevas variables obligatorias ni carga automática de ejemplos.
