"""Persisted commercial plans. Preparation never sends or confirms payments."""
import hashlib
import secrets
import json
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, String, Text, DateTime, UniqueConstraint, select, update, exists
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, Session
from .database import Base, get_db
from .models import Lead, User, Course, Sale, LeadNote, CommercialTask, Activity, ContactLog
from .security import require, can
from .automation import notify
from .config import settings


class CommercialPlan(Base):
    __tablename__ = 'commercial_plans'
    __table_args__ = (UniqueConstraint('user_id', 'request_key'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey('leads.id'), index=True)
    request_key: Mapped[str] = mapped_column(String(100))
    input_hash: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[str] = mapped_column(String(64))
    mode: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20), default='preparing')
    result: Mapped[str] = mapped_column(Text, default='{}')
    error: Mapped[str] = mapped_column(String(255), default='')
    task_id: Mapped[int | None] = mapped_column(ForeignKey('commercial_tasks.id'), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


router = APIRouter(prefix='/api/workflows', tags=['Automatismos'])


class Prepare(BaseModel):
    model_config = ConfigDict(extra='forbid')
    lead_id: int = Field(gt=0)
    request_key: UUID
    text: str = Field(default='', max_length=12000)
    mode: Literal['rules', 'ai'] = 'rules'
    share_data: bool = False


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def snapshot(db, lead):
    course = db.get(Course, lead.course_id) if lead.course_id else None
    return digest({'lead': [lead.status, lead.assigned_to_id, lead.course_id, lead.email, lead.first_name, lead.last_name],
                   'course': [course.name, course.description, str(course.price), course.currency, course.price_on_request, course.active] if course else None,
                   'sales': list(db.scalars(select(Sale.id).where(Sale.lead_id == lead.id, Sale.status == 'confirmed')).all())})


def accessible(db, lead_id, user):
    from .main import get_lead
    lead = get_lead(db, lead_id, user)
    if not (can(user, 'leads.manage') or can(user, 'leads.own')):
        raise HTTPException(403, 'Sin permiso para trabajar este lead')
    return lead


def eligible(db, lead):
    if lead.status in {'compro', 'no_compro'} or db.scalar(select(Sale.id).where(Sale.lead_id == lead.id, Sale.status == 'confirmed')):
        raise HTTPException(409, 'El lead ya está cerrado; no corresponde un seguimiento de captación')
    if lead.course_id:
        course = db.get(Course, lead.course_id)
        if not course or not course.active:
            raise HTTPException(409, 'Revisá el curso del lead antes de preparar un seguimiento')


def serialize(plan):
    return {'id': plan.id, 'lead_id': plan.lead_id, 'mode': plan.mode, 'status': plan.status,
            'result': json.loads(plan.result), 'error': plan.error, 'task_id': plan.task_id,
            'created_at': plan.created_at, 'applied_at': plan.applied_at}


def rules_result(db, lead, text):
    course = db.get(Course, lead.course_id) if lead.course_id else None
    price = 'Precio a consultar.' if not course or course.price_on_request else f'Precio de catálogo: {course.price} {course.currency}.'
    return {'summary': f'Consulta comercial sobre {course.name if course else "un curso pendiente de definir"}. '
                       + ('El texto ingresado requiere lectura del asesor.' if text.strip() else 'Falta registrar la consulta del interesado.'),
            'suggested_reply': f'Hola, gracias por contactar a Academia Numen. '
                               + (f'Podemos orientarte sobre {course.name}. {price} ' if course else '')
                               + '¿Qué te gustaría aprender y qué información necesitás para avanzar?',
            'next_action': 'Revisar la consulta, validar la información del curso y contactar al interesado.',
            'needs_human': True}


def prepare(db, user, lead, key, text, mode, share_data):
    payload_hash = digest([lead.id, text, mode, share_data])
    old = db.scalar(select(CommercialPlan).where(CommercialPlan.user_id == user.id, CommercialPlan.request_key == key))
    if old:
        if old.input_hash != payload_hash:
            raise HTTPException(409, 'Esta referencia ya se usó con otros datos')
        return old
    eligible(db, lead)
    if mode == 'ai':
        if not text.strip():
            raise HTTPException(422, 'Ingresá una consulta para analizar con IA')
        if not share_data:
            raise HTTPException(422, 'Confirmá el envío del texto y contexto a OpenAI')
        if settings.demo_mode or not settings.ai_enabled or not settings.openai_api_key or not settings.openai_model:
            raise HTTPException(503, 'IA pendiente de configuración; podés usar la preparación por reglas')
    plan = CommercialPlan(user_id=user.id, lead_id=lead.id, request_key=key, input_hash=payload_hash,
                          snapshot=snapshot(db, lead), mode=mode, status='preparing')
    db.add(plan)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        old = db.scalar(select(CommercialPlan).where(CommercialPlan.user_id == user.id, CommercialPlan.request_key == key))
        if old and old.input_hash == payload_hash:
            return old
        raise HTTPException(409, 'La referencia ya fue utilizada')
    try:
        if mode == 'ai':
            # Reuse the existing daily quota, provider validation and minimal context.
            from .v5 import AIInput, ai_draft
            result = ai_draft(lead.id, AIInput(text=text, share_data=True), db, user)
        else:
            result = rules_result(db, lead, text)
        plan.result = json.dumps(result, ensure_ascii=False)
        plan.status = 'prepared'
        db.commit()
    except HTTPException as exc:
        db.rollback()
        plan = db.get(CommercialPlan, plan.id)
        plan.status = 'failed'
        plan.error = 'No se completó la preparación. Revisá configuración y límite diario antes de crear otra solicitud.'
        db.commit()
        raise exc
    return plan


@router.get('/status')
def status(user: User = Depends(require('ai.use'))):
    return {'rules_available': True, 'ai_available': bool(not settings.demo_mode and settings.ai_enabled and settings.openai_api_key and settings.openai_model),
            'daily_call_limit': max(0, settings.ai_daily_call_limit), 'provider': 'OpenAI',
            'external_delivery': False}


@router.get('/plans')
def list_plans(db: Session = Depends(get_db), user: User = Depends(require('ai.use'))):
    # A plan remains private to its creator and inaccessible after lead reassignment.
    plans = db.scalars(select(CommercialPlan).join(Lead, CommercialPlan.lead_id == Lead.id)
                       .where(CommercialPlan.user_id == user.id).order_by(CommercialPlan.id.desc()).limit(100)).all()
    return [serialize(p) for p in plans if user.role != 'vendedor' or db.get(Lead, p.lead_id).assigned_to_id == user.id]


@router.post('/plans')
def create_plan(body: Prepare, db: Session = Depends(get_db), user: User = Depends(require('ai.use'))):
    lead = accessible(db, body.lead_id, user)
    return serialize(prepare(db, user, lead, str(body.request_key), body.text, body.mode, body.share_data))


@router.post('/intake-batch')
def intake_batch(db: Session = Depends(get_db), user: User = Depends(require('ai.use'))):
    if not can(user, 'leads.manage'):
        raise HTTPException(403, 'La preparación por lote requiere gestión de leads')
    leads = db.scalars(select(Lead).where(Lead.status.in_(['recibido', 'pendiente_contacto']))
                       .where(~exists(select(CommercialPlan.id).where(CommercialPlan.lead_id == Lead.id,
                       CommercialPlan.user_id == user.id)),
                       ~exists(select(Sale.id).where(Sale.lead_id == Lead.id, Sale.status == 'confirmed')),
                       ~exists(select(Course.id).where(Course.id == Lead.course_id, Course.active.is_(False))))
                       .order_by(Lead.created_at, Lead.id).limit(25)).all()
    items = []
    for lead in leads:
        # Stable key for a given lead state. Repeated batch invocations cost no AI.
        key = 'intake-' + str(lead.id) + '-' + snapshot(db, lead)
        try:
            items.append(serialize(prepare(db, user, lead, key, '', 'rules', False)))
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
    return {'items': items, 'limit': 25, 'mode': 'rules', 'requires_review': True}


@router.post('/plans/{id}/apply')
def apply_plan(id: int, db: Session = Depends(get_db), user: User = Depends(require('ai.use'))):
    plan = db.get(CommercialPlan, id)
    if not plan or plan.user_id != user.id:
        raise HTTPException(404, 'Plan inexistente')
    lead = accessible(db, plan.lead_id, user)
    if plan.status == 'applied':
        return serialize(plan)
    if plan.status != 'prepared':
        raise HTTPException(409, 'El plan no está listo para aplicar')
    # Serialize applications for the same lead, including different plans.
    # The no-op write takes a row lock on PostgreSQL and a writer lock on SQLite.
    db.execute(update(Lead).where(Lead.id == lead.id).values(status=Lead.status))
    db.refresh(lead)
    if user.role == 'vendedor' and lead.assigned_to_id != user.id:
        raise HTTPException(403, 'Lead no asignado')
    eligible(db, lead)
    if plan.snapshot != snapshot(db, lead):
        raise HTTPException(409, 'El lead o su curso cambió. Prepará un plan actualizado')
    if db.scalar(select(ContactLog.id).where(ContactLog.lead_id == lead.id, ContactLog.created_at > plan.created_at)):
        raise HTTPException(409, 'Se registró un contacto después de preparar el plan. Prepará uno actualizado')
    owner = db.get(User, lead.assigned_to_id or user.id)
    if not owner or not owner.active or not (can(owner, 'leads.manage') or can(owner, 'leads.own')):
        raise HTTPException(409, 'Revisá el responsable del lead antes de crear la tarea')
    claimed = db.execute(update(CommercialPlan).where(CommercialPlan.id == id, CommercialPlan.status == 'prepared')
                         .values(status='applying')).rowcount
    if not claimed:
        db.rollback()
        raise HTTPException(409, 'El plan ya se está aplicando; actualizá el historial')
    result = json.loads(plan.result)
    # All internal effects commit together. No emails or campus writes here.
    task = db.scalar(select(CommercialTask).where(CommercialTask.lead_id == lead.id,
                     CommercialTask.status == 'pending', CommercialTask.title.in_(['Revisar consulta y contactar al interesado', 'Seguimiento comercial del contacto']),
                     CommercialTask.owner_id == owner.id))
    if not task:
        task = CommercialTask(lead_id=lead.id, owner_id=owner.id, title='Revisar consulta y contactar al interesado',
                              detail=result['next_action'][:10000], due_at=datetime.now(timezone.utc) + timedelta(hours=24))
        db.add(task)
        db.flush()
    note = f"Plan comercial {id} · {'IA' if plan.mode == 'ai' else 'Reglas, sin IA'} · revisado por el usuario\nResumen: {result['summary']}\nBorrador sin enviar: {result['suggested_reply']}\nPróximo paso: {result['next_action']}"
    db.add(LeadNote(lead_id=lead.id, author_id=user.id, text=note))
    db.add(Activity(lead_id=lead.id, actor_id=user.id, action='commercial_plan_applied', detail=f'Plan {id}; tarea {task.id}; modo {plan.mode}'))
    notify(db, owner.id, f'commercial_plan:{id}', 'Seguimiento preparado', 'Tenés una consulta para revisar y una tarea de contacto.', lead.id)
    plan.status = 'applied'
    plan.task_id = task.id
    plan.applied_at = datetime.now(timezone.utc)
    db.commit()
    return serialize(plan)


@router.post('/plans/{id}/dismiss')
def dismiss_plan(id: int, db: Session = Depends(get_db), user: User = Depends(require('ai.use'))):
    plan = db.get(CommercialPlan, id)
    if not plan or plan.user_id != user.id:
        raise HTTPException(404, 'Plan inexistente')
    accessible(db, plan.lead_id, user)
    changed = db.execute(update(CommercialPlan).where(CommercialPlan.id == id, CommercialPlan.status == 'prepared').values(status='dismissed')).rowcount
    if not changed:
        raise HTTPException(409, 'Solo se descartan planes pendientes de revisión')
    db.commit()
    return serialize(db.get(CommercialPlan, id))


@router.post('/n8n/intake')
def n8n_intake(x_workflow_key: str = Header(default=''), db: Session = Depends(get_db)):
    """Scoped scheduler credential: can only prepare rule plans for one owner."""
    if settings.demo_mode or not settings.workflow_n8n_enabled:
        raise HTTPException(503, 'El coordinador externo no está habilitado')
    if len(settings.workflow_n8n_key) < 32 or settings.workflow_n8n_owner_id <= 0:
        raise HTTPException(503, 'Falta configurar el coordinador externo')
    if not secrets.compare_digest(x_workflow_key.encode(), settings.workflow_n8n_key.encode()):
        raise HTTPException(401, 'Credencial inválida')
    owner = db.get(User, settings.workflow_n8n_owner_id)
    if not owner or not owner.active or not can(owner, 'ai.use') or not can(owner, 'leads.manage'):
        raise HTTPException(503, 'Revisá el usuario responsable de las automatizaciones')
    from .free_automation import configuration, run_cycle
    enabled = configuration(db).enabled
    db.commit()
    operations = None
    if enabled:
        if not can(owner, 'leads.assign'):
            raise HTTPException(503, 'El responsable necesita permiso para asignar leads')
        operations = run_cycle('n8n', owner.id)
    result = intake_batch(db, owner)
    # Keep the V10 contract for existing workflows. No credentials/lead data leave.
    response = {'prepared': len(result['items']), 'limit': result['limit'], 'mode': 'rules', 'requires_review': True}
    if operations is not None:
        response['operations'] = operations
    # Reuse the existing n8n workflow; per-sale leases coordinate it with the worker.
    if settings.campus_integration_enabled and settings.campus_worker_enabled:
        from .campus import run_cycle as campus_cycle
        response['campus'] = campus_cycle()
    return response
