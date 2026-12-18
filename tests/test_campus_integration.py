from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
import httpx
import pytest
from sqlalchemy import select,func
from test_v4 import client,create_lead,role_headers
from app import campus
from app.config import settings
from app.database import SessionLocal
from app.models import Course,CampusEnrollmentJob,CampusCohortLink,Outbox,Activity
HTTPX_CLIENT=httpx.Client

@pytest.fixture
def connected(monkeypatch):
    monkeypatch.setattr(settings,'demo_mode',False)
    monkeypatch.setattr(settings,'campus_integration_enabled',True)
    monkeypatch.setattr(settings,'campus_worker_enabled',False)
    monkeypatch.setattr(settings,'campus_api_url','https://campus.example.com')
    monkeypatch.setattr(settings,'campus_api_key','test-integration-key-with-at-least-32-characters')
    monkeypatch.setattr(settings,'campus_source_id','crm-test')


def setup_sale(client,reference='campus-ref',details=None):
    lead=create_lead(client)
    course=client.post('/api/courses',json={'name':'Curso conectado','campus_course_id':'42'}).json()['id']
    response=client.post('/api/sales',json={'lead_id':lead,'course_id':course,'amount':'100','payment_reference':reference,'details':details})
    assert response.status_code==201,response.text
    return response.json()['id'],lead,course


def install_transport(monkeypatch,handler):
    original=HTTPX_CLIENT
    monkeypatch.setattr(campus.httpx,'Client',lambda **kw:original(transport=httpx.MockTransport(handler),**kw))


def success(request):
    import json
    body=json.loads(request.content)
    return httpx.Response(200,json={'external_sale_id':body['external_sale_id'],'course_id':body['course_id'],'user_id':7,'enrollment_id':9,'student_created':True})


