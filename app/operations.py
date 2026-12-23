"""Account maintenance and read-only operational checks. No external calls."""
from datetime import datetime,timezone
from urllib.parse import urlsplit
from fastapi import APIRouter,Depends,HTTPException
from pydantic import BaseModel,Field,model_validator
from sqlalchemy import select,update,func
from sqlalchemy.orm import Session
from .config import settings
from .database import get_db
from .models import User,UserSessionVersion,SecurityAudit,Lead,Course,CommercialTask
from .security import current_user,require,hash_password,verify_password

router=APIRouter(prefix='/api')

class PasswordChange(BaseModel):
    current_password:str=Field(min_length=1,max_length=1024)
    new_password:str=Field(min_length=12,max_length=1024)
    @model_validator(mode='after')
    def different(self):
        if self.current_password==self.new_password:raise ValueError('Elegí una contraseña diferente')
        if not self.new_password.strip():raise ValueError('La contraseña no puede estar vacía')
        return self

class PasswordReset(BaseModel):
    new_password:str=Field(min_length=12,max_length=1024)
    @model_validator(mode='after')
    def nonblank(self):
        if not self.new_password.strip():raise ValueError('La contraseña no puede estar vacía')
        return self

def revoke_sessions(db,user_id,actor_id,action):
    # SQLite serializes writes; the increment itself also stays atomic on other engines.
    changed=db.execute(update(UserSessionVersion).where(UserSessionVersion.user_id==user_id)
        .values(version=UserSessionVersion.version+1)).rowcount
    if not changed:db.add(UserSessionVersion(user_id=user_id,version=1))
    db.add(SecurityAudit(actor_id=actor_id,target_id=user_id,action=action))

@router.post('/auth/change-password')
def change_password(body:PasswordChange,db:Session=Depends(get_db),user:User=Depends(current_user)):
    if not verify_password(body.current_password,user.password_hash):raise HTTPException(400,'La contraseña actual no coincide')
    user.password_hash=hash_password(body.new_password)
    revoke_sessions(db,user.id,user.id,'password_changed')
    db.commit()
    return {'ok':True,'message':'Contraseña actualizada. Ingresá nuevamente en todos tus dispositivos.'}

@router.post('/auth/revoke-sessions')
def end_sessions(db:Session=Depends(get_db),user:User=Depends(current_user)):
    revoke_sessions(db,user.id,user.id,'sessions_revoked');db.commit()
    return {'ok':True}

@router.post('/users/{id}/reset-password')
def reset_password(id:int,body:PasswordReset,db:Session=Depends(get_db),user:User=Depends(require('users.manage'))):
    target=db.get(User,id)
    if not target:raise HTTPException(404,'Usuario inexistente')
    if target.role=='super_admin' and user.role!='super_admin':raise HTTPException(403,'No autorizado')
    if id==user.id:raise HTTPException(409,'Usá Mi cuenta para cambiar tu propia contraseña')
    target.password_hash=hash_password(body.new_password)
    revoke_sessions(db,id,user.id,'password_reset_by_admin');db.commit()
    return {'ok':True,'message':'Contraseña restablecida. Las sesiones anteriores quedaron cerradas.'}

@router.get('/operations/status')
def operations_status(db:Session=Depends(get_db),user:User=Depends(require('users.manage'))):
    checks=[]
    def check(key,label,status,detail):checks.append(dict(key=key,label=label,status=status,detail=detail))
    counts={model.__tablename__:db.scalar(select(func.count()).select_from(model)) for model in [User,Course,Lead,CommercialTask]}
    check('database','Base de datos','ok','Conexión disponible. Las copias de seguridad se verifican con la herramienta de mantenimiento.')
    secret_ok=len(settings.jwt_secret)>=32 and settings.jwt_secret not in {'development-only-change-this-secret','REPLACE_WITH_RANDOM_SECRET_AT_LEAST_32_CHARACTERS'}
    check('secret','Clave de sesiones','ok' if secret_ok else 'warning','Configurada.' if secret_ok else 'Reemplazar JWT_SECRET por una clave aleatoria de al menos 32 caracteres.')
    origins=[x.strip() for x in settings.cors_origins.split(',') if x.strip()]
    def valid_origin(value):
        try:
            parsed=urlsplit(value)
            return value!='*' and parsed.scheme in {'http','https'} and bool(parsed.netloc) and not parsed.username and not parsed.path and not parsed.query and not parsed.fragment and '=' not in value
        except ValueError:return False
    valid=bool(origins) and all(valid_origin(x) for x in origins)
    check('cors','Conexión del frontend','ok' if valid else 'warning','Orígenes definidos.' if valid else 'Revisar CORS_ORIGINS: usar solo direcciones completas, sin barra final ni nombre de variable.')
    parsed=urlsplit(settings.public_crm_url)
    check('public_url','Dirección pública del CRM','ok' if parsed.scheme in {'http','https'} and parsed.netloc else 'pending','Configurada.' if parsed.netloc else 'Definir PUBLIC_CRM_URL antes de activar secuencias.')
    check('demo','Modo de demostración','active' if settings.demo_mode else 'disabled','Activo: no se ejecutan envíos ni IA externa.' if settings.demo_mode else 'Desactivado. Revisar autorizaciones antes de habilitar servicios.')
    smtp_ready=bool(settings.smtp_host and settings.smtp_from and (not settings.smtp_user or settings.smtp_password))
    check('email','Correo','disabled' if not settings.email_delivery_enabled else 'ok' if smtp_ready else 'warning',
          'Envíos desactivados. Falta validar un proveedor real.' if not settings.email_delivery_enabled else 'Configuración presente; entrega real pendiente de validación.' if smtp_ready else 'Faltan datos SMTP.')
    check('whatsapp','WhatsApp','pending','Proveedor e integración pendientes. El registro manual de contactos está disponible.')
    from .campus import configuration_error
    campus_error=configuration_error()
    check('campus','Inscripciones al campus','disabled' if settings.demo_mode or not settings.campus_integration_enabled else 'warning' if campus_error else 'ok',campus_error or 'Conexión configurada. Verificar catálogo y vínculos antes de confirmar ventas.')
    check('payments','Pagos','pending','Confirmación manual disponible. No hay verificación bancaria automática.')
    unassigned=db.scalar(select(func.count()).select_from(Lead).where(Lead.assigned_to_id.is_(None),Lead.status.notin_(['compro','no_compro'])))
    overdue=db.scalar(select(func.count()).select_from(CommercialTask).where(CommercialTask.status=='pending',CommercialTask.due_at<=datetime.now(timezone.utc)))
    return {'version':'10.0.0','demo_mode':settings.demo_mode,'checks':checks,'counts':counts,'unassigned_leads':unassigned,'overdue_tasks':overdue}
