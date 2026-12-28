"""Durable enrollment delivery: payment commits first, then the campus is contacted.

Only jobs explicitly created for confirmed sales are processed. Historical demo
outbox messages are never swept or interpreted as enrollment requests.
"""
from datetime import datetime,timedelta,timezone
import logging
import secrets
import json
from urllib.parse import urlsplit
import httpx
from pydantic import BaseModel,EmailStr,Field,ValidationError
from sqlalchemy import select,update,or_
from sqlalchemy.exc import IntegrityError
from .config import settings
from .database import SessionLocal
from .models import (CampusEnrollmentJob,CampusCohortLink,Sale,SaleDetails,Course,Lead,Outbox,Activity,
                     CourseCohort,CampusEnrollmentVerification,CampusCatalogSnapshot,Notification,User)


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
    if response.status_code==404:
        if method=='GET' and '/enrollments/' in path:
            raise IntegrationError('El campus no encontró el comprobante o necesita actualizar la ruta de verificación. La inscripción no se recreará.')
        raise IntegrationError('No se encontró la ruta del catálogo en el campus. Revisar su dominio y la versión de la integración.')
    if response.status_code>=300:raise IntegrationError('El campus rechazó la solicitud. Revisar el vínculo del curso y la versión de la integración.')
    try:return response.json()
    except ValueError:raise IntegrationError('El campus devolvió una respuesta inválida. Se puede reintentar la misma operación.',True) from None


def catalog():
    value=campus_request('GET','/integrations/crm/courses')
    if not isinstance(value,dict) or not isinstance(value.get('courses'),list):raise IntegrationError('El catálogo del campus tiene un formato inválido.')
    courses=value['courses']
    if any(not isinstance(c,dict) or not isinstance(c.get('id'),int) or c['id']<=0 or not isinstance(c.get('titulo'),str) for c in courses):raise IntegrationError('El catálogo del campus tiene un formato inválido.')
    return courses


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def catalog_snapshot(db):
    row=db.get(CampusCatalogSnapshot,1)
    if not row or row.api_url!=settings.campus_api_url.rstrip('/') or row.source_id!=settings.campus_source_id:
        return [],None,'Catálogo pendiente de comprobar.'
    return json.loads(row.payload),row.checked_at,row.error


def sync_catalog(force=False):
    """Mirror the catalogue by remote IDs; never infer links from course names."""
    if configuration_error():return None
    now=datetime.now(timezone.utc)
    with SessionLocal() as db:
        row=db.get(CampusCatalogSnapshot,1)
        same=bool(row and row.api_url==settings.campus_api_url.rstrip('/') and row.source_id==settings.campus_source_id)
        if not force and same and utc(row.next_attempt_at)>now:return None
    error=''
    try:items=catalog()
    except IntegrationError as exc:items=None;error=exc.message
    with SessionLocal() as db:
        row=db.get(CampusCatalogSnapshot,1)
        if row is None:
            row=CampusCatalogSnapshot(id=1);db.add(row)
            try:db.flush()
            except IntegrityError:
                db.rollback();row=db.get(CampusCatalogSnapshot,1)
        if row.api_url!=settings.campus_api_url.rstrip('/') or row.source_id!=settings.campus_source_id:
            row.payload='[]';row.checked_at=None
        row.api_url=settings.campus_api_url.rstrip('/');row.source_id=settings.campus_source_id
        row.error=error;row.next_attempt_at=now+timedelta(seconds=max(60,settings.campus_catalog_seconds) if not error else 60)
        if items is not None:row.payload=json.dumps(items,ensure_ascii=False);row.checked_at=now
        db.commit()
    return items


def attention(db,job,kind,message):
    """One internal notice per sale and incident type, with no email delivery."""
    sale=db.get(Sale,job.sale_id);lead=db.get(Lead,sale.lead_id)
    users=db.scalars(select(User).where(User.active.is_(True))).all()
    ids={u.id for u in users if u.role in {'super_admin','admin','direccion_administrativa','supervisor_ventas'} or u.id==lead.assigned_to_id}
    for uid in ids:
        key=f'campus:{kind}:{sale.id}'
        if not db.scalar(select(Notification.id).where(Notification.user_id==uid,Notification.event_key==key)):
            db.add(Notification(user_id=uid,lead_id=lead.id,event_key=key,title='Inscripción al campus: requiere revisión',message=f'Venta #{sale.id}. {message}'))