def test_confirmation_sends_once_and_exposes_status(client,connected,monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        assert request.headers['X-CRM-Source']=='crm-test'
        assert request.headers['X-CRM-Key']==settings.campus_api_key
        return success(request)
    install_transport(monkeypatch,handler)
    sale,_,_=setup_sale(client)
    for _ in range(2):
        response=client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
        assert response.status_code==200,response.text
        assert response.json()['campus_enrollment']['status']=='synced'
    assert len(calls)==1
    assert client.post(f'/api/campus/sales/{sale}/retry').json()['campus_enrollment']['status']=='synced'
    assert len(calls)==1
    with SessionLocal() as db:
        assert db.get(Outbox,db.get(CampusEnrollmentJob,sale).outbox_id).status=='completed'
        assert db.scalar(select(func.count()).select_from(Activity).where(Activity.action=='campus_enrollment_synced'))==1


def test_timeout_preserves_payment_and_retries_same_snapshot(client,connected,monkeypatch):
    calls=[]
    def timeout(request):calls.append(request.content);raise httpx.ReadTimeout('No response')
    install_transport(monkeypatch,timeout)
    sale,lead,course=setup_sale(client,details={'enrollment_email':' Student@example.com '})
    response=client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    assert response.status_code==200 and response.json()['status']=='confirmed'
    assert response.json()['campus_enrollment']['status']=='retry'
    assert response.json()['campus_enrollment']['email']=='student@example.com'
    assert client.put(f'/api/sales/{sale}/details',json={'enrollment_email':'other@example.com'}).status_code==409
    client.patch(f'/api/leads/{lead}',json={'email':'changed@example.com'})
    with SessionLocal() as db:db.get(Course,course).campus_course_id='99';db.commit()
    def ok(request):calls.append(request.content);return success(request)
    install_transport(monkeypatch,ok)
    result=client.post(f'/api/campus/sales/{sale}/retry')
    assert result.status_code==200 and result.json()['campus_enrollment']['status']=='synced'
    assert calls[0]==calls[1]
    assert result.json()['campus_enrollment']['campus_course_id']==42


def test_demo_never_calls_campus_even_if_flag_enabled(client,connected,monkeypatch):
    monkeypatch.setattr(settings,'demo_mode',True)
    install_transport(monkeypatch,lambda _:pytest.fail('Demo must not call campus'))
    sale,_,_=setup_sale(client)
    response=client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    assert response.json()['status']=='confirmed'
    assert response.json()['campus_enrollment']['status']=='blocked'
    assert response.json()['campus_enrollment']['attempts']==0


def test_missing_mapping_can_be_fixed_before_first_dispatch(client,connected,monkeypatch):
    calls=[]
    install_transport(monkeypatch,lambda req:calls.append(req) or success(req))
    sale,_,course=setup_sale(client)
    with SessionLocal() as db:db.get(Course,course).campus_course_id=None;db.commit()
    assert client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'}).json()['campus_enrollment']['status']=='blocked'
    assert not calls
    with SessionLocal() as db:db.get(Course,course).campus_course_id='42';db.commit()
    assert client.post(f'/api/campus/sales/{sale}/retry').json()['campus_enrollment']['status']=='synced'


def test_cohort_requires_explicit_link_not_default_course(client,connected,monkeypatch):
    install_transport(monkeypatch,success)
    sale,_,course=setup_sale(client)
    group=client.post(f'/api/courses/{course}/cohorts',json={'name':'Noche'}).json()['id']
    assert client.put(f'/api/sales/{sale}/details',json={'cohort_id':group}).status_code==200
    r=client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    assert r.json()['campus_enrollment']['status']=='blocked'
    with SessionLocal() as db:db.add(CampusCohortLink(cohort_id=group,campus_course_id=84));db.commit()
    assert client.post(f'/api/campus/sales/{sale}/retry').json()['campus_enrollment']['campus_course_id']==84


@pytest.mark.parametrize('status,expected',[(401,'blocked'),(403,'blocked'),(409,'blocked'),(500,'retry'),(429,'retry'),(302,'blocked')])
def test_remote_errors_do_not_roll_back_confirmation(client,connected,monkeypatch,status,expected):
    install_transport(monkeypatch,lambda _:httpx.Response(status,json={'detail':'private upstream data'}))
    sale,_,_=setup_sale(client)
    r=client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    assert r.status_code==200 and r.json()['status']=='confirmed'
    assert r.json()['campus_enrollment']['status']==expected
    assert 'private upstream data' not in r.text and settings.campus_api_key not in r.text


def test_retry_permissions_pending_sale_and_wrong_remote_response(client,connected,monkeypatch):
    sale,_,_=setup_sale(client)
    h,_=role_headers('vendedor')
    assert client.post(f'/api/campus/sales/{sale}/retry',headers=h).status_code==403
    assert client.post(f'/api/campus/sales/{sale}/retry').status_code==409
    install_transport(monkeypatch,lambda _:httpx.Response(200,json={'external_sale_id':'other','course_id':99,'user_id':7,'enrollment_id':9,'student_created':True}))
    r=client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    assert r.json()['campus_enrollment']['status']=='retry'


def test_worker_respects_retry_time_and_recovers_expired_lease(client,connected,monkeypatch):
    install_transport(monkeypatch,lambda _:httpx.Response(503))
    sale,_,_=setup_sale(client)
    client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    install_transport(monkeypatch,success)
    assert campus.run_pending()==0
    with SessionLocal() as db:
        job=db.get(CampusEnrollmentJob,sale);job.status='processing';job.lease_until=datetime.now(timezone.utc)-timedelta(seconds=1);job.next_attempt_at=datetime.now(timezone.utc)-timedelta(seconds=1);db.commit()
    assert campus.run_pending()==1
    assert client.get(f'/api/sales/{sale}').json()['campus_enrollment']['status']=='synced'


def test_same_job_concurrent_retry_has_one_remote_call(client,connected,monkeypatch):
    import threading
    sale,_,_=setup_sale(client)
    monkeypatch.setattr(settings,'campus_integration_enabled',False)
    client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    monkeypatch.setattr(settings,'campus_integration_enabled',True)
    entered=threading.Event();release=threading.Event();calls=[]
    def handler(req):calls.append(req);entered.set();release.wait(5);return success(req)
    install_transport(monkeypatch,handler)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(campus.dispatch_sale,sale,True)
        assert entered.wait(5)
        assert campus.dispatch_sale(sale,True) is False
        release.set();assert first.result() is True
    assert len(calls)==1


def test_mapping_catalog_and_credentials_not_exposed(client,connected,monkeypatch):
    install_transport(monkeypatch,lambda _:httpx.Response(200,json={'courses':[{'id':42,'titulo':'Campus curso','comision':'Noche','diplomatura':'Programa'}]}))
    course=client.post('/api/courses',json={'name':'Vínculo'}).json()['id']
    assert client.get('/api/campus/catalog').json()['courses'][0]['id']==42
    assert client.put('/api/campus/mappings',json={'course_id':course,'campus_course_id':42}).status_code==200
    assert client.put('/api/campus/mappings',json={'course_id':course,'campus_course_id':99}).status_code==400
    h,_=role_headers('vendedor')
    for path in ['/api/campus/status','/api/campus/mappings','/api/campus/catalog']:
        assert client.get(path,headers=h).status_code==403
        assert settings.campus_api_key not in client.get(path).text
