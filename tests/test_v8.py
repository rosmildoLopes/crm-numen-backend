from datetime import date
from urllib.parse import urlsplit,parse_qs
import pytest
from sqlalchemy import select,func,create_engine,inspect
from test_v4 import client,role_headers,create_lead
from app.database import SessionLocal,Base
from app.models import Sale,SaleDetails,Activity,Outbox,Course,CourseCatalog,User


def course(client,name='Programa V8'):
    r=client.post('/api/courses',json={'name':name,'currency':'ARS','price_on_request':True});assert r.status_code==201,r.text;return r.json()['id']

def cohort(client,course_id,name='Marzo · Noche'):
    r=client.post(f'/api/courses/{course_id}/cohorts',json={'name':name,'schedule':'Martes 19 h','starts_on':'2027-03-01'});assert r.status_code==201,r.text;return r.json()['id']

def details(cohort_id=None):return {'document_number':'12345678','enrollment_email':'inscripcion@example.com','has_registration_fee':True,'registration_fee':'100','payment_method':'credit','installments':6,'cohort_id':cohort_id,'enrolled_on':'2026-12-11'}


def test_full_enrollment_and_legacy_sale_are_preserved(client):
    lead=create_lead(client);c=course(client);g=cohort(client,c)
    body={'lead_id':lead,'course_id':c,'amount':'1000','payment_reference':'V8','details':details(g)}
    r=client.post('/api/sales',json=body);assert r.status_code==201,r.text
    sale=r.json();assert sale['details']['cohort_name']=='Marzo · Noche'
    assert sale['details']['document_number']=='12345678'
    assert sale['details']['enrolled_on']=='2026-12-11' and sale['details']['installments']==6
    assert client.get(f"/api/sales/{sale['id']}").json()['details']==sale['details']
    assert client.post('/api/sales',json={**body,'payment_reference':'Sin datos','details':None}).json()['details'] is None
    assert client.put(f"/api/sales/{sale['id']}/details",json={**details(g),'has_registration_fee':False,'registration_fee':None,'payment_method':'transfer','installments':None}).status_code==200
    with SessionLocal() as db:
        activities=' '.join(x.detail for x in db.scalars(select(Activity)).all())
        assert '12345678' not in activities and 'inscripcion@example.com' not in activities
    assert client.get('/api/sales-summary').json()['totals_by_currency']['ARS']['pending']==2000


@pytest.mark.parametrize('change',[
    {'has_registration_fee':True,'registration_fee':None},
    {'has_registration_fee':False,'registration_fee':'10'},
    {'payment_method':'credit','installments':None},
    {'payment_method':'debit','installments':3},
    {'installments':5}, {'enrolled_on':'no-es-fecha'}, {'document_number':'   '},
    {'enrollment_email':'no-es-mail'}, {'registration_fee':'1001'},
])
def test_sale_detail_validation(client,change):
    lead=create_lead(client);c=course(client)
    r=client.post('/api/sales',json={'lead_id':lead,'course_id':c,'amount':'1000','payment_reference':'invalid','details':{**details(),**change}})
    assert r.status_code==422,r.text
    assert client.get('/api/sales').json()==[]


def test_cohort_course_binding_archive_and_snapshot(client):
    c=course(client);other=course(client,'Otro programa');g=cohort(client,c);lead=create_lead(client)
    body={'lead_id':lead,'course_id':other,'amount':'1000','payment_reference':'mismatch','details':details(g)}
    assert client.post('/api/sales',json=body).status_code==400
    r=client.post('/api/sales',json={**body,'course_id':c});assert r.status_code==201,r.text
    sale=r.json()['id']
    assert client.put(f'/api/cohorts/{g}',json={'name':'Nombre corregido','active':False}).status_code==200
    assert client.get(f'/api/sales/{sale}').json()['details']['cohort_name']=='Marzo · Noche'
    assert client.post('/api/sales',json={**body,'course_id':c,'payment_reference':'nueva'}).status_code==400
    assert client.put(f'/api/sales/{sale}/details',json=details(g)).status_code==200
    assert client.post(f'/api/courses/{c}/cohorts',json={'name':'Nombre corregido'}).status_code==409


def test_sale_details_respect_seller_scope_and_confirmation(client):
    lead=create_lead(client);c=course(client);g=cohort(client,c)
    sale=client.post('/api/sales',json={'lead_id':lead,'course_id':c,'amount':'1000','payment_reference':'scope'}).json()['id']
    h,seller=role_headers('vendedor')
    assert client.put(f'/api/sales/{sale}/details',json=details(g),headers=h).status_code==403
    assert client.get(f'/api/sales/{sale}',headers=h).status_code==403
    assert client.patch(f'/api/leads/{lead}',json={'assigned_to_id':seller}).status_code==200
    assert client.put(f'/api/sales/{sale}/details',json=details(g),headers=h).status_code==200
    client.post(f'/api/sales/{sale}/confirm',json={'reference':'scope'})
    assert client.put(f'/api/sales/{sale}/details',json=details(g),headers=h).status_code==403
    assert client.put(f'/api/sales/{sale}/details',json=details(g)).status_code==200
    marketing,_=role_headers('marketing')
    assert client.get(f'/api/sales/{sale}',headers=marketing).status_code==403


