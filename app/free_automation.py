"""Internal commercial operations, without LLMs, messages or campus calls."""
import json
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, select, update, exists, func
from sqlalchemy.orm import Mapped, mapped_column, Session
from .database import Base, SessionLocal, get_db
from .models import (Lead, User, Sale, CommercialTask, ContactLog, Activity,
                     Notification, WorkerLock, TaskReminderVersion, Course, EmailPreference)
from .security import require, can
from .commercial import utc, rules, assign_waiting
from .config import settings

EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)
FIRST_TITLE = 'Revisar consulta y contactar al interesado'
FOLLOWUP_TITLE = 'Seguimiento comercial del contacto'


class FreeAutomationRules(Base):
    __tablename__ = 'free_automation_rules'
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_assign: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_tasks: Mapped[bool] = mapped_column(Boolean, default=True)
    contact_alerts: Mapped[bool] = mapped_column(Boolean, default=True)
    close_obsolete_tasks: Mapped[bool] = mapped_column(Boolean, default=True)
    daily_summary: Mapped[bool] = mapped_column(Boolean, default=True)
    first_contact_hours: Mapped[int] = mapped_column(default=24)
    no_contact_hours: Mapped[int] = mapped_column(default=12)
    followup_hours: Mapped[int] = mapped_column(default=48)


class AutomaticTaskLink(Base):
    __tablename__ = 'automatic_task_links'
    event_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey('leads.id'), index=True)
    task_id: Mapped[int] = mapped_column(ForeignKey('commercial_tasks.id'), index=True)
    contact_id: Mapped[int | None] = mapped_column(ForeignKey('contact_logs.id'), nullable=True)


class FreeAutomationRun(Base):
    __tablename__ = 'free_automation_runs'
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey('users.id'), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    result: Mapped[str] = mapped_column(Text)


class RuleInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool
    auto_assign: bool
    auto_tasks: bool
    contact_alerts: bool
    close_obsolete_tasks: bool
    daily_summary: bool
    first_contact_hours: int = Field(ge=1, le=720)
    no_contact_hours: int = Field(ge=1, le=720)
    followup_hours: int = Field(ge=1, le=720)


def configuration(db):
    item = db.get(FreeAutomationRules, 1)
    if not item:
        item = FreeAutomationRules(id=1, auto_assign=rules(db).auto_assign)
        db.add(item)
        db.flush()
    return item


def config_output(db, cfg):
    data = {key: getattr(cfg, key) for key in RuleInput.model_fields}
    return data


def alert_once(db, recipient, key, title, message, lead_id=None):
    if db.scalar(select(Notification.id).where(Notification.user_id == recipient, Notification.event_key == key)):
        return 0
    db.add(Notification(user_id=recipient, event_key=key, title=title, message=message, lead_id=lead_id))
    db.flush()
    return 1


def latest_contact(db, lead_id):
    return db.scalar(select(ContactLog).where(ContactLog.lead_id == lead_id)
                     .order_by(ContactLog.created_at.desc(), ContactLog.id.desc()).limit(1))


def is_closed(db, lead):
    return lead.status in {'compro', 'no_compro'} or bool(db.scalar(select(Sale.id).where(Sale.lead_id == lead.id, Sale.status == 'confirmed')))


def blocked(db, lead):
    pref = db.get(EmailPreference, lead.email.strip().casefold())
    return bool(pref and (pref.blocked or pref.consent == 'withdrawn'))


def accessible_owner(db, lead):
    owner = db.get(User, lead.assigned_to_id) if lead.assigned_to_id else None
    return owner if owner and owner.active and (can(owner, 'leads.own') or can(owner, 'leads.manage')) else None


def reconcile_tasks(db, lead, contact, cfg, actor_id):
    """Only linked commercial tasks are closed. Manual unrelated tasks survive."""
    if not cfg.close_obsolete_tasks:
        return 0
    closed = is_closed(db, lead) or blocked(db, lead)
    count = 0
    links = db.scalars(select(AutomaticTaskLink).where(AutomaticTaskLink.lead_id == lead.id)).all()
    visited = set()
    for link in links:
        if link.task_id in visited:
            continue
        visited.add(link.task_id)
        task = db.get(CommercialTask, link.task_id)
        if not task or task.status != 'pending':
            continue
        if closed or (contact and contact.id != link.contact_id):
            task.status = 'cancelled' if closed else 'done'
            reason = 'Consulta cerrada o contacto bloqueado' if closed else 'Se registró un nuevo contacto'
            db.add(Activity(lead_id=lead.id, actor_id=actor_id, action='automatic_task_closed', detail=f'Tarea {task.id}: {reason}'))
            count += 1
    db.flush()
    return count


