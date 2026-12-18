"""Commercial detail, course cohorts and reusable mail drafts. No mail is sent here."""
from datetime import date
from urllib.parse import urlencode
from typing import Annotated
from fastapi import APIRouter,Depends,HTTPException
from pydantic import BaseModel,Field,StringConstraints,model_validator
from sqlalchemy import select,func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from .database import get_db
from .models import User,Lead,Course,Sale,SaleDetails,CoursePresentation,CourseCohort,MailFolder,MailLibraryTemplate,Activity
from .schemas import SaleDetailsInput,SaleOut
from .security import current_user,require,can
from .automation import validate_template

router=APIRouter(prefix='/api')
Name=Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=120)]


def commit(db):
    try:db.commit()
    except IntegrityError:db.rollback();raise HTTPException(409,'Ya existe un registro con ese nombre')


def check_cohort(db,course_id,cohort_id,allow_inactive=None):
    if cohort_id is None:return None
    cohort=db.get(CourseCohort,cohort_id)
    if not cohort or cohort.course_id!=course_id or (not cohort.active and cohort_id!=allow_inactive):raise HTTPException(400,'La comisión debe pertenecer al curso y estar activa')
    return cohort


def store_sale_details(db,sale,body):
    from .models import CampusEnrollmentJob
    job=db.get(CampusEnrollmentJob,sale.id)
    if job:
        lead=db.get(Lead,sale.lead_id)
        email=str(body.enrollment_email or lead.email).strip().lower()
        if job.attempts>0 or job.status=='processing':
            if email!=job.email or body.cohort_id!=job.cohort_id:raise HTTPException(409,'La inscripción ya fue enviada al campus. No cambiar email o comisión; revisar primero en el campus.')
        else:
            job.email=email;job.cohort_id=body.cohort_id;job.campus_course_id=None
    old=db.get(SaleDetails,sale.id)
    cohort=check_cohort(db,sale.course_id,body.cohort_id,old.cohort_id if old else None)
    if body.registration_fee is not None and body.registration_fee>sale.amount:raise HTTPException(422,'La matrícula no puede superar el importe total registrado')
    if not old:old=SaleDetails(sale_id=sale.id);db.add(old)
    same=old.cohort_id==body.cohort_id
    for k,v in body.model_dump().items():setattr(old,k,v)
    if not same or not old.cohort_name:old.cohort_name=cohort.name if cohort else ''
    db.flush()
    return old


@router.put('/sales/{id}/details',response_model=SaleOut)
def update_sale_details(id:int,body:SaleDetailsInput,db:Session=Depends(get_db),user:User=Depends(current_user)):
    sale=db.get(Sale,id)
    if not sale:raise HTTPException(404,'Venta inexistente')
    lead=db.get(Lead,sale.lead_id)
    if not (can(user,'sales.manage') or (can(user,'sales.own') and lead.assigned_to_id==user.id and sale.status=='pending')):raise HTTPException(403,'Sin permiso para editar esta inscripción')
    store_sale_details(db,sale,body)
    # Do not write document numbers or enrollment emails into general activity logs.
    db.add(Activity(lead_id=lead.id,actor_id=user.id,action='sale_details_updated',detail=f'Datos de inscripción actualizados para venta {id}'))
    db.commit();db.refresh(sale);return sale


class PresentationInput(BaseModel):
    school_short_name: Annotated[str,StringConstraints(strip_whitespace=True,max_length=80)]=''

@router.put('/courses/{id}/presentation')
def presentation(id:int,body:PresentationInput,db:Session=Depends(get_db),user:User=Depends(require('courses.manage'))):
    if not db.get(Course,id):raise HTTPException(404,'Curso inexistente')
    item=db.get(CoursePresentation,id)
    if not item:item=CoursePresentation(course_id=id);db.add(item)
    item.school_short_name=body.school_short_name;db.commit();return {'ok':True}

class SchoolLabel(BaseModel):
    school: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=255)]
    short_name: Annotated[str,StringConstraints(strip_whitespace=True,max_length=80)]

