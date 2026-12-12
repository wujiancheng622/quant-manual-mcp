import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from manual_mcp.paths import Settings


SHA = 'aabbcc11'+'4'*56
RECON_SHA = 'cceeff22'+'6'*56
CID = 's-1111111111111111'
RECON_ID = 's-2222222222222222'


def put(root,name,data):
    path = root/name
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8')
    return path


def make_settings(project):
    s = Settings(project,timeout=90,startup_timeout=1,reference_roots=(project,))
    s.catalog.mkdir(parents=True)
    inbox = s.catalog/'research_materials'/'inbox'
    inbox.mkdir(parents=True)
    (inbox/'untouched.pdf').write_bytes(b'untouched intake fixture')
    s.jobs.mkdir(parents=True)
    with closing(sqlite3.connect(s.catalog/'strategies.sqlite3')) as db, db:
        db.executescript("""
        CREATE TABLE entries(id TEXT PRIMARY KEY,title TEXT,variant TEXT,family TEXT,url TEXT,record_json TEXT);
        CREATE TABLE aliases(url TEXT PRIMARY KEY,entry_id TEXT);
        CREATE TABLE history(event_id INTEGER PRIMARY KEY,entry_id TEXT,at TEXT,record_json TEXT);
        """)
        for cid,sha,variant in ((CID,SHA,'原版'),(RECON_ID,RECON_SHA,'重建')):
            db.execute("INSERT INTO entries VALUES (?,?,?,?,?,?)",(cid,'趋势轮动',variant,'ETF','https://example.test/'+variant,
                       json.dumps({'pdf_sha256':sha,'broker':'东岸券商','research_status':'pending'})))
        db.execute("INSERT INTO aliases VALUES (?,?)",('https://example.test/trend',CID))
    with closing(sqlite3.connect(s.runtime/'queue.sqlite3')) as db, db:
        db.executescript("""
        CREATE TABLE queue(sha TEXT PRIMARY KEY,original TEXT,title TEXT,status TEXT,detail TEXT,candidate TEXT,
                           updated TEXT,v1 TEXT,net_cagr REAL,mdd REAL,mail TEXT,retest TEXT,pending_audit TEXT);
        """)
        db.execute("INSERT INTO queue VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (SHA,'D:/inbox/report.pdf','趋势轮动','passed','原版',CID,'2026-12-02','PASS',.11,.19,'SMTP_ACCEPTED',None,None))
        db.execute("INSERT INTO queue VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (RECON_SHA,'D:/inbox/diagnostic.pdf','趋势轮动','v1_diagnostic_fail','重建',RECON_ID,
                    '2026-12-03',None,None,None,None,None,None))
    job = s.jobs/SHA
    job.mkdir()
    (job/'source.pdf').write_bytes(b'synthetic paper')
    (job/'source.txt').write_text('冻结规则：使用 20 日均线。',encoding='utf-8')
    (job/'ledger.csv').write_text('date,nav\n2026-11-18,100\n2026-11-19,125\n2026-11-20,100\n',encoding='utf-8')
    ledger = hashlib.sha256((job/'ledger.csv').read_bytes()).hexdigest()
    submission = put(job,'official_submission.json',{'strategy_id':CID,'strategy_version':'base','ledger_path':'ledger.csv'})
    put(job,'v1_result.json',{'name':CID,'strategy_version':'base','run_role':'OFFICIAL_MAIN','cost_scenario':'NORMAL',
                             'screening_status':'PASS','cagr':.11,'mdd':.19,'sharpe':1.03,
                             'start':'2020-01-02','end':'2026-11-20',
                             'inputs':{'ledger_sha256':ledger,'submission_sha256':hashlib.sha256(submission.read_bytes()).hexdigest()}})
    put(job,'v1_quality.json',{'key_gaps':[],'reported_gaps':['日期区间核对']})
    audit = put(job,'audit_decision.json',{'checks':[{'id':f'QG-{i:02d}','status':'pass','severity':'none',
                                                     'evidence':'synthetic check'} for i in range(1,23)],
                                        'key_evidence_complete':True,'numbers':{key:{'value':None,'basis':'fixture'}
                                            for key in ('trials_per_year','cagr_without_top','break_even_cost_bp')}})
    (job/'audit.md').write_text('# Synthetic audit evidence\n',encoding='utf-8')
    put(job,'audit_dispatch.json',{'returncode':0,'sha256':'3'*64,
                                   'decision_sha256':hashlib.sha256(audit.read_bytes()).hexdigest()})
    put(job,'simulation_decision.json',{'outcome':'approved','v1_ledger_sha256':ledger,
                                      'audit_sha256':hashlib.sha256(audit.read_bytes()).hexdigest()})
    other = s.jobs/RECON_SHA
    other.mkdir()
    (other/'source.pdf').write_bytes(b'synthetic diagnostic')
    put(other,'v1_diagnostic.json',{'run_role':'DIAGNOSTIC_ONLY','cagr':-.03,'mdd':.24})
    return s


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path/'research')
