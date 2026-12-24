from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
import pytest
from sqlalchemy import select,func
from test_v4 import client,create_lead,role_headers,age_lead
from app.database import SessionLocal
from app.models import Lead,User,CommercialTask,Notification,ContactLog,WorkerLock,Sale,EmailPreference
from app.free_automation import run_cycle,FreeAutomationRun,AutomaticTaskLink,FIRST_TITLE
from app.config import settings
from app.security import hash_password


def enable(client,**values):
    rules={'enabled':True,'auto_assign':True,'auto_tasks':True,'contact_alerts':True,'close_obsolete_tasks':True,'daily_summary':True,'first_contact_hours':24,'no_contact_hours':12,'followup_hours':48}
    rules.update(values)
    r=client.put('/api/free-automation/rules',json=rules)
    assert r.status_code==200,r.text
    return rules


def seller(name='seller'):
    with SessionLocal() as db:
        u=User(email=name+'@example.com',full_name=name,role='vendedor',active=True,password_hash=hash_password('test-password'))
        db.add(u);db.commit();return u.id


def pending(db,lead):
    return db.scalars(select(CommercialTask).where(CommercialTask.lead_id==lead,CommercialTask.status=='pending')).all()


def contact(client,lead):
    r=client.post(f'/api/leads/{lead}/contacts',json={'channel':'phone','outcome':'no_answer','detail':'Intento sin respuesta'})
    assert r.status_code==201,r.text


def test_disabled_has_no_effects(client):
    lead=create_lead(client);seller()
    assert run_cycle()['enabled'] is False
    with SessionLocal() as db:assert db.get(Lead,lead).assigned_to_id is None and pending(db,lead)==[]


def test_balanced_assignment_tasks_and_repeat(client):
    a=seller('a');b=seller('b');enable(client)
    leads=[create_lead(client) for _ in range(5)]
    first=run_cycle();second=run_cycle()
    assert first['assigned']==5 and first['tasks_created']==5
    assert second['assigned']==0 and second['tasks_created']==0
    with SessionLocal() as db:
        owners=[db.get(Lead,id).assigned_to_id for id in leads]
        assert owners.count(a)==3 and owners.count(b)==2
        assert db.scalar(select(func.count()).select_from(AutomaticTaskLink))==5
        assert all(len(pending(db,id))==1 for id in leads)


def test_manual_assignment_preserved(client):
    uid=seller('a');seller('b');enable(client);lead=create_lead(client)
    client.patch(f'/api/leads/{lead}',json={'assigned_to_id':uid})
    assert run_cycle()['assigned']==0
    with SessionLocal() as db:assert db.get(Lead,lead).assigned_to_id==uid


@pytest.mark.parametrize('has_seller',[False,True])
def test_contact_alerts_assigned_or_unassigned_once(client,has_seller):
    if has_seller:seller()
    enable(client);lead=create_lead(client);age_lead(lead,13)
    first=run_cycle();second=run_cycle()
    assert first['contact_alerts']==(2 if has_seller else 1) and second['contact_alerts']==0
    assert first['tasks_created']==(1 if has_seller else 0)


def test_contact_closes_old_task_and_schedules_followup(client):
    seller();enable(client);lead=create_lead(client);run_cycle();contact(client,lead)
    result=run_cycle()
    assert result['tasks_closed']==1 and result['tasks_created']==1
    with SessionLocal() as db:
        tasks=db.scalars(select(CommercialTask).where(CommercialTask.lead_id==lead).order_by(CommercialTask.id)).all()
        assert [t.status for t in tasks]==['done','pending']
        c=db.scalar(select(ContactLog).where(ContactLog.lead_id==lead))
        assert abs((tasks[-1].due_at-c.created_at).total_seconds()-48*3600)<1
    assert run_cycle()['tasks_created']==0


def test_new_attempt_resets_alert_then_alerts_after_threshold(client):
    seller();enable(client);lead=create_lead(client);age_lead(lead,50);run_cycle();contact(client,lead)
    assert run_cycle()['contact_alerts']==0
    with SessionLocal() as db:
        c=db.scalar(select(ContactLog).where(ContactLog.lead_id==lead));c.created_at=datetime.now(timezone.utc)-timedelta(hours=49);db.commit()
    assert run_cycle()['contact_alerts']==2 and run_cycle()['contact_alerts']==0


