import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,timezone
import httpx
from sqlalchemy import select,func
from test_v4 import client,role_headers
from test_campus_integration import connected,setup_sale,install_transport,success
from app import campus
from app.config import settings
from app.database import SessionLocal
from app.models import (CampusEnrollmentJob,CampusEnrollmentVerification,CampusCohortLink,
                        CampusCatalogSnapshot,Course,Notification,Activity)

CATALOG={'courses':[{'id':42,'titulo':'Web','comision_id':8,'comision':'Noche','diplomatura':'Programación','periodo':'2027'}]}

def verified(sale,**changes):
    return {'external_sale_id':f'sale-{sale}','course_id':42,'user_id':7,'enrollment_id':9,
            'student_created':True,'verified':True,'email':'ana@example.com','course_title':'Web',
            'comision_id':8,'comision':'Noche',**changes}

def make_synced(client,monkeypatch,reference='campus-ref'):
    install_transport(monkeypatch,success)
    sale,lead,course=setup_sale(client,reference)
    assert client.post(f'/api/sales/{sale}/confirm',json={'reference':reference}).json()['campus_enrollment']['status']=='synced'
    return sale,lead,course


def test_blank_mapping_never_silently_unlinks_and_save_is_read_back(client,connected,monkeypatch):
    install_transport(monkeypatch,lambda _:httpx.Response(200,json=CATALOG))
    _,_,course=setup_sale(client)
    cohort=client.post(f'/api/courses/{course}/cohorts',json={'name':'Noche'}).json()['id']
    body={'course_id':course,'cohort_id':cohort,'campus_course_id':42}
    response=client.put('/api/campus/mappings',json=body)
    assert response.status_code==200,response.text
    assert response.json()['mapping']==body
    assert client.get('/api/campus/mappings').json()['cohorts'][0]['campus_course_id']==42
    assert client.put('/api/campus/mappings',json={**body,'campus_course_id':None}).status_code==422
    assert client.get('/api/campus/mappings').json()['cohorts'][0]['campus_course_id']==42
    assert client.put('/api/campus/mappings',json={**body,'campus_course_id':None,'remove':True}).status_code==200
    assert client.get('/api/campus/mappings').json()['cohorts'][0]['campus_course_id'] is None


def test_mapping_fix_queues_unsent_job_without_reconfirming_payment(client,connected,monkeypatch):
    sale,_,course=setup_sale(client)
    cohort=client.post(f'/api/courses/{course}/cohorts',json={'name':'Noche'}).json()['id']
    client.put(f'/api/sales/{sale}/details',json={'cohort_id':cohort})
    calls=[]
    install_transport(monkeypatch,lambda r:calls.append(r.method) or httpx.Response(200,json=CATALOG))
    assert client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'}).json()['campus_enrollment']['status']=='blocked'
    result=client.put('/api/campus/mappings',json={'course_id':course,'cohort_id':cohort,'campus_course_id':42})
    assert result.json()['recovered']==1 and calls==['GET']
    with SessionLocal() as db:
        assert db.get(CampusEnrollmentJob,sale).status=='pending'
    install_transport(monkeypatch,success)
    assert campus.run_pending()==1
    assert campus.run_pending()==0


def test_temporary_failure_retries_past_fifth_attempt_and_notices_do_not_repeat(client,connected,monkeypatch):
    install_transport(monkeypatch,lambda _:httpx.Response(503))
    sale,_,_=setup_sale(client)
    client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    for _ in range(6):
        with SessionLocal() as db:
            db.get(CampusEnrollmentJob,sale).next_attempt_at=datetime.now(timezone.utc)-timedelta(seconds=1);db.commit()
        campus.run_pending()
    with SessionLocal() as db:
        j=db.get(CampusEnrollmentJob,sale)
        assert j.attempts==7 and j.status=='retry'
        count=db.scalar(select(func.count()).select_from(Notification).where(Notification.event_key==f'campus:delivery:{sale}'))
        assert count==1
        j.next_attempt_at=datetime.now(timezone.utc)-timedelta(seconds=1);db.commit()
    install_transport(monkeypatch,success)
    assert campus.run_pending()==1


def test_verification_is_get_only_and_compares_student_course_and_group(client,connected,monkeypatch):
    sale,_,_=make_synced(client,monkeypatch)
    calls=[]
    def handler(r):
        calls.append(r)
        assert r.method=='GET' and r.url.path==f'/integrations/crm/enrollments/sale-{sale}'
        return httpx.Response(200,json=verified(sale))
    install_transport(monkeypatch,handler)
    response=client.post(f'/api/campus/sales/{sale}/verify')
    v=response.json()['campus_enrollment']['verification']
    assert v['status']=='verified' and v['campus_cohort_id']==8 and v['course_title']=='Web'
    assert campus.verify_sale(sale) is False
    assert len(calls)==1
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Activity).where(Activity.action=='campus_enrollment_verified'))==1


import pytest
@pytest.mark.parametrize('changes',[{'course_id':99},{'user_id':8},{'enrollment_id':10},{'email':'other@example.com'},{'external_sale_id':'sale-other'},{'verified':False},{'comision_id':9}])
def test_mismatches_never_claim_verified_or_recreate_an_enrollment(client,connected,monkeypatch,changes):
    sale,_,_=make_synced(client,monkeypatch)
    with SessionLocal() as db:db.get(CampusEnrollmentVerification,sale).expected_cohort_id=8;db.commit()
    calls=[]
    install_transport(monkeypatch,lambda r:calls.append(r.method) or httpx.Response(200,json=verified(sale,**changes)))
    result=client.post(f'/api/campus/sales/{sale}/verify').json()['campus_enrollment']
    assert result['status']=='synced' and result['verification']['status']=='blocked'
    assert calls==['GET']


