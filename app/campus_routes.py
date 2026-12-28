from fastapi import APIRouter,Depends,HTTPException
from pydantic import BaseModel,Field,model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from .database import get_db
from .config import settings
from .models import User,Course,CourseCohort,CampusCohortLink,Sale,Lead,CampusEnrollmentJob,CampusEnrollmentVerification
from .security import require,current_user,can
from . import campus
from .schemas import SaleOut

router=APIRouter(prefix='/api/campus')

@router.get('/status')
def status(user:User=Depends(require('courses.manage'))):
    error=campus.configuration_error()
    return {'enabled':settings.campus_integration_enabled,'demo_mode':settings.demo_mode,
        'configured':not error,'message':error or 'Configuración lista; comprobá el catálogo para verificar la conexión.',
        'source_id':settings.campus_source_id,'worker_enabled':settings.campus_worker_enabled}

@router.get('/catalog')
def catalog(user:User=Depends(require('courses.manage'))):
    error=campus.configuration_error()
    if error:raise HTTPException(502,error)
    items=campus.sync_catalog(force=True)
    if items is None:
        with campus.SessionLocal() as db:_,_,error=campus.catalog_snapshot(db)
        raise HTTPException(502,error)
    return {'courses':items}

@router.get('/mappings')
def mappings(db:Session=Depends(get_db),user:User=Depends(require('courses.manage'))):
    return {'courses':[{'id':c.id,'name':c.name,'campus_course_id':c.campus_course_id,'active':c.active} for c in db.scalars(select(Course).order_by(Course.name)).all()],
        'cohorts':[{'id':g.id,'course_id':g.course_id,'name':g.name,'active':g.active,
                   'campus_course_id':link.campus_course_id if (link:=db.get(CampusCohortLink,g.id)) else None}
                  for g in db.scalars(select(CourseCohort).order_by(CourseCohort.name)).all()]}

class LinkInput(BaseModel):
    course_id:int=Field(gt=0)
    cohort_id:int|None=Field(default=None,gt=0)
    campus_course_id:int|None=Field(default=None,gt=0)
    remove:bool=False
    @model_validator(mode='after')
    def explicit_action(self):
        if self.campus_course_id is None and not self.remove:raise ValueError('Seleccionar un curso del campus. Para quitar un vínculo usar la acción explícita de quitar.')
        if self.campus_course_id is not None and self.remove:raise ValueError('No se puede guardar y quitar un vínculo a la vez.')
        return self

@router.put('/mappings')
def set_mapping(body:LinkInput,db:Session=Depends(get_db),user:User=Depends(require('courses.manage'))):
    course=db.get(Course,body.course_id)
    if not course:raise HTTPException(404,'Curso CRM inexistente')
    cohort=db.get(CourseCohort,body.cohort_id) if body.cohort_id else None
    if body.cohort_id and (not cohort or cohort.course_id!=course.id):raise HTTPException(400,'La comisión no pertenece al curso CRM')
    if body.campus_course_id is not None:
        if not course.active or (cohort and not cohort.active):raise HTTPException(400,'Seleccionar un curso y una comisión activos en el CRM')
        try:remote=campus.catalog()
        except campus.IntegrationError as exc:raise HTTPException(502,exc.message) from None
        if not any(c['id']==body.campus_course_id for c in remote):raise HTTPException(400,'Seleccionar un curso disponible del catálogo del campus')
    if body.cohort_id is None:course.campus_course_id=str(body.campus_course_id) if body.campus_course_id else None
    else:
        link=db.get(CampusCohortLink,cohort.id)
        if body.campus_course_id is None:
            if link:db.delete(link)
        elif link:link.campus_course_id=body.campus_course_id
        else:db.add(CampusCohortLink(cohort_id=cohort.id,campus_course_id=body.campus_course_id))
    db.flush()
    recovered=campus.recover_unattempted(db,body.course_id,body.cohort_id) if not body.remove else 0
    db.commit();db.expire_all()
    persisted=(db.get(CampusCohortLink,body.cohort_id).campus_course_id if db.get(CampusCohortLink,body.cohort_id) else None) if body.cohort_id else db.get(Course,body.course_id).campus_course_id
    actual=int(persisted) if persisted else None
    if actual!=body.campus_course_id:raise HTTPException(409,'No se pudo comprobar el vínculo guardado. Volvé a cargar la pantalla.')
    return {'ok':True,'mapping':{'course_id':body.course_id,'cohort_id':body.cohort_id,'campus_course_id':actual},
            'recovered':recovered,'message':'Vínculo guardado y comprobado. Las solicitudes ya enviadas conservan su destino original.'}

@router.get('/operations')
def operations(db:Session=Depends(get_db),user:User=Depends(require('courses.manage'))):
    items,checked,error=campus.catalog_snapshot(db)
    jobs=db.scalars(select(CampusEnrollmentJob).order_by(CampusEnrollmentJob.sale_id.desc()).limit(100)).all()
    return {'worker_enabled':settings.campus_worker_enabled,'catalog':items,'catalog_checked_at':checked,'catalog_error':error,
            'jobs':[{'sale_id':j.sale_id,'status':j.status,'attempts':j.attempts,'error':j.error,
                     'next_attempt_at':j.next_attempt_at,'campus_course_id':j.campus_course_id,
                     'verification':{'status':j.verification.status,'error':j.verification.error,'verified_at':j.verification.verified_at} if j.verification else None} for j in jobs]}

@router.get('/sales/{sale_id}/preflight')
def preflight(sale_id:int,db:Session=Depends(get_db),user:User=Depends(current_user)):
    sale=db.get(Sale,sale_id)
    if not sale:raise HTTPException(404,'Venta inexistente')
    lead=db.get(Lead,sale.lead_id)
    if not (can(user,'sales.manage') or can(user,'sales.read') or (can(user,'sales.own') and lead.assigned_to_id==user.id)):
        raise HTTPException(403,'Sin permiso')
    return campus.preflight(db,sale)

@router.post('/sales/{sale_id}/verify',response_model=SaleOut)
def verify(sale_id:int,db:Session=Depends(get_db),user:User=Depends(require('sales.manage'))):
    sale=db.get(Sale,sale_id)
    if not sale:raise HTTPException(404,'Venta inexistente')
    job=db.get(CampusEnrollmentJob,sale_id)
    if not job or job.status!='synced':raise HTTPException(409,'Primero completar la inscripción al campus')
    campus.verify_sale(sale_id,manual=True)
    db.expire_all();db.refresh(sale);return sale

@router.post('/sales/{sale_id}/retry',response_model=SaleOut)
def retry(sale_id:int,db:Session=Depends(get_db),user:User=Depends(require('sales.manage'))):
    sale=db.get(Sale,sale_id)
    if not sale:raise HTTPException(404,'Venta inexistente')
    if sale.status!='confirmed':raise HTTPException(409,'Confirmar la venta antes de solicitar una inscripción')
    campus.enqueue(db,sale);db.commit()
    try:campus.dispatch_sale(sale_id,manual=True)
    except Exception:
        # The durable job remains recoverable after a process/storage failure.
        import logging
        logging.exception('La inscripción sigue pendiente de recuperación')
    db.expire_all();db.refresh(sale);return sale