def test_closed_lead_only_cancels_linked_tasks(client):
    uid=seller();enable(client);lead=create_lead(client);run_cycle()
    with SessionLocal() as db:
        t=CommercialTask(lead_id=lead,owner_id=uid,title='Revisar documento interno',detail='',due_at=datetime.now(timezone.utc));db.add(t);db.commit();manual=t.id
    client.patch(f'/api/leads/{lead}',json={'status':'no_compro'})
    assert run_cycle()['tasks_closed']==1
    with SessionLocal() as db:assert db.get(CommercialTask,manual).status=='pending'


@pytest.mark.parametrize('state',['done','cancelled'])
def test_completed_tasks_not_reopened(client,state):
    seller();enable(client);lead=create_lead(client);run_cycle()
    with SessionLocal() as db:pending(db,lead)[0].status=state;db.commit()
    assert run_cycle()['tasks_created']==0


def test_existing_plan_task_reused_preserves_due_date(client):
    uid=seller();enable(client);lead=create_lead(client);client.patch(f'/api/leads/{lead}',json={'assigned_to_id':uid})
    due=datetime.now(timezone.utc)+timedelta(days=7)
    with SessionLocal() as db:
        t=CommercialTask(lead_id=lead,owner_id=uid,title=FIRST_TITLE,detail='Agenda acordada',due_at=due);db.add(t);db.commit();id=t.id
    r=run_cycle();assert r['tasks_created']==0 and r['tasks_reused']==1
    with SessionLocal() as db:assert abs((db.get(CommercialTask,id).due_at.replace(tzinfo=timezone.utc)-due).total_seconds())<1


def test_inactive_seller_excluded(client):
    uid=seller();enable(client);create_lead(client)
    with SessionLocal() as db:db.get(User,uid).active=False;db.commit()
    assert run_cycle()['assigned']==0


@pytest.mark.parametrize('consent,block',[('unknown',True),('withdrawn',False)])
def test_recipient_suppression_excluded(client,consent,block):
    seller();enable(client);lead=create_lead(client)
    with SessionLocal() as db:db.add(EmailPreference(email='ana@example.com',blocked=block,consent=consent));db.commit()
    r=run_cycle();assert r['assigned']==0 and r['tasks_created']==0 and r['contact_alerts']==0


def test_confirmed_sale_excluded_even_with_stale_lead_status(client):
    seller();enable(client);lead=create_lead(client);course=client.post('/api/courses',json={'name':'Test'}).json()['id']
    with SessionLocal() as db:db.add(Sale(lead_id=lead,course_id=course,amount=10,payment_reference='paid-test',status='confirmed'));db.commit()
    r=run_cycle();assert r['assigned']==0 and r['tasks_created']==0 and r['report']['open_leads']==0


def test_worker_lock_prevents_overlap(client):
    seller();enable(client);lead=create_lead(client)
    with SessionLocal() as db:db.get(WorkerLock,'automation').expires_at=datetime.now(timezone.utc)+timedelta(minutes=5);db.commit()
    assert run_cycle()['locked'] is True
    with SessionLocal() as db:assert pending(db,lead)==[]


def test_concurrent_cycles_only_one_task(client):
    seller();enable(client);lead=create_lead(client)
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:run_cycle(),range(2)))
    assert sum(r.get('tasks_created',0) for r in results)==1
    with SessionLocal() as db:assert len(pending(db,lead))==1


def test_transaction_rollback_on_failure(client,monkeypatch):
    import app.free_automation as service
    seller();enable(client);lead=create_lead(client)
    def fail(*args):raise RuntimeError('simulated failure')
    monkeypatch.setattr(service,'ensure_task',fail)
    with pytest.raises(RuntimeError):run_cycle()
    with SessionLocal() as db:
        assert db.get(Lead,lead).assigned_to_id is None and pending(db,lead)==[]
        assert db.get(WorkerLock,'automation').expires_at.replace(tzinfo=timezone.utc)<datetime.now(timezone.utc)


def test_permissions_and_validation(client):
    headers,_=role_headers('vendedor')
    assert client.get('/api/free-automation/status',headers=headers).status_code==403
    assert client.post('/api/free-automation/run',headers=headers).status_code==403
    assert 'workflow_n8n_key' not in str(client.get('/api/free-automation/status').json())
    r=enable(client);r['followup_hours']=0
    assert client.put('/api/free-automation/rules',json=r).status_code==422


