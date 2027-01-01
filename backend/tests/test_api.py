import importlib,os,sys,tempfile
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
temp = tempfile.mkdtemp(prefix='portfolio-test-')
os.environ['APP_DB']=str(Path(temp)/'test.db')
os.environ['OWNER_SETUP_TOKEN']='test-only-setup-token-1234567890123'
if 'main' in sys.modules: del sys.modules['main']
from main import app
client=TestClient(app)
assert client.post('/api/auth/register',json={'username':'qaowner','password':'DemoPassword123!','setup_token':'test-only-setup-token-1234567890123'}).status_code==201
assert client.post('/api/auth/login',json={'username':'qaowner','password':'DemoPassword123!'}).status_code==200

def test_health():
    r=client.get('/api/health')
    assert r.status_code==200 and r.json()['ok']

def test_initial_list():
    r=client.get('/api/items')
    assert r.status_code==200 and isinstance(r.json(),list)

def test_summary():
    r=client.get('/api/summary')
    assert r.status_code==200 and isinstance(r.json(),list)


# v0.3 regression tests
def test_filtered_report_and_csv_export():
    assert client.post('/api/items',json={'date':'2030-01-15','region':'QA-West','product':'Widget','revenue':125,'units':5}).status_code==201
    assert client.post('/api/items',json={'date':'2030-01-15','region':'QA-East','product':'Widget','revenue':50,'units':2}).status_code==201
    r=client.get('/api/report',params={'region':'QA-West'})
    assert r.status_code==200 and r.json()['total_revenue']==125
    csv_resp=client.get('/api/export.csv')
    assert csv_resp.status_code==200 and 'QA-West' in csv_resp.text
    assert client.post('/api/items',json={'date':'2030-01-15','region':'X','product':'X','revenue':-5,'units':1}).status_code==422



def test_v05_monthly_trends_and_safe_export():
    r=client.post('/api/items',json={'date':'2027-04-01','region':'=1+1','product':'Demo','revenue':20,'units':2})
    assert r.status_code==201
    assert any(x['month']=='2027-04' for x in client.get('/api/trends/monthly').json())
    assert "'=1+1" in client.get('/api/export.csv').text

def test_v05_authentication():
    with TestClient(app) as anonymous:
        assert anonymous.get('/api/items').status_code==401
        assert anonymous.post('/api/auth/register',json={'username':'intruder','password':'DemoPassword123!','setup_token':'bad'}).status_code==403

# v0.6 request-origin and owner audit regression
def test_v06_audit_record_and_cross_site_guard():
    attempted=client.post('/api/__audit_probe_404')
    assert attempted.status_code==404
    audit=client.get('/api/auth/audit')
    assert audit.status_code==200
    assert any(row['method']=='POST' and row['path']=='/api/__audit_probe_404'
               and row['status_code']==404 for row in audit.json())
    assert client.get('/api/auth/audit',params={'limit':201}).status_code==422
    blocked=client.post('/api/__audit_probe_404',headers={'sec-fetch-site':'cross-site'})
    assert blocked.status_code==403

def test_import_rejects_nonfinite_numbers_and_invalid_dates_atomically():
    def upload(text):
        return client.post('/api/import',files={'file':('synthetic.csv',text,'text/csv')})
    initial=len(client.get('/api/items').json())
    rejected=upload('date,region,product,revenue,units\n2030-01-01,West,Good,5,1\n2030-01-01,West,Bad,NaN,1\n')
    assert rejected.status_code==422
    assert len(client.get('/api/items').json())==initial
    assert upload('date,region,product,revenue,units\n2030-02-30,West,Bad,1,1\n').status_code==422
    assert client.post('/api/items',json={'date':'2030-02-30','region':'West','product':'Bad','revenue':1,'units':1}).status_code==422
    assert upload('date,region,product,revenue,units\n2030-02-28,West,Valid,10.5,2\n').json()['imported']==1


def test_import_preview_receipt_and_duplicate_protection():
    content='date,region,product,revenue,units\n2031-01-01,QA-Preview,Sample,7,2\n2031-01-01,QA-Preview,Sample,7,2\n'
    def upload(endpoint,body=content,params=None):
        return client.post(endpoint,params=params,files={'file':('sample.csv',body,'text/csv')})
    before=len(client.get('/api/items').json())
    preview=upload('/api/import/preview')
    assert preview.status_code==200 and preview.json()['repeated_records']==1
    assert preview.json()['preview_only'] and len(client.get('/api/items').json())==before
    digest=preview.json()['sha256']
    assert upload('/api/import',content.replace(',7,2',',8,2'),{'expected_sha256':digest}).status_code==409
    assert len(client.get('/api/items').json())==before
    assert upload('/api/import',params={'expected_sha256':digest}).json()['imported']==2
    assert upload('/api/import',params={'expected_sha256':digest}).json()['replayed']
    assert upload('/api/import/preview').json()['previously_imported']
    assert len(client.get('/api/items').json())==before+2
    assert upload('/api/import','date,region,product,revenue,units,units\n2030-01-01,X,Y,1,2,3\n').status_code==422
    assert upload('/api/import','date,region,product,revenue,units\n2030-01-01,X,Y,1,2,3\n').status_code==422
