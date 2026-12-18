from fastapi import APIRouter,Depends,HTTPException
from pydantic import BaseModel,Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from .database import get_db
from .config import settings
from .models import User,Course,CourseCohort,CampusCohortLink,Sale
from .security import require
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
    try:return {'courses':campus.catalog()}
    except campus.IntegrationError as exc:raise HTTPException(502,exc.message) from None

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

@router.put('/mappings')
def set_mapping(body:LinkInput,db:Session=Depends(get_db),user:User=Depends(require('courses.manage'))):
    if body.campus_course_id is not None:
        try:remote=campus.catalog()
        except campus.IntegrationError as exc:raise HTTPException(502,exc.message) from None
        if not any(c['id']==body.campus_course_id for c in remote):raise HTTPException(400,'Seleccionar un curso disponible del catálogo del campus')
    course=db.get(Course,body.course_id)
    if not course:raise HTTPException(404,'Curso CRM inexistente')
    if body.cohort_id is None:course.campus_course_id=str(body.campus_course_id) if body.campus_course_id else None
    else:
        cohort=db.get(CourseCohort,body.cohort_id)
        if not cohort or cohort.course_id!=course.id:raise HTTPException(400,'La comisión no pertenece al curso CRM')
        link=db.get(CampusCohortLink,cohort.id)
        if body.campus_course_id is None:
            if link:db.delete(link)
        elif link:link.campus_course_id=body.campus_course_id
        else:db.add(CampusCohortLink(cohort_id=cohort.id,campus_course_id=body.campus_course_id))
    db.commit();return {'ok':True,'message':'Vínculo guardado. Las solicitudes ya enviadas conservan su destino original.'}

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