def preflight(db,sale):
    details=db.get(SaleDetails,sale.id);lead=db.get(Lead,sale.lead_id)
    course=db.get(Course,sale.course_id);cohort_id=details.cohort_id if details else None
    target=None;issues=[];warnings=[]
    if not course or not course.active:issues.append('El curso del CRM está inactivo o no existe.')
    group=db.get(CourseCohort,cohort_id) if cohort_id else None
    if cohort_id and (not group or not group.active or group.course_id!=sale.course_id):issues.append('Revisar la comisión de cursada del CRM.')
    try:target=target_course(db,sale,cohort_id)
    except IntegrationError as exc:issues.append(exc.message)
    email=(details.enrollment_email if details and details.enrollment_email else lead.email).strip().lower()
    try:EnrollmentPayload(external_sale_id=f'sale-{sale.id}',course_id=target or 1,email=email,nombre=f'{lead.first_name} {lead.last_name}'.strip())
    except ValidationError:issues.append('Revisar el nombre y el email de inscripción.')
    error=configuration_error()
    if error:issues.append(error)
    items,checked,catalog_error=catalog_snapshot(db)
    remote=next((x for x in items if x['id']==target),None)
    fresh=checked and datetime.now(timezone.utc)-utc(checked)<timedelta(seconds=max(60,settings.campus_catalog_seconds)*2) and not catalog_error
    if fresh and target and not remote:issues.append('El curso vinculado ya no está disponible en el campus; revisar el vínculo.')
    if not fresh:warnings.append('El catálogo no está actualizado; la disponibilidad se comprobará al enviar.')
    return {'ready':not issues,'issues':issues,'warnings':warnings,'campus_course_id':target,
            'course_title':remote['titulo'] if remote else '', 'campus_cohort':remote.get('comision') if remote else None,
            'crm_cohort':group.name if group else None,'worker_enabled':settings.campus_worker_enabled}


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

class VerifiedResult(CampusResult):
    verified: bool
    email: EmailStr
    course_title: str
    comision_id: int|None
    comision: str|None