def ensure_task(db, lead, contact, owner, cfg, actor_id, now):
    cycle = contact.id if contact else 0
    key = f'contact-task:{lead.id}:{cycle}'
    if db.get(AutomaticTaskLink, key):
        return 0, 0
    title = FOLLOWUP_TITLE if contact else FIRST_TITLE
    task = db.scalar(select(CommercialTask).where(CommercialTask.lead_id == lead.id,
                      CommercialTask.owner_id == owner.id, CommercialTask.status == 'pending',
                      CommercialTask.title.in_([FIRST_TITLE, FOLLOWUP_TITLE])).order_by(CommercialTask.id))
    created = not bool(task)
    if not task:
        due = utc(contact.created_at) + timedelta(hours=cfg.followup_hours) if contact else utc(lead.created_at) + timedelta(hours=cfg.first_contact_hours)
        detail = 'Retomar el seguimiento después del último contacto registrado.' if contact else 'Revisar la consulta y registrar el primer intento de contacto.'
        task = CommercialTask(lead_id=lead.id, owner_id=owner.id, title=title, detail=detail, due_at=due)
        db.add(task)
        db.flush()
        db.add(Activity(lead_id=lead.id, actor_id=actor_id, action='automatic_task_created', detail=f'Tarea {task.id}; responsable {owner.id}; ciclo {cycle}'))
        alert_once(db, owner.id, f'auto_task:{key}', 'Nueva tarea automática', title, lead.id)
    db.add(AutomaticTaskLink(event_key=key, lead_id=lead.id, task_id=task.id, contact_id=contact.id if contact else None))
    db.flush()
    return int(created), int(not created)


def report(db, now):
    open_query = select(Lead).where(Lead.status.notin_(['compro', 'no_compro']),
                  ~exists(select(Sale.id).where(Sale.lead_id == Lead.id, Sale.status == 'confirmed')))
    leads = db.scalars(open_query).all()
    cfg = configuration(db)
    pending = db.scalars(select(CommercialTask).where(CommercialTask.status == 'pending')).all()
    overdue = sum(utc(t.due_at) <= now for t in pending)
    missing_course = sum(not l.course_id or not db.get(Course, l.course_id) or not db.get(Course, l.course_id).active for l in leads)
    missing_owner = sum(accessible_owner(db, l) is None for l in leads)
    idle = 0
    for lead in leads:
        if blocked(db, lead):
            continue
        contact = latest_contact(db, lead.id)
        threshold = cfg.followup_hours if contact else cfg.no_contact_hours
        if (now - utc(contact.created_at if contact else lead.created_at)).total_seconds() >= threshold * 3600:
            idle += 1
    duplicate_groups = len(db.execute(select(func.lower(func.trim(Lead.email)), func.count(Lead.id))
                           .group_by(func.lower(func.trim(Lead.email))).having(func.count(Lead.id) > 1)).all())
    return {'open_leads': len(leads), 'without_responsible': missing_owner, 'without_contact': idle,
            'overdue_tasks': overdue, 'missing_or_inactive_course': missing_course,
            'duplicate_email_groups': duplicate_groups}


def process(db, now, actor_id=None, source='worker'):
    cfg = configuration(db)
    if not cfg.enabled or settings.demo_mode:
        return {'enabled': False, 'locked': False}
    result = {'enabled': True, 'locked': False, 'assigned': 0, 'tasks_created': 0, 'tasks_reused': 0,
              'tasks_closed': 0, 'tasks_reassigned': 0, 'contact_alerts': 0, 'overdue_alerts': 0,
              'summary_alerts': 0, 'without_responsible': 0}
    if cfg.auto_assign:
        result['assigned'] = assign_waiting(db, actor_id)
        db.flush()
    supervisors = [u for u in db.scalars(select(User).where(User.active.is_(True))).all() if can(u, 'leads.assign')]
    # A deterministic order also avoids lock-order inversions across workers.
    for lead_id in db.scalars(select(Lead.id).order_by(Lead.id)).all():
        # Serializes against manual plan application and reassignment.
        db.execute(update(Lead).where(Lead.id == lead_id).values(status=Lead.status))
        lead = db.get(Lead, lead_id)
        db.refresh(lead)
        contact = latest_contact(db, lead.id)
        result['tasks_closed'] += reconcile_tasks(db, lead, contact, cfg, actor_id)
        if is_closed(db, lead) or blocked(db, lead):
            continue
        owner = accessible_owner(db, lead)
        if not owner:
            result['without_responsible'] += 1
        else:
            # Fix pending linked tasks after an explicit reassignment; never reopen history.
            for link in db.scalars(select(AutomaticTaskLink).where(AutomaticTaskLink.lead_id == lead.id)).all():
                task = db.get(CommercialTask, link.task_id)
                if task and task.status == 'pending' and task.owner_id != owner.id:
                    task.owner_id = owner.id
                    result['tasks_reassigned'] += 1
                    db.add(Activity(lead_id=lead.id, actor_id=actor_id, action='automatic_task_reassigned', detail=f'Tarea {task.id}; responsable {owner.id}'))
            db.flush()
            if cfg.auto_tasks:
                created, reused = ensure_task(db, lead, contact, owner, cfg, actor_id, now)
                result['tasks_created'] += created
                result['tasks_reused'] += reused
        if cfg.contact_alerts:
            reference = utc(contact.created_at if contact else lead.created_at)
            threshold = cfg.followup_hours if contact else cfg.no_contact_hours
            if now >= reference + timedelta(hours=threshold):
                cycle = contact.id if contact else 0
                # One warning per owner and contact episode, not one every poll.
                key = f'no_contact:{lead.id}:{cycle}:{lead.assigned_to_id or 0}'
                recipients = {u.id for u in supervisors}
                if owner:
                    recipients.add(owner.id)
                for recipient in recipients:
                    result['contact_alerts'] += alert_once(db, recipient, key,
                        'Seguimiento sin nuevo contacto' if contact else 'Consulta sin contacto registrado',
                        f'Lead {lead.id}: revisar el seguimiento; no hay un contacto registrado dentro del plazo configurado.', lead.id)
    db.flush()
    for task in db.scalars(select(CommercialTask).where(CommercialTask.status == 'pending', CommercialTask.due_at <= now)).all():
        lead = db.get(Lead, task.lead_id)
        owner = db.get(User, task.owner_id)
        if not lead or is_closed(db, lead) or blocked(db, lead) or not owner or not owner.active or not can(owner, 'leads.read'):
            continue
        if owner.role == 'vendedor' and lead.assigned_to_id != owner.id:
            continue
        revision = db.get(TaskReminderVersion, task.id)
        key = f'task_due:{task.id}' + (f':v{revision.revision}' if revision else '')
        result['overdue_alerts'] += alert_once(db, owner.id, key, 'Tarea vencida', task.title, lead.id)
    db.flush()
    summary = report(db, now)
    if cfg.daily_summary:
        for supervisor in supervisors:
            result['summary_alerts'] += alert_once(db, supervisor.id, f'commercial_summary:{now.date().isoformat()}',
                'Resumen comercial del día (UTC)',
                f"Leads abiertos: {summary['open_leads']}. Sin responsable: {summary['without_responsible']}. "
                f"Sin contacto dentro del plazo: {summary['without_contact']}. Tareas vencidas: {summary['overdue_tasks']}. "
                f"Cursos por revisar: {summary['missing_or_inactive_course']}. Grupos de emails repetidos: {summary['duplicate_email_groups']}.")
    result['report'] = summary
    db.add(FreeAutomationRun(source=source, actor_id=actor_id, created_at=now, result=json.dumps(result)))
    db.flush()
    return result


