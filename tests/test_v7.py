from datetime import datetime,timezone
import sqlite3
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import select,func
from test_v4 import client,role_headers,create_lead
from app.database import SessionLocal
from app.models import User,Lead,Sale,SecurityAudit,Activity,Outbox
from app.security import token_for,hash_password
from app.maintenance import snapshot,inspect_copy


def test_complete_commercial_flow_and_scope(client):
    seller_headers,seller=role_headers('vendedor')
    other_headers,_=role_headers('finanzas')
    course=client.post('/api/courses',json={'name':'Programa V7','currency':'ARS','price_on_request':True}).json()['id']
    lead=client.post('/api/leads',json={'first_name':' Lucia ','email':'lucia@example.com','course_id':course}).json()['id']
    assert client.get(f'/api/leads/{lead}',headers=seller_headers).status_code==403
    assert client.patch(f'/api/leads/{lead}',json={'assigned_to_id':seller}).status_code==200
    assert client.post(f'/api/leads/{lead}/contacts',headers=seller_headers,json={'channel':'phone','outcome':'interested','detail':'Solicita propuesta'}).status_code==201
    assert client.get(f'/api/leads/{lead}').json()['status']=='contactado'
    task=client.post('/api/tasks',headers=seller_headers,json={'lead_id':lead,'title':'Revisar propuesta','due_at':datetime.now(timezone.utc).isoformat()}).json()['id']
    assert client.post(f'/api/tasks/{task}/reschedule',headers=seller_headers,json={'due_at':'2026-12-10T10:00:00-03:00'}).status_code==200
    assert client.patch(f'/api/tasks/{task}',headers=seller_headers,json={'status':'done'}).status_code==200
    assert client.post(f'/api/leads/{lead}/notes',headers=other_headers,json={'text':'No autorizado'}).status_code==403
    sale=client.post('/api/sales',headers=seller_headers,json={'lead_id':lead,'course_id':course,'amount':'99.50','payment_reference':' V7-001 '})
    assert sale.status_code==201,sale.text
    sale_id=sale.json()['id']
    assert client.post(f'/api/sales/{sale_id}/confirm',headers=seller_headers,json={'reference':'V7-001'}).status_code==403
    assert client.post(f'/api/sales/{sale_id}/confirm',json={'reference':'incorrecta'}).status_code==400
    for _ in range(2):assert client.post(f'/api/sales/{sale_id}/confirm',json={'reference':'V7-001'}).status_code==200
    assert client.get(f'/api/leads/{lead}').json()['status']=='compro'
    assert client.patch(f'/api/leads/{lead}',json={'status':'pensando'}).status_code==409
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Activity).where(Activity.action=='payment_manually_confirmed'))==1
        assert db.scalar(select(func.count()).select_from(Outbox).where(Outbox.kind=='campus_enrollment_pending'))==1
    # Pending event remains a local record; there are no external campus calls.


def test_sale_currency_stays_fixed_and_inactive_courses_rejected(client):
    lead=create_lead(client)
    course=client.post('/api/courses',json={'name':'Moneda histórica','currency':'ars'}).json()['id']
    body={'lead_id':lead,'course_id':course,'amount':'50.25','payment_reference':'moneda'}
    sale=client.post('/api/sales',json=body)
    assert sale.status_code==201 and sale.json()['currency']=='ARS'
    assert client.patch(f'/api/courses/{course}',json={'currency':'USD'}).status_code==200
    assert client.get(f"/api/sales/{sale.json()['id']}").json()['currency']=='ARS'
    summary=client.get('/api/sales-summary').json()['totals_by_currency']
    assert summary['ARS']['pending']==50.25 and 'USD' not in summary
    assert client.post('/api/sales',json={**body,'payment_reference':' moneda '}).status_code==409
    assert client.patch(f'/api/courses/{course}',json={'active':False}).status_code==200
    assert client.post('/api/sales',json={**body,'payment_reference':'otra'}).status_code==400
    assert client.post('/api/leads',json={'first_name':'Nueva','email':'nueva@example.com','course_id':course}).status_code==400
    assert client.post('/api/leads-import',json={'csv_text':f'first_name,email,course_id\nNueva,nueva@example.com,{course}','commit':True}).json()['created']==0