@router.put('/school-labels')
def school_label(body:SchoolLabel,db:Session=Depends(get_db),user:User=Depends(require('courses.manage'))):
    # School values live in the existing course catalogue. Preserve the original labels.
    courses=db.scalars(select(Course)).all()
    matches=[c for c in courses if c.school==body.school]
    if not matches:raise HTTPException(404,'Escuela inexistente')
    for course in matches:
        item=db.get(CoursePresentation,course.id)
        if not item:item=CoursePresentation(course_id=course.id);db.add(item)
        item.school_short_name=body.short_name
    db.commit();return {'updated':len(matches)}

class CohortInput(BaseModel):
    name: Name
    schedule: Annotated[str,StringConstraints(strip_whitespace=True,max_length=255)]=''
    starts_on: date|None=None
    active: bool=True


def cohort_data(x):return dict(id=x.id,course_id=x.course_id,name=x.name,schedule=x.schedule,starts_on=x.starts_on,active=x.active)

@router.get('/cohorts')
def cohorts(course_id:int|None=None,db:Session=Depends(get_db),user:User=Depends(current_user)):
    stmt=select(CourseCohort).order_by(CourseCohort.starts_on,CourseCohort.name)
    if course_id is not None:stmt=stmt.where(CourseCohort.course_id==course_id)
    return [cohort_data(x) for x in db.scalars(stmt).all()]

@router.post('/courses/{id}/cohorts',status_code=201)
def create_cohort(id:int,body:CohortInput,db:Session=Depends(get_db),user:User=Depends(require('courses.manage'))):
    course=db.get(Course,id)
    if not course or not course.active:raise HTTPException(400,'Curso inexistente o inactivo')
    if db.scalar(select(CourseCohort.id).where(CourseCohort.course_id==id,func.lower(CourseCohort.name)==body.name.lower())):raise HTTPException(409,'Ya existe esa comisión para el curso')
    item=CourseCohort(course_id=id,**body.model_dump());db.add(item);commit(db);return cohort_data(item)

@router.put('/cohorts/{id}')
def edit_cohort(id:int,body:CohortInput,db:Session=Depends(get_db),user:User=Depends(require('courses.manage'))):
    item=db.get(CourseCohort,id)
    if not item:raise HTTPException(404,'Comisión inexistente')
    if db.scalar(select(CourseCohort.id).where(CourseCohort.course_id==item.course_id,CourseCohort.id!=id,func.lower(CourseCohort.name)==body.name.lower())):raise HTTPException(409,'Ya existe esa comisión para el curso')
    for k,v in body.model_dump().items():setattr(item,k,v)
    commit(db);return cohort_data(item)

class FolderInput(BaseModel):name: Name

@router.get('/mail-folders')
def folders(db:Session=Depends(get_db),user:User=Depends(require('communications.manage'))):
    return [dict(id=x.id,name=x.name) for x in db.scalars(select(MailFolder).order_by(MailFolder.name)).all()]

@router.post('/mail-folders',status_code=201)
def create_folder(body:FolderInput,db:Session=Depends(get_db),user:User=Depends(require('communications.manage'))):
    if db.scalar(select(MailFolder.id).where(func.lower(MailFolder.name)==body.name.lower())):raise HTTPException(409,'Carpeta duplicada')
    item=MailFolder(name=body.name);db.add(item);commit(db);return dict(id=item.id,name=item.name)

@router.put('/mail-folders/{id}')
def rename_folder(id:int,body:FolderInput,db:Session=Depends(get_db),user:User=Depends(require('communications.manage'))):
    item=db.get(MailFolder,id)
    if not item:raise HTTPException(404,'Carpeta inexistente')
    if db.scalar(select(MailFolder.id).where(MailFolder.id!=id,func.lower(MailFolder.name)==body.name.lower())):raise HTTPException(409,'Carpeta duplicada')
    item.name=body.name;commit(db);return dict(id=item.id,name=item.name)

