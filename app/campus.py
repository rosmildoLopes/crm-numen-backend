"""Durable enrollment delivery: payment commits first, then the campus is contacted.

Only jobs explicitly created for confirmed sales are processed. Historical demo
outbox messages are never swept or interpreted as enrollment requests.
"""
from datetime import datetime,timedelta,timezone
import logging
import secrets
from urllib.parse import urlsplit
import httpx
from pydantic import BaseModel,EmailStr,Field,ValidationError
from sqlalchemy import select,update,or_
from .config import settings
from .database import SessionLocal
from .models import CampusEnrollmentJob,CampusCohortLink,Sale,SaleDetails,Course,Lead,Outbox,Activity


class IntegrationError(Exception):
    def __init__(self,message,retry=False):self.message=message;self.retry=retry


def configuration_error():
    if settings.demo_mode:return 'Modo demostración: no se crean alumnos ni inscripciones externas.'
    if not settings.campus_integration_enabled:return 'Integración con el campus desactivada.'
    try:
        u=urlsplit(settings.campus_api_url)
        if not u.netloc or u.username or u.password or u.query or u.fragment or u.path not in {'','/'}:raise ValueError()
        if u.scheme!='https' and not (u.scheme=='http' and u.hostname in {'localhost','127.0.0.1','::1'}):raise ValueError()
    except ValueError:return 'Revisar CAMPUS_API_URL: usar HTTPS o una dirección local de prueba.'
    if len(settings.campus_api_key)<32:return 'Falta una clave de integración de al menos 32 caracteres.'
    source=settings.campus_source_id
    if not source or len(source)>80 or not all(c.isascii() and (c.isalnum() or c in '-_') for c in source):return 'Definir un CAMPUS_SOURCE_ID estable para esta instalación.'
    return ''


def campus_request(method,path,payload=None,source=None):
    error=configuration_error()
    if error:raise IntegrationError(error)
    headers={'X-CRM-Key':settings.campus_api_key,'X-CRM-Source':source or settings.campus_source_id}
    try:
        with httpx.Client(timeout=httpx.Timeout(12,connect=4),follow_redirects=False,trust_env=False) as client:
            response=client.request(method,settings.campus_api_url.rstrip('/')+path,headers=headers,json=payload)
    except httpx.HTTPError:raise IntegrationError('No se pudo contactar con el campus. Se puede reintentar sin duplicar la inscripción.',True) from None
    if response.status_code in {408,425,429} or response.status_code>=500:
        raise IntegrationError('El campus no está disponible temporalmente. Se reintentará la misma operación.',True)
    if response.status_code in {401,403}:raise IntegrationError('El campus rechazó la credencial o el origen. Revisar la configuración en ambos servicios.')
    if response.status_code==409:raise IntegrationError('El campus requiere revisión: comprobar curso publicado, cuenta activa de alumno y posibles conflictos de una inscripción anterior.')
    if response.status_code>=300:raise IntegrationError('El campus rechazó la solicitud. Revisar el vínculo del curso y la versión de la integración.')
    try:return response.json()
    except ValueError:raise IntegrationError('El campus devolvió una respuesta inválida. Se puede reintentar la misma operación.',True) from None


def catalog():
    value=campus_request('GET','/integrations/crm/courses')
    if not isinstance(value,dict) or not isinstance(value.get('courses'),list):raise IntegrationError('El catálogo del campus tiene un formato inválido.')
    courses=value['courses']
    if any(not isinstance(c,dict) or not isinstance(c.get('id'),int) or c['id']<=0 or not isinstance(c.get('titulo'),str) for c in courses):raise IntegrationError('El catálogo del campus tiene un formato inválido.')
    return courses


def target_course(db,sale,cohort_id):
    if cohort_id:
        link=db.get(CampusCohortLink,cohort_id)
        if not link:raise IntegrationError('Falta vincular esta comisión de cursada con un curso del campus.')
        return link.campus_course_id
    course=db.get(Course,sale.course_id)
    try:
        value=int(course.campus_course_id) if course and course.campus_course_id else 0
    except ValueError:value=0
    if value<=0:raise IntegrationError('Falta vincular el curso del CRM con su curso del campus.')
    return value


def enqueue(db,sale,outbox_id=None):
    job=db.get(CampusEnrollmentJob,sale.id)
    if job:return job
    if sale.status!='confirmed':raise IntegrationError('Solo se inscriben ventas confirmadas.')
    details=db.get(SaleDetails,sale.id);lead=db.get(Lead,sale.lead_id)
    email=(details.enrollment_email if details and details.enrollment_email else lead.email).strip().lower()
    if outbox_id is None:
        event=Outbox(lead_id=lead.id,kind='campus_enrollment_pending',recipient=email,
            subject='Inscripción solicitada al campus',body=f'Venta {sale.id} confirmada. Solicitud de inscripción controlada por integración.')
        db.add(event);db.flush();outbox_id=event.id
    job=CampusEnrollmentJob(sale_id=sale.id,outbox_id=outbox_id,email=email,
        student_name=f'{lead.first_name} {lead.last_name}'.strip(),cohort_id=details.cohort_id if details else None)
    db.add(job);db.flush()
    return job


class EnrollmentPayload(BaseModel):
    external_sale_id: str
    course_id: int=Field(gt=0)
    email: EmailStr
    nombre: str=Field(min_length=1,max_length=255)