def run_cycle(source='manual', actor_id=None, now=None):
    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        cfg = configuration(db)
        if not cfg.enabled or settings.demo_mode:
            db.commit()
            return {'enabled': False, 'locked': False}
        # Same lock as the mail worker, CSV imports and manual distribution.
        # Held in this transaction; effects and release commit atomically.
        acquired = db.execute(update(WorkerLock).where(WorkerLock.key == 'automation', WorkerLock.expires_at <= now)
                               .values(expires_at=now + timedelta(minutes=10))).rowcount
        if not acquired:
            db.rollback()
            return {'enabled': True, 'locked': True}
        db.refresh(cfg)
        result = process(db, now, actor_id, source)
        db.execute(update(WorkerLock).where(WorkerLock.key == 'automation').values(expires_at=EPOCH))
        db.commit()
        return result


router = APIRouter(prefix='/api/free-automation', tags=['Automatización sin IA'])


@router.get('/rules')
def read_rules(db: Session = Depends(get_db), user: User = Depends(require('leads.assign'))):
    data = config_output(db, configuration(db))
    db.commit()
    return data


@router.put('/rules')
def save_rules(body: RuleInput, db: Session = Depends(get_db), user: User = Depends(require('leads.assign'))):
    cfg = configuration(db)
    # Same row lock as execution; configuration never changes midway through a cycle.
    acquired = db.execute(update(WorkerLock).where(WorkerLock.key == 'automation', WorkerLock.expires_at <= datetime.now(timezone.utc))
                           .values(expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))).rowcount
    if not acquired:
        db.rollback()
        raise HTTPException(409, 'Hay una ejecución en curso. Volvé a guardar cuando termine')
    for key, value in body.model_dump().items():
        setattr(cfg, key, value)
    rules(db).auto_assign = body.enabled and body.auto_assign
    db.execute(update(WorkerLock).where(WorkerLock.key == 'automation').values(expires_at=EPOCH))
    db.add(FreeAutomationRun(source='configuration', actor_id=user.id, result=json.dumps({'rules_updated': body.model_dump()})))
    db.commit()
    return config_output(db, cfg)


@router.post('/run')
def manual_run(user: User = Depends(require('leads.assign'))):
    return run_cycle('manual', user.id)


@router.get('/status')
def operational_status(db: Session = Depends(get_db), user: User = Depends(require('leads.assign'))):
    cfg = configuration(db)
    result = {'rules': config_output(db, cfg), 'report': report(db, datetime.now(timezone.utc)),
              'n8n_enabled': bool(not settings.demo_mode and settings.workflow_n8n_enabled),
              'worker_enabled': bool(not settings.demo_mode and settings.automation_enabled),
              'runs': [{'id': row.id, 'source': row.source, 'created_at': utc(row.created_at),
                        'result': json.loads(row.result)} for row in db.scalars(select(FreeAutomationRun).order_by(FreeAutomationRun.id.desc()).limit(30)).all()]}
    db.commit()
    return result