def dispatch_sale(sale_id,manual=False):
    if settings.campus_worker_enabled and not configuration_error():sync_catalog()
    now=datetime.now(timezone.utc);token=secrets.token_hex(24)
    with SessionLocal() as db:
        job=db.get(CampusEnrollmentJob,sale_id)
        if not job or job.status=='synced':return False
        # A lease serializes confirmation, retries and multiple workers.
        condition=CampusEnrollmentJob.status.in_(['pending','retry','blocked','processing']) if manual else CampusEnrollmentJob.status.in_(['pending','retry','processing'])
        claimed=db.execute(update(CampusEnrollmentJob).where(CampusEnrollmentJob.sale_id==sale_id,condition,
            or_(CampusEnrollmentJob.lease_until.is_(None),CampusEnrollmentJob.lease_until<=now),
            True if manual else CampusEnrollmentJob.next_attempt_at<=now,
            ).values(status='processing',lease_token=token,lease_until=now+timedelta(seconds=90)).execution_options(synchronize_session=False)).rowcount
        if not claimed:db.rollback();return False
        db.commit();db.refresh(job)
        try:
            error=configuration_error()
            if error:raise IntegrationError(error)
            sale=db.get(Sale,sale_id)
            if not sale or sale.status!='confirmed':raise IntegrationError('La venta no está confirmada.')
            if job.attempts==0:
                details=db.get(SaleDetails,sale.id);lead=db.get(Lead,sale.lead_id)
                job.email=(details.enrollment_email if details and details.enrollment_email else lead.email).strip().lower()
                job.student_name=f'{lead.first_name} {lead.last_name}'.strip()
                job.cohort_id=details.cohort_id if details else None
                prepared=preflight(db,sale)
                if not prepared['ready']:raise IntegrationError(' '.join(prepared['issues']))
            if job.api_url and (job.api_url!=settings.campus_api_url.rstrip('/') or job.source_id!=settings.campus_source_id):
                raise IntegrationError('Cambió el destino o el origen de una solicitud ya preparada; revisar la configuración antes de reintentar.')
            if job.campus_course_id is None:job.campus_course_id=target_course(db,sale,job.cohort_id)
            items,checked,catalog_error=catalog_snapshot(db)
            remote=next((x for x in items if x['id']==job.campus_course_id),None)
            if checked and not catalog_error and datetime.now(timezone.utc)-utc(checked)<timedelta(seconds=max(60,settings.campus_catalog_seconds)*2) and not remote:
                raise IntegrationError('El curso vinculado ya no está disponible en el campus; revisar el vínculo.')
            verification=db.get(CampusEnrollmentVerification,sale_id)
            if verification is None:
                verification=CampusEnrollmentVerification(sale_id=sale_id)
                db.add(verification)
            if job.attempts==0:
                verification.expected_cohort_id=remote.get('comision_id') if remote else None
                verification.expected_cohort_known=bool(remote)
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
            attention(db,job,'delivery',job.error)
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
            job.status='retry' if error.retry else 'blocked';job.error=error.message
            job.next_attempt_at=datetime.now(timezone.utc)+timedelta(seconds=min(3600,60*2**min(job.attempts,6)))
            if not error.retry or job.attempts>=5:attention(db,job,'delivery',job.error)
        else:
            job.status='synced';job.error='';job.campus_user_id=result.user_id;job.campus_enrollment_id=result.enrollment_id
            job.student_created=result.student_created;job.synced_at=datetime.now(timezone.utc)
            sale=db.get(Sale,sale_id)
            db.add(Activity(lead_id=sale.lead_id,action='campus_enrollment_synced',detail=f'Venta {sale_id}: inscripción {result.enrollment_id} en curso campus {result.course_id}'))
            verification=db.get(CampusEnrollmentVerification,sale_id)
            if verification:
                verification.status='pending';verification.error='';verification.next_attempt_at=datetime.now(timezone.utc)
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
            CampusEnrollmentJob.next_attempt_at<=now,
            or_(CampusEnrollmentJob.lease_until.is_(None),CampusEnrollmentJob.lease_until<=now)).order_by(CampusEnrollmentJob.sale_id).limit(5)).all()
    return process_ids(ids,dispatch_sale)


def process_ids(ids,operation):
    count=0
    for sale_id in ids:
        try:count+=bool(operation(sale_id))
        except Exception:logging.exception('La solicitud campus %s quedó pendiente de recuperación',sale_id)
    return count


def recover_unattempted(db,course_id=None,cohort_id=None):
    """Only unblock unsent jobs whose local configuration has now been corrected."""
    if configuration_error():return 0
    stmt=select(CampusEnrollmentJob).join(Sale,Sale.id==CampusEnrollmentJob.sale_id).where(
        CampusEnrollmentJob.status=='blocked',CampusEnrollmentJob.attempts==0,Sale.status=='confirmed')
    if course_id is not None:stmt=stmt.where(Sale.course_id==course_id)
    if cohort_id is not None:stmt=stmt.where(CampusEnrollmentJob.cohort_id==cohort_id)
    jobs=db.scalars(stmt.order_by(CampusEnrollmentJob.sale_id).limit(50)).all();count=0
    for job in jobs:
        sale=db.get(Sale,job.sale_id)
        if preflight(db,sale)['ready']:
            job.status='pending';job.error='';job.campus_course_id=None;job.next_attempt_at=datetime.now(timezone.utc)
            event=db.get(Outbox,job.outbox_id)
            if event:event.status='queued'
            count+=1
    return count