def test_verification_retries_temporary_failure_and_missing_receipt_is_not_recreated(client,connected,monkeypatch):
    sale,_,_=make_synced(client,monkeypatch)
    install_transport(monkeypatch,lambda _:httpx.Response(503))
    assert not campus.verify_sale(sale)
    with SessionLocal() as db:
        v=db.get(CampusEnrollmentVerification,sale);assert v.status=='retry'
        v.next_attempt_at=datetime.now(timezone.utc)-timedelta(seconds=1);db.commit()
    install_transport(monkeypatch,lambda _:httpx.Response(200,json=verified(sale)))
    assert campus.verify_sale(sale)
    calls=[]
    install_transport(monkeypatch,lambda r:calls.append(r.method) or httpx.Response(404))
    assert not campus.verify_sale(sale,True)
    assert calls==['GET']
    with SessionLocal() as db:
        assert db.get(CampusEnrollmentJob,sale).status=='synced'
        assert db.get(CampusEnrollmentVerification,sale).status=='blocked'


def test_verification_lease_prevents_concurrent_reads(client,connected,monkeypatch):
    sale,_,_=make_synced(client,monkeypatch)
    entered=threading.Event();release=threading.Event();calls=[]
    def handler(r):calls.append(r);entered.set();release.wait(5);return httpx.Response(200,json=verified(sale))
    install_transport(monkeypatch,handler)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(campus.verify_sale,sale)
        assert entered.wait(5)
        assert campus.verify_sale(sale) is False
        release.set();assert first.result() is True
    assert len(calls)==1


def test_catalog_refresh_preserves_links_and_exposes_removed_remote_course(client,connected,monkeypatch):
    sale,_,course=setup_sale(client)
    calls=[]
    install_transport(monkeypatch,lambda r:calls.append(r.method) or httpx.Response(200,json=CATALOG))
    assert campus.sync_catalog()==CATALOG['courses']
    assert campus.sync_catalog() is None and calls==['GET']
    response=client.get(f'/api/campus/sales/{sale}/preflight')
    assert response.json()['ready'] and response.json()['campus_cohort']=='Noche'
    install_transport(monkeypatch,lambda _:httpx.Response(200,json={'courses':[]}))
    campus.sync_catalog(True)
    assert not client.get(f'/api/campus/sales/{sale}/preflight').json()['ready']
    with SessionLocal() as db:assert db.get(Course,course).campus_course_id=='42'


def test_sales_access_and_failed_catalog_preserve_last_snapshot(client,connected,monkeypatch):
    sale,_,_=setup_sale(client)
    install_transport(monkeypatch,lambda _:httpx.Response(200,json=CATALOG))
    campus.sync_catalog(True)
    install_transport(monkeypatch,lambda _:httpx.Response(503))
    assert campus.sync_catalog(True) is None
    o=client.get('/api/campus/operations').json()
    assert o['catalog'][0]['id']==42 and o['catalog_error']
    h,_=role_headers('vendedor')
    assert client.get('/api/campus/operations',headers=h).status_code==403
    assert client.get(f'/api/campus/sales/{sale}/preflight',headers=h).status_code==403
    assert client.post(f'/api/campus/sales/{sale}/verify',headers=h).status_code==403


def test_cycle_verifies_without_second_post_and_does_not_sweep_historical_sales(client,connected,monkeypatch):
    sale,_,_=make_synced(client,monkeypatch)
    calls=[]
    def handler(r):
        calls.append((r.method,r.url.path))
        return httpx.Response(200,json=CATALOG if r.url.path.endswith('/courses') else verified(sale))
    install_transport(monkeypatch,handler)
    assert campus.run_cycle()=={'enrolled':0,'verified':1,'recovered':0}
    assert campus.run_cycle()=={'enrolled':0,'verified':0,'recovered':0}
    assert all(method=='GET' for method,_ in calls)


def test_worker_enabled_confirmation_captures_expected_group_before_delivery(client,connected,monkeypatch):
    monkeypatch.setattr(settings,'campus_worker_enabled',True)
    def handler(r):
        if r.method=='GET':return httpx.Response(200,json=CATALOG)
        return success(r)
    install_transport(monkeypatch,handler)
    sale,_,_=setup_sale(client)
    result=client.post(f'/api/sales/{sale}/confirm',json={'reference':'campus-ref'})
    assert result.json()['campus_enrollment']['status']=='synced'
    with SessionLocal() as db:
        v=db.get(CampusEnrollmentVerification,sale)
        assert v.expected_cohort_id==8 and v.expected_cohort_known
    install_transport(monkeypatch,lambda _:httpx.Response(200,json=verified(sale,comision_id=9)))
    assert campus.verify_sale(sale) is False


def test_one_broken_job_does_not_starve_the_rest():
    calls=[]
    def run(sale_id):
        calls.append(sale_id)
        if sale_id==1:raise RuntimeError('Storage interrupted')
        return True
    assert campus.process_ids([1,2],run)==1 and calls==[1,2]


def test_first_catalog_refresh_can_run_concurrently_with_the_worker(client,connected,monkeypatch):
    barrier=threading.Barrier(2)
    def handler(r):
        barrier.wait(timeout=5)
        return httpx.Response(200,json=CATALOG)
    install_transport(monkeypatch,handler)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:campus.sync_catalog(True),range(2)))
    assert results==[CATALOG['courses'],CATALOG['courses']]
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(CampusCatalogSnapshot))==1