def test_legacy_sale_currency_is_preserved_before_course_change(client):
    lead=create_lead(client);course=client.post('/api/courses',json={'name':'Legacy','currency':'BOB'}).json()['id']
    with SessionLocal() as db:
        db.add(Sale(lead_id=lead,course_id=course,amount=10,payment_reference='legacy'));db.commit()
    assert client.patch(f'/api/courses/{course}',json={'currency':'USD'}).status_code==200
    assert client.get('/api/sales').json()[0]['currency']=='BOB'


@pytest.mark.parametrize('path,body',[
    ('/api/leads',{'first_name':'   ','email':'a@example.com'}),
    ('/api/courses',{'name':'   '}),
    ('/api/courses',{'name':'A','currency':'pesos'}),
    ('/api/users',{'email':'a@example.com','full_name':' ','password':'abcdefgh123456'}),
])
def test_required_business_fields(client,path,body):
    assert client.post(path,json=body).status_code==422


def test_sale_precision_and_nonblank_notes_contacts(client):
    lead=create_lead(client);course=client.post('/api/courses',json={'name':'Curso'}).json()['id']
    for amount,reference in [('1.001','ref'),('1','   '),('10000000000.00','ref')]:
        assert client.post('/api/sales',json={'lead_id':lead,'course_id':course,'amount':amount,'payment_reference':reference}).status_code==422
    assert client.post(f'/api/leads/{lead}/notes',json={'text':'   '}).status_code==422
    assert client.post(f'/api/leads/{lead}/contacts',json={'channel':'phone','outcome':'no_answer','detail':'  '}).status_code==422


def test_password_change_revokes_all_existing_tokens(client):
    previous=client.headers['Authorization']
    second=client.post('/api/auth/login',json={'email':'admin@example.com','password':'test-password-123'}).json()['access_token']
    new='a-new-password-12345'
    assert client.post('/api/auth/change-password',json={'current_password':'wrong','new_password':new}).status_code==400
    assert client.post('/api/auth/change-password',json={'current_password':'test-password-123','new_password':'short'}).status_code==422
    assert client.post('/api/auth/change-password',json={'current_password':'test-password-123','new_password':new}).status_code==200
    for token in [previous,'Bearer '+second]:assert client.get('/api/auth/me',headers={'Authorization':token}).status_code==401
    assert client.post('/api/auth/login',json={'email':'admin@example.com','password':'test-password-123'}).status_code==401
    assert client.post('/api/auth/login',json={'email':'admin@example.com','password':new}).status_code==200
    with SessionLocal() as db:
        assert db.scalar(select(SecurityAudit.action))=='password_changed'


def test_reset_scope_and_role_changes_revoke_tokens(client):
    seller_headers,seller=role_headers('vendedor');admin_headers,_=role_headers('direccion_administrativa')
    super_id=client.get('/api/auth/me').json()['id']
    assert client.post(f'/api/users/{seller}/reset-password',headers=seller_headers,json={'new_password':'new-password-1234'}).status_code==403
    assert client.post(f'/api/users/{super_id}/reset-password',headers=admin_headers,json={'new_password':'new-password-1234'}).status_code==403
    assert client.post(f'/api/users/{seller}/reset-password',json={'new_password':'new-password-1234'}).status_code==200
    assert client.get('/api/auth/me',headers=seller_headers).status_code==401
    token=client.post('/api/auth/login',json={'email':'vendedor@example.com','password':'new-password-1234'}).json()['access_token']
    assert client.patch(f'/api/users/{seller}',json={'role':'marketing'}).status_code==200
    assert client.get('/api/auth/me',headers={'Authorization':'Bearer '+token}).status_code==401
    assert client.patch(f'/api/users/{super_id}',json={'role':'admin'}).status_code==409


def test_revoke_sessions_and_operations_permissions(client):
    seller_headers,_=role_headers('vendedor')
    assert client.get('/api/operations/status',headers=seller_headers).status_code==403
    result=client.get('/api/operations/status')
    assert result.status_code==200
    assert 'jwt_secret' not in result.text and 'test-password' not in result.text
    assert next(x for x in result.json()['checks'] if x['key']=='whatsapp')['status']=='pending'
    assert client.post('/api/auth/revoke-sessions').status_code==200
    assert client.get('/api/auth/me').status_code==401