def verify_sale(sale_id,manual=False):
    """Read-only remote verification. Never provision again to repair a missing receipt."""
    if configuration_error():return False
    token=secrets.token_hex(24);now=datetime.now(timezone.utc)
    with SessionLocal() as db:
        job=db.get(CampusEnrollmentJob,sale_id)
        if not job or job.status!='synced':return False
        record=db.get(CampusEnrollmentVerification,sale_id)
        if record is None:
            record=CampusEnrollmentVerification(sale_id=sale_id);db.add(record)
            try:db.commit()
            except IntegrityError:db.rollback()
            record=db.get(CampusEnrollmentVerification,sale_id)
        if record.status in {'verified','blocked'} and not manual:return False
        claimed=db.execute(update(CampusEnrollmentVerification).where(CampusEnrollmentVerification.sale_id==sale_id,
            or_(CampusEnrollmentVerification.lease_until.is_(None),CampusEnrollmentVerification.lease_until<=now),
            True if manual else CampusEnrollmentVerification.next_attempt_at<=now).values(
                lease_token=token,lease_until=now+timedelta(seconds=90),status='processing').execution_options(synchronize_session=False)).rowcount
        if not claimed:db.rollback();return False
        db.commit();db.refresh(record)
        snapshot={'api_url':job.api_url,'source':job.source_id,'course':job.campus_course_id,'email':job.email,
                  'user':job.campus_user_id,'enrollment':job.campus_enrollment_id,'cohort':record.expected_cohort_id,
                  'cohort_known':record.expected_cohort_known}
    error=None;result=None
    try:
        if snapshot['api_url']!=settings.campus_api_url.rstrip('/') or snapshot['source']!=settings.campus_source_id:
            raise IntegrationError('Cambió el destino de una inscripción; requiere revisión antes de verificar.')
        result=VerifiedResult.model_validate(campus_request('GET',f'/integrations/crm/enrollments/sale-{sale_id}',source=snapshot['source']))
        if (not result.verified or result.external_sale_id!=f'sale-{sale_id}' or result.course_id!=snapshot['course']
            or result.user_id!=snapshot['user'] or result.enrollment_id!=snapshot['enrollment'] or str(result.email).lower()!=snapshot['email'].lower()
            or ((snapshot['cohort_known'] or snapshot['cohort'] is not None) and result.comision_id!=snapshot['cohort'])):
            raise IntegrationError('El alumno, curso o comisión del campus no coincide con la solicitud; requiere revisión.')
    except ValidationError:error=IntegrationError('El campus necesita actualizar la respuesta de verificación; la inscripción se conserva.')
    except IntegrationError as exc:error=exc
    with SessionLocal() as db:
        changed=db.execute(update(CampusEnrollmentVerification).where(CampusEnrollmentVerification.sale_id==sale_id,
            CampusEnrollmentVerification.lease_token==token).values(lease_until=datetime.now(timezone.utc)+timedelta(seconds=30)).execution_options(synchronize_session=False)).rowcount
        if not changed:db.rollback();return False
        record=db.get(CampusEnrollmentVerification,sale_id);job=db.get(CampusEnrollmentJob,sale_id)
        record.attempts+=1;record.lease_token='';record.lease_until=None
        if error:
            record.status='retry' if error.retry else 'blocked';record.error=error.message
            record.next_attempt_at=datetime.now(timezone.utc)+timedelta(seconds=min(3600,60*2**min(record.attempts,6)))
            if not error.retry or record.attempts>=5:attention(db,job,'verification',record.error)
        else:
            was_verified=record.verified_at is not None
            record.status='verified';record.error='';record.course_title=result.course_title
            record.campus_cohort_id=result.comision_id;record.campus_cohort_name=result.comision or ''
            record.verified_at=datetime.now(timezone.utc)
            if not was_verified:
                sale=db.get(Sale,sale_id)
                db.add(Activity(lead_id=sale.lead_id,action='campus_enrollment_verified',detail=f'Venta {sale_id}: alumno, inscripción y destino verificados en el campus.'))
        db.commit()
    return error is None


def run_cycle():
    if configuration_error():return {'enrolled':0,'verified':0,'recovered':0}
    sync_catalog()
    with SessionLocal() as db:
        recovered=recover_unattempted(db);db.commit()
    enrolled=run_pending()
    now=datetime.now(timezone.utc)
    with SessionLocal() as db:
        ids=db.scalars(select(CampusEnrollmentJob.sale_id).outerjoin(CampusEnrollmentVerification).where(
            CampusEnrollmentJob.status=='synced',or_(CampusEnrollmentVerification.sale_id.is_(None),
            (CampusEnrollmentVerification.status.in_(['pending','retry','processing']) &
             (CampusEnrollmentVerification.next_attempt_at<=now) &
             or_(CampusEnrollmentVerification.lease_until.is_(None),CampusEnrollmentVerification.lease_until<=now))))
            .order_by(CampusEnrollmentJob.sale_id).limit(5)).all()
    verified=process_ids(ids,verify_sale)
    return {'enrolled':enrolled,'verified':verified,'recovered':recovered}