class LibraryInput(BaseModel):
    name: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=160)]
    folder_id: int|None=None
    course_id: int|None=None
    subject: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=255)]
    body: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=20000)]
    active: bool=True
    @model_validator(mode='after')
    def valid_variables(self):validate_template(self.subject,self.body);return self


def template_data(t):return dict(id=t.id,name=t.name,folder_id=t.folder_id,course_id=t.course_id,subject=t.subject,body=t.body,active=t.active)

def check_library_links(db,body):
    if body.folder_id is not None and not db.get(MailFolder,body.folder_id):raise HTTPException(400,'Carpeta inexistente')
    if body.course_id is not None and not db.get(Course,body.course_id):raise HTTPException(400,'Curso inexistente')

@router.get('/mail-library')
def library(db:Session=Depends(get_db),user:User=Depends(require('communications.manage'))):
    return [template_data(t) for t in db.scalars(select(MailLibraryTemplate).order_by(MailLibraryTemplate.name)).all()]

@router.post('/mail-library',status_code=201)
def create_template(body:LibraryInput,db:Session=Depends(get_db),user:User=Depends(require('communications.manage'))):
    check_library_links(db,body);item=MailLibraryTemplate(**body.model_dump(),created_by=user.id);db.add(item);commit(db);return template_data(item)

@router.put('/mail-library/{id}')
def edit_template(id:int,body:LibraryInput,db:Session=Depends(get_db),user:User=Depends(require('communications.manage'))):
    item=db.get(MailLibraryTemplate,id)
    if not item:raise HTTPException(404,'Plantilla inexistente')
    check_library_links(db,body)
    for k,v in body.model_dump().items():setattr(item,k,v)
    commit(db);return template_data(item)

@router.get('/mail-library/catalog')
def template_catalog(db:Session=Depends(get_db),user:User=Depends(require('leads.read'))):
    return {'folders':[dict(id=x.id,name=x.name) for x in db.scalars(select(MailFolder).order_by(MailFolder.name)).all()],
        'templates':[template_data(t) for t in db.scalars(select(MailLibraryTemplate).where(MailLibraryTemplate.active.is_(True)).order_by(MailLibraryTemplate.name)).all()]}

class DraftInput(BaseModel):
    template_id: int|None=None
    subject: Annotated[str,StringConstraints(strip_whitespace=True,max_length=255)]=''
    body: str=Field(default='',max_length=20000)
    @model_validator(mode='after')
    def no_header_injection(self):
        if '\n' in self.subject or '\r' in self.subject:raise ValueError('El asunto no admite saltos de línea')
        return self

@router.post('/leads/{id}/email-draft')
def email_draft(id:int,body:DraftInput,db:Session=Depends(get_db),user:User=Depends(current_user)):
    from .main import get_lead
    lead=get_lead(db,id,user)
    if not (can(user,'leads.manage') or can(user,'leads.own')):raise HTTPException(403,'Sin permiso para preparar mensajes')
    subject,text=body.subject,body.body
    if body.template_id is not None:
        template=db.get(MailLibraryTemplate,body.template_id)
        if not template or not template.active:raise HTTPException(404,'Plantilla inexistente o archivada')
        if template.course_id is not None and template.course_id!=lead.course_id:raise HTTPException(409,'La plantilla corresponde a otro curso')
        course=db.get(Course,lead.course_id) if lead.course_id else None
        values=dict(first_name=lead.first_name,last_name=lead.last_name,course_name=course.name if course else 'nuestros cursos')
        subject=template.subject.format(**values);text=template.body.format(**values)
    query=urlencode({'view':'cm','fs':'1','to':lead.email,'su':subject,'body':text})
    # Preparing a URL neither opens Gmail nor sends mail; no sent/delivery record is created.
    long_message=len(query)>7000
    if long_message:query=urlencode({'view':'cm','fs':'1','to':lead.email,'su':subject})
    return {'recipient':lead.email,'subject':subject,'body':text,'gmail_url':'https://mail.google.com/mail/?'+query,'copy_body_required':long_message,'sent':False}