def test_backup_restore_counts_and_refuse_overwrite(tmp_path):
    source=tmp_path/'source.db';backup=tmp_path/'backup.db';restored=tmp_path/'restored.db'
    with sqlite3.connect(source) as db:
        for table in ['users','leads','courses','sales']:db.execute(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO leads(value) VALUES ('prueba')")
    report=snapshot(source,backup)
    assert report['counts']['leads']==1
    assert snapshot(backup,restored)['counts']==report['counts']
    assert inspect_copy(restored)['counts']==report['counts']
    with pytest.raises(FileExistsError):snapshot(source,backup)
    with pytest.raises(ValueError):snapshot(source,source)
    with pytest.raises(ValueError):snapshot(tmp_path/'missing.db',tmp_path/'new.db')
    assert not (tmp_path/'new.db').exists()
    assert backup.stat().st_mode&0o777==0o600


def test_seller_cannot_lose_access_while_work_is_assigned(client):
    _,seller=role_headers('vendedor');lead=create_lead(client)
    client.patch(f'/api/leads/{lead}',json={'assigned_to_id':seller})
    assert client.patch(f'/api/users/{seller}',json={'active':False}).status_code==409
    assert client.patch(f'/api/users/{seller}',json={'role':'marketing'}).status_code==409
    client.patch(f'/api/leads/{lead}',json={'assigned_to_id':None})
    assert client.patch(f'/api/users/{seller}',json={'active':False}).status_code==200


def test_concurrent_payment_confirmation_has_one_effect(client):
    lead=create_lead(client);course=client.post('/api/courses',json={'name':'Concurrencia'}).json()['id']
    sale=client.post('/api/sales',json={'lead_id':lead,'course_id':course,'amount':'100','payment_reference':'concurrente'}).json()['id']
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses=list(pool.map(lambda _:client.post(f'/api/sales/{sale}/confirm',json={'reference':'concurrente'}),range(2)))
    assert all(r.status_code==200 for r in responses)
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Activity).where(Activity.action=='payment_manually_confirmed'))==1
        assert db.scalar(select(func.count()).select_from(Outbox).where(Outbox.kind=='campus_enrollment_pending'))==1


def test_online_backup_preserves_committed_wal_rows(tmp_path):
    path=tmp_path/'wal.db'
    with sqlite3.connect(path) as connection:
        connection.execute('PRAGMA journal_mode=WAL')
        for table in ['users','leads','courses','sales']:connection.execute(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY, value TEXT)')
        connection.execute("INSERT INTO leads VALUES(1,'contenido que debe recuperarse')");connection.commit()
        backup=tmp_path/'online.db';snapshot(path,backup)
    restored=tmp_path/'restored.db';snapshot(backup,restored)
    with sqlite3.connect(restored) as db:
        assert db.execute('SELECT value FROM leads WHERE id=1').fetchone()[0]=='contenido que debe recuperarse'


def test_console_recovery_and_backup_commands(client,tmp_path,monkeypatch,capsys):
    import sys
    from app import maintenance
    from app.config import settings
    path=tmp_path/'complete-backup.db'
    monkeypatch.setattr(sys,'argv',['maintenance','backup','--output',str(path)])
    maintenance.main()
    assert Path(str(path)+'.json').exists()
    monkeypatch.setattr(sys,'argv',['maintenance','verify',str(path)])
    maintenance.main()
    restored=tmp_path/'restored.db'
    monkeypatch.setattr(sys,'argv',['maintenance','restore-copy',str(path),'--output',str(restored)])
    maintenance.main()
    assert inspect_copy(restored)['counts']==inspect_copy(path)['counts']
    new_password='console-password-12345'
    monkeypatch.setattr(maintenance.getpass,'getpass',lambda _:new_password)
    monkeypatch.setattr(sys,'argv',['maintenance','reset-password','--email','admin@example.com'])
    maintenance.main()
    assert client.get('/api/auth/me').status_code==401
    assert client.post('/api/auth/login',json={'email':'admin@example.com','password':new_password}).status_code==200
    assert new_password not in capsys.readouterr().out