def test_n8n_old_workflow_now_runs_operations(client,monkeypatch):
    seller();enable(client);create_lead(client)
    monkeypatch.setattr(settings,'workflow_n8n_enabled',True);monkeypatch.setattr(settings,'workflow_n8n_key','testing-scoped-connector-key-123456789');monkeypatch.setattr(settings,'workflow_n8n_owner_id',1)
    headers={'X-Workflow-Key':settings.workflow_n8n_key}
    r=client.post('/api/workflows/n8n/intake',headers=headers)
    assert r.status_code==200,r.text
    assert r.json()['operations']['tasks_created']==1 and r.json()['prepared']==1
    with SessionLocal() as db:assert db.scalar(select(FreeAutomationRun).where(FreeAutomationRun.source=='n8n'))
    r=client.post('/api/workflows/n8n/intake',headers=headers)
    assert r.json()['operations']['tasks_created']==0 and r.json()['prepared']==0


def test_cycle_calls_no_external_providers(client,monkeypatch):
    from app import ai,automation
    from app.models import Outbox
    seller();enable(client);create_lead(client)
    monkeypatch.setattr(ai,'generate',lambda _:pytest.fail('No LLM calls'));monkeypatch.setattr(automation,'smtp_send',lambda _:pytest.fail('No SMTP calls'))
    with SessionLocal() as db:before=db.scalar(select(func.count()).select_from(Outbox))
    run_cycle()
    with SessionLocal() as db:assert db.scalar(select(func.count()).select_from(Outbox))==before


def test_overdue_once_per_task_revision(client):
    seller();enable(client);lead=create_lead(client);age_lead(lead,30)
    assert run_cycle()['overdue_alerts']==1 and run_cycle()['overdue_alerts']==0
    with SessionLocal() as db:id=pending(db,lead)[0].id
    r=client.post(f'/api/tasks/{id}/reschedule',json={'due_at':(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()})
    assert r.status_code==200,r.text
    assert run_cycle()['overdue_alerts']==1 and run_cycle()['overdue_alerts']==0


def test_worker_and_n8n_share_rules(client):
    from app import automation
    seller();enable(client);lead=create_lead(client)
    assert automation.run_once()['commercial']['tasks_created']==1
    assert run_cycle()['tasks_created']==0


def test_demo_blocks_cycle(client,monkeypatch):
    seller();enable(client);lead=create_lead(client);monkeypatch.setattr(settings,'demo_mode',True)
    assert run_cycle()['enabled'] is False
    with SessionLocal() as db:assert db.get(Lead,lead).assigned_to_id is None


def test_daily_summary_once(client):
    enable(client);create_lead(client)
    assert run_cycle()['summary_alerts']==1 and run_cycle()['summary_alerts']==0
    assert run_cycle(now=datetime.now(timezone.utc)+timedelta(days=1))['summary_alerts']==1


def test_auto_assignment_moves_existing_pending_task_before_reusing(client):
    uid=seller();enable(client);lead=create_lead(client)
    with SessionLocal() as db:
        t=CommercialTask(lead_id=lead,owner_id=1,title=FIRST_TITLE,detail='Plan previo',due_at=datetime.now(timezone.utc)+timedelta(hours=24));db.add(t);db.commit();id=t.id
    r=run_cycle()
    assert r['tasks_created']==0 and r['tasks_reused']==1
    with SessionLocal() as db:assert db.get(CommercialTask,id).owner_id==uid


def test_reassignment_transfers_pending_without_duplicate(client):
    first=seller('a');second=seller('b');enable(client);lead=create_lead(client);run_cycle()
    client.patch(f'/api/leads/{lead}',json={'assigned_to_id':second})
    assert run_cycle()['tasks_created']==0
    with SessionLocal() as db:assert len(pending(db,lead))==1 and pending(db,lead)[0].owner_id==second


def test_new_contact_invalidates_old_manual_plan(client):
    from uuid import uuid4
    lead=create_lead(client)
    p=client.post('/api/workflows/plans',json={'lead_id':lead,'request_key':str(uuid4()),'mode':'rules'}).json()
    contact(client,lead)
    assert client.post(f"/api/workflows/plans/{p['id']}/apply").status_code==409


def test_disabling_switch_prevents_next_worker_assignment(client):
    from app import automation
    seller();enable(client);enable(client,enabled=False)
    lead=create_lead(client)
    r=automation.run_once()
    assert r['assigned']==0
    with SessionLocal() as db:assert db.get(Lead,lead).assigned_to_id is None


def test_configuration_changes_refused_during_worker_lease(client):
    body=enable(client)
    with SessionLocal() as db:db.get(WorkerLock,'automation').expires_at=datetime.now(timezone.utc)+timedelta(minutes=5);db.commit()
    assert client.put('/api/free-automation/rules',json=body).status_code==409
