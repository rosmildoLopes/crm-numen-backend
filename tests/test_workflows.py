import pytest
from uuid import uuid4
from sqlalchemy import select, func
from test_v4 import client, create_lead, role_headers
from app.database import SessionLocal
from app.models import CommercialTask, LeadNote, Notification, Lead
from app.workflows import CommercialPlan
from app.config import settings


def prepare(client, lead=None, **changes):
    body = {'lead_id': lead or create_lead(client), 'request_key': str(uuid4()), 'text': 'Quiero información'}
    body.update(changes)
    return client.post('/api/workflows/plans', json=body)


def test_rules_apply_once_and_keep_delivery_untouched(client):
    lead = create_lead(client)
    response = prepare(client, lead)
    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan['mode'] == 'rules' and plan['status'] == 'prepared'
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CommercialTask)) == 0
    for _ in range(2):
        result = client.post(f"/api/workflows/plans/{plan['id']}/apply")
        assert result.status_code == 200, result.text
        assert result.json()['status'] == 'applied'
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CommercialTask)) == 1
        assert db.scalar(select(func.count()).select_from(LeadNote)) == 1
        assert db.scalar(select(func.count()).select_from(Notification).where(Notification.event_key == f"commercial_plan:{plan['id']}")) == 1
        assert db.get(Lead, lead).status == 'recibido'


def test_same_request_key_replays_and_rejects_changed_payload(client):
    lead = create_lead(client)
    key = str(uuid4())
    first = prepare(client, lead, request_key=key).json()
    assert prepare(client, lead, request_key=key).json()['id'] == first['id']
    assert prepare(client, lead, request_key=key, text='Otra consulta').status_code == 409


def test_changed_lead_invalidates_plan_without_creating_task(client):
    lead = create_lead(client)
    plan = prepare(client, lead).json()
    assert client.patch(f'/api/leads/{lead}', json={'status': 'contactado'}).status_code == 200
    assert client.post(f"/api/workflows/plans/{plan['id']}/apply").status_code == 409
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CommercialTask)) == 0


def test_same_owner_pending_task_is_reused_across_plans(client):
    lead = create_lead(client)
    for _ in range(2):
        plan = prepare(client, lead).json()
        assert client.post(f"/api/workflows/plans/{plan['id']}/apply").status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CommercialTask)) == 1


def test_closed_lead_rejected(client):
    lead = create_lead(client)
    client.patch(f'/api/leads/{lead}', json={'status': 'no_compro'})
    assert prepare(client, lead).status_code == 409


def test_discard_never_creates_actions(client):
    plan = prepare(client).json()
    assert client.post(f"/api/workflows/plans/{plan['id']}/dismiss").status_code == 200
    assert client.post(f"/api/workflows/plans/{plan['id']}/apply").status_code == 409
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CommercialTask)) == 0


def test_no_key_never_calls_provider(client, monkeypatch):
    from app import ai
    monkeypatch.setattr(ai, 'generate', lambda _: pytest.fail('External AI must not be called'))
    assert prepare(client, mode='ai', share_data=True).status_code == 503
    assert prepare(client, mode='rules').status_code == 200


def test_ai_requires_consent(client, monkeypatch):
    monkeypatch.setattr(settings, 'ai_enabled', True)
    monkeypatch.setattr(settings, 'openai_api_key', 'test-only')
    monkeypatch.setattr(settings, 'openai_model', 'test-only')
    assert prepare(client, mode='ai', share_data=False).status_code == 422


def test_ai_provider_uses_existing_quota_and_replay_no_charge(client, monkeypatch):
    from app import ai
    monkeypatch.setattr(settings, 'ai_enabled', True)
    monkeypatch.setattr(settings, 'openai_api_key', 'test-only')
    monkeypatch.setattr(settings, 'openai_model', 'test-only')
    monkeypatch.setattr(settings, 'ai_daily_call_limit', 1)
    calls = []
    def generate(context):
        calls.append(context)
        assert 'email' not in context
        return {'summary': 'Consulta', 'suggested_reply': 'Hola', 'next_action': 'Contactar', 'needs_human': True}
    monkeypatch.setattr(ai, 'generate', generate)
    lead = create_lead(client)
    key = str(uuid4())
    first = prepare(client, lead, request_key=key, mode='ai', share_data=True)
    assert first.status_code == 200, first.text
    assert prepare(client, lead, request_key=key, mode='ai', share_data=True).status_code == 200
    assert prepare(client, lead, mode='ai', share_data=True).status_code == 429
    assert len(calls) == 1


def test_vendor_scope_and_reassignment(client):
    headers, uid = role_headers('vendedor')
    lead = create_lead(client)
    assert client.post('/api/workflows/plans', headers=headers, json={'lead_id': lead, 'request_key': str(uuid4())}).status_code == 403
    client.patch(f'/api/leads/{lead}', json={'assigned_to_id': uid})
    plan = client.post('/api/workflows/plans', headers=headers, json={'lead_id': lead, 'request_key': str(uuid4())}).json()
    client.patch(f'/api/leads/{lead}', json={'assigned_to_id': None})
    assert client.post(f"/api/workflows/plans/{plan['id']}/apply", headers=headers).status_code == 403
    assert client.get('/api/workflows/plans', headers=headers).json() == []