class CampusResult(BaseModel):
    external_sale_id: str
    course_id: int=Field(gt=0)
    user_id: int=Field(gt=0)
    enrollment_id: int=Field(gt=0)
    student_created: bool


def dispatch_sale(sale_id,manual=False):
    now=datetime.now(timezone.utc);token=secrets.token_hex(24)
    with SessionLocal() as db:
        job=db.get(CampusEnrollmentJob,sale_id)
        if not job or job.status=='synced':return False
        # A lease serializes confirmation, retries and multiple workers.
        condition=CampusEnrollmentJob.status.in_(['pending','retry','blocked','processing']) if manual else CampusEnrollmentJob.status.in_(['pending','retry','processing'])
        claimed=db.execute(update(CampusEnrollmentJob).where(CampusEnrollmentJob.sale_id==sale_id,condition,
            or_(CampusEnrollmentJob.lease_until.is_(None),CampusEnrollmentJob.lease_until<=now),
            True if manual else CampusEnrollmentJob.next_attempt_at<=now,
            True if manual else or_(CampusEnrollmentJob.attempts<5,CampusEnrollmentJob.status=='processing')).values(status='processing',lease_token=token,lease_until=now+timedelta(seconds=90)).execution_options(synchronize_session=False)).rowcount
        if not claimed:db.rollback();return False
        db.commit();db.refresh(job)
        try:
            error=configuration_error()
            if error:raise IntegrationError(error)
            sale=db.get(Sale,sale_id)
            if not sale or sale.status!='confirmed':raise IntegrationError('La venta no está confirmada.')
            if job.api_url and (job.api_url!=settings.campus_api_url.rstrip('/') or job.source_id!=settings.campus_source_id):
                raise IntegrationError('Cambió el destino o el origen de una solicitud ya preparada; revisar la configuración antes de reintentar.')
            if job.campus_course_id is None:job.campus_course_id=target_course(db,sale,job.cohort_id)
            payload=EnrollmentPayload(external_sale_id=f'sale-{sale_id}',course_id=job.campus_course_id,email=job.email,nombre=job.student_name)
            job.source_id=settings.campus_source_id;job.api_url=settings.campus_api_url.rstrip('/')
            job.attempts+=1
            # Freeze destination and payload before network I/O: an accepted but
            # lost response always retries with exactly the same event and data.
            db.commit()
            prepared_source=job.source_id
        except (IntegrationError,ValidationError) as exc:
            job.status='blocked';job.error=exc.message if isinstance(exc,IntegrationError) else 'Revisar el nombre y el email de inscripción de la venta.'
            job.lease_token='';job.lease_until=None
            event=db.get(Outbox,job.outbox_id)
            if event:event.status='review'
            db.commit();return False
    result=None;error=None
    try:
        result=CampusResult.model_validate(campus_request('POST','/integrations/crm/enrollments',payload.model_dump(mode='json'),source=prepared_source))
        if result.external_sale_id!=payload.external_sale_id or result.course_id!=payload.course_id:
            raise IntegrationError('La respuesta no coincide con la venta y el curso solicitados. Requiere revisión.',True)
    except ValidationError:error=IntegrationError('El campus devolvió datos incompletos. Se reintentará con el mismo identificador.',True)
    except IntegrationError as exc:error=exc
    except Exception:
        logging.exception('Error procesando una respuesta de integración con campus')
        error=IntegrationError('Respuesta inesperada del campus. Reintentar la misma operación.',True)
    with SessionLocal() as db:
        fenced=db.execute(update(CampusEnrollmentJob).where(CampusEnrollmentJob.sale_id==sale_id,CampusEnrollmentJob.lease_token==token).values(lease_until=datetime.now(timezone.utc)+timedelta(seconds=30)).execution_options(synchronize_session=False)).rowcount
        if not fenced:db.rollback();return False
        job=db.get(CampusEnrollmentJob,sale_id)
        if error:
            job.status='retry' if error.retry and job.attempts<5 else 'blocked';job.error=error.message
            job.next_attempt_at=datetime.now(timezone.utc)+timedelta(seconds=min(3600,60*2**min(job.attempts,5)))
        else:
            job.status='synced';job.error='';job.campus_user_id=result.user_id;job.campus_enrollment_id=result.enrollment_id
            job.student_created=result.student_created;job.synced_at=datetime.now(timezone.utc)
            sale=db.get(Sale,sale_id)
            db.add(Activity(lead_id=sale.lead_id,action='campus_enrollment_synced',detail=f'Venta {sale_id}: inscripción {result.enrollment_id} en curso campus {result.course_id}'))
        job.lease_token='';job.lease_until=None
        event=db.get(Outbox,job.outbox_id)
        if event:event.status='completed' if job.status=='synced' else 'queued' if job.status=='retry' else 'review'
        db.commit()
    return error is None


def run_pending():
    if configuration_error():return 0
    now=datetime.now(timezone.utc)
    with SessionLocal() as db:
        ids=db.scalars(select(CampusEnrollmentJob.sale_id).where(CampusEnrollmentJob.status.in_(['pending','retry','processing']),
            CampusEnrollmentJob.next_attempt_at<=now,or_(CampusEnrollmentJob.attempts<5,CampusEnrollmentJob.status=='processing'),
            or_(CampusEnrollmentJob.lease_until.is_(None),CampusEnrollmentJob.lease_until<=now)).order_by(CampusEnrollmentJob.sale_id).limit(5)).all()
    return sum(bool(dispatch_sale(id)) for id in ids)