def test_school_short_name_preserves_official_name_and_permissions(client):
    c=course(client)
    with SessionLocal() as db:db.get(CourseCatalog,c).school='Escuela de Tecnología y Negocios';db.commit()
    r=client.put('/api/school-labels',json={'school':'Escuela de Tecnología y Negocios','short_name':'Tecnología'})
    assert r.status_code==200 and r.json()['updated']==1
    item=next(x for x in client.get('/api/courses').json() if x['id']==c)
    assert item['school_short_name']=='Tecnología' and item['school']=='Escuela de Tecnología y Negocios' and item['name']=='Programa V8'
    h,_=role_headers('vendedor')
    assert client.put('/api/school-labels',json={'school':item['school'],'short_name':'Otra'},headers=h).status_code==403
    assert client.post(f'/api/courses/{c}/cohorts',json={'name':'No autorizado'},headers=h).status_code==403


def test_library_folders_draft_rendering_no_delivery(client):
    lead=create_lead(client);c=course(client)
    client.patch(f'/api/leads/{lead}',json={'course_id':c,'source':'web_pre_registration'})
    folder=client.post('/api/mail-folders',json={'name':'Información de cursos'}).json()['id']
    assert client.post('/api/mail-folders',json={'name':' información de cursos '}).status_code==409
    t=client.post('/api/mail-library',json={'name':'Información programa','folder_id':folder,'course_id':c,'subject':'Hola {first_name} & consulta','body':'Programa: {course_name}\nNombre: {first_name} {last_name}'})
    assert t.status_code==201,t.text
    with SessionLocal() as db:before=db.scalar(select(func.count()).select_from(Outbox))
    r=client.post(f'/api/leads/{lead}/email-draft',json={'template_id':t.json()['id']})
    assert r.status_code==200 and r.json()['sent'] is False
    params=parse_qs(urlsplit(r.json()['gmail_url']).query)
    assert params['to']==['ana@example.com'] and params['su']==['Hola Ana & consulta']
    assert 'Programa V8' in params['body'][0]
    with SessionLocal() as db:assert db.scalar(select(func.count()).select_from(Outbox))==before
    assert client.put(f'/api/mail-folders/{folder}',json={'name':'Programas'}).status_code==200
    assert client.get('/api/mail-library').json()[0]['folder_id']==folder
    assert client.get(f'/api/leads/{lead}').json()['source']=='web_pre_registration'


@pytest.mark.parametrize('field,value',[('subject','Hola\nBcc: x'),('subject','Hola {secret}'),('body','Hola {bad.field}'),('name','   ')])
def test_template_validation(client,field,value):
    body={'name':'Plantilla','subject':'Información','body':'Hola {first_name}'}
    assert client.post('/api/mail-library',json={**body,field:value}).status_code==422


def test_drafts_archival_and_permissions(client):
    lead=create_lead(client);c=course(client)
    body={'name':'Información','subject':'Curso','body':'Hola {first_name}','course_id':c}
    t=client.post('/api/mail-library',json=body).json()['id']
    assert client.post(f'/api/leads/{lead}/email-draft',json={'template_id':t}).status_code==409
    h,seller=role_headers('vendedor')
    assert client.post(f'/api/leads/{lead}/email-draft',json={'subject':'Libre'},headers=h).status_code==403
    client.patch(f'/api/leads/{lead}',json={'assigned_to_id':seller,'course_id':c})
    assert client.post(f'/api/leads/{lead}/email-draft',json={'template_id':t},headers=h).status_code==200
    assert client.post('/api/mail-library',json=body,headers=h).status_code==403
    assert client.get('/api/mail-library/catalog',headers=h).status_code==200
    assert client.put(f'/api/mail-library/{t}',json={**body,'active':False}).status_code==200
    assert client.get('/api/mail-library/catalog',headers=h).json()['templates']==[]
    assert client.post(f'/api/leads/{lead}/email-draft',json={'template_id':t},headers=h).status_code==404
    assert client.post(f'/api/leads/{lead}/email-draft',json={'subject':'Hola\r\nBcc: alguien'}).status_code==422


def test_old_database_upgrade_adds_tables_without_replacing_records(tmp_path):
    import sqlite3
    from pathlib import Path
    path=tmp_path/'old.db'
    with sqlite3.connect(path) as db:
        db.executescript((Path(__file__).parent/'v5_schema.sql').read_text())
        db.execute("INSERT INTO leads (id,first_name,last_name,email,phone,source,status,created_at,updated_at) VALUES(1,'Anterior','','anterior@example.com','','whatsapp','recibido',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)")
    engine=create_engine('sqlite:///'+str(path));Base.metadata.create_all(engine)
    with engine.connect() as db:
        from sqlalchemy import text
        assert db.execute(text('SELECT first_name FROM leads WHERE id=1')).scalar()=='Anterior'
    assert {'sale_details','course_cohorts','mail_folders','mail_library_templates'}.issubset(inspect(engine).get_table_names())
    engine.dispose()


def test_long_gmail_message_uses_copy_fallback_without_losing_text(client):
    lead=create_lead(client);body='Información académica extensa. '*500
    r=client.post(f'/api/leads/{lead}/email-draft',json={'subject':'Programa completo','body':body})
    assert r.status_code==200
    data=r.json();assert data['copy_body_required'] is True and data['body']==body
    assert 'body' not in parse_qs(urlsplit(data['gmail_url']).query)
    assert parse_qs(urlsplit(data['gmail_url']).query)['to']==['ana@example.com']


def test_course_readers_can_see_cohorts_but_cannot_manage_them(client):
    c=course(client);cohort(client,c)
    h,_=role_headers('docente')
    assert client.get('/api/courses',headers=h).status_code==200
    assert len(client.get('/api/cohorts',headers=h).json())==1
    assert client.post(f'/api/courses/{c}/cohorts',json={'name':'No autorizado'},headers=h).status_code==403