def test_plans_private_and_batch_permission(client):
    plan = prepare(client).json()
    headers, _ = role_headers('supervisor_ventas')
    assert client.post(f"/api/workflows/plans/{plan['id']}/apply", headers=headers).status_code == 404
    headers, _ = role_headers('vendedor')
    assert client.post('/api/workflows/intake-batch', headers=headers).status_code == 403


def test_batch_progresses_beyond_first_25_and_does_not_duplicate(client):
    for i in range(27):
        assert client.post('/api/leads', json={'first_name': f'Test{i}', 'email': f'test{i}@example.com'}).status_code == 201
    first = client.post('/api/workflows/intake-batch')
    assert first.status_code == 200, first.text
    assert len(first.json()['items']) == 25
    assert len(client.post('/api/workflows/intake-batch').json()['items']) == 2
    assert client.post('/api/workflows/intake-batch').json()['items'] == []
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CommercialTask)) == 0
        assert db.scalar(select(func.count()).select_from(CommercialPlan)) == 27


def test_failed_ai_plan_has_visible_failure(client, monkeypatch):
    from app import ai
    from fastapi import HTTPException
    monkeypatch.setattr(settings, 'ai_enabled', True)
    monkeypatch.setattr(settings, 'openai_api_key', 'test-only')
    monkeypatch.setattr(settings, 'openai_model', 'test-only')
    def fail(_): raise HTTPException(502, 'Falló proveedor')
    monkeypatch.setattr(ai, 'generate', fail)
    assert prepare(client, mode='ai', share_data=True).status_code == 502
    plans = client.get('/api/workflows/plans').json()
    assert plans[0]['status'] == 'failed'
    assert client.post(f"/api/workflows/plans/{plans[0]['id']}/apply").status_code == 409


def test_n8n_scoped_key_disabled_by_default(client):
    assert client.post('/api/workflows/n8n/intake').status_code == 503


def test_n8n_key_only_prepares_plans_and_returns_counters(client, monkeypatch):
    from app.models import User
    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.email == 'admin@example.com'))
    monkeypatch.setattr(settings, 'workflow_n8n_enabled', True)
    monkeypatch.setattr(settings, 'workflow_n8n_key', 'test-only-scheduler-key-of-more-than-32-chars')
    monkeypatch.setattr(settings, 'workflow_n8n_owner_id', uid)
    create_lead(client)
    assert client.post('/api/workflows/n8n/intake').status_code == 401
    r = client.post('/api/workflows/n8n/intake', headers={'X-Workflow-Key': settings.workflow_n8n_key})
    assert r.status_code == 200, r.text
    assert r.json() == {'prepared': 1, 'limit': 25, 'mode': 'rules', 'requires_review': True}
    assert client.post('/api/workflows/n8n/intake', headers={'X-Workflow-Key': settings.workflow_n8n_key}).json()['prepared'] == 0
    assert client.get('/api/workflows/plans', headers={'Authorization': '', 'X-Workflow-Key': settings.workflow_n8n_key}).status_code in {401, 403}
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CommercialTask)) == 0


def test_n8n_blocks_in_demo_and_invalid_owner(client, monkeypatch):
    monkeypatch.setattr(settings, 'workflow_n8n_enabled', True)
    monkeypatch.setattr(settings, 'workflow_n8n_key', 'test-only-scheduler-key-of-more-than-32-chars')
    monkeypatch.setattr(settings, 'workflow_n8n_owner_id', 999999)
    assert client.post('/api/workflows/n8n/intake', headers={'X-Workflow-Key': settings.workflow_n8n_key}).status_code == 503
    monkeypatch.setattr(settings, 'demo_mode', True)
    assert client.post('/api/workflows/n8n/intake', headers={'X-Workflow-Key': settings.workflow_n8n_key}).status_code == 503


def test_concurrent_distinct_plans_reuse_one_pending_task(client):
    from concurrent.futures import ThreadPoolExecutor
    lead = create_lead(client)
    ids = [prepare(client, lead).json()['id'] for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda id: client.post(f'/api/workflows/plans/{id}/apply'), ids))
    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CommercialTask)) == 1


def test_course_change_invalidates_plan(client):
    course = client.post('/api/courses', json={'name':'Test course', 'description':'Original'}).json()['id']
    lead = create_lead(client)
    client.patch(f'/api/leads/{lead}', json={'course_id':course})
    plan = prepare(client, lead).json()
    with SessionLocal() as db:
        from app.models import Course
        db.get(Course, course).description = 'Updated information'
        db.commit()
    assert client.post(f"/api/workflows/plans/{plan['id']}/apply").status_code == 409
