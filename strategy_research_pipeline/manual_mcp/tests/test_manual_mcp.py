from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time

import pytest

from manual_mcp.catalog import Catalog,read_database
from manual_mcp.evidence import stage_inputs
from manual_mcp.paths import ContractError,read_json
from manual_mcp.tasks import ManualService,file_lease,process_start
from manual_mcp.worker import EXPERIMENT,REVIEW,parse_codex,verified_reports

from conftest import CID,RECON_ID,SHA,put


def mock_launch(settings,identity,work):
    return os.getpid()


@pytest.fixture
def service(settings):
    return ManualService(settings,launcher=mock_launch)


def test_lookup_exact_alias_ambiguity_and_independent_tiers(service,settings):
    raw = service.lookup_candidate(CID)
    assert raw['match_status']=='exact'
    assert raw['result_tier']=='official_v1'
    assert raw['metrics']['net_cagr']==.11
    assert raw['metrics']['date_range']==dict(start='2020-01-02',end='2026-11-20')
    assert raw['audit_summary']['passed_22']
    assert all(Path(p).exists() and Path(p).is_absolute() for p in raw['evidence_paths'].values())
    assert service.lookup_candidate('https://example.test/trend')['candidate_id']==CID
    assert service.lookup_candidate(SHA[:8])['candidate_id']==CID
    for q in ('趋势轮动','东岸券商'):
        result = service.lookup_candidate(q,1)
        assert result['match_status']=='ambiguous' and result['total_matches']==2 and len(result['candidates'])==1
    assert service.lookup_candidate(RECON_ID)['result_tier']=='diagnostic'
    assert service.lookup_candidate('找不到的策略')['match_status']=='not_found'
    assert not list(settings.task_root.iterdir())


def test_sql_and_files_remain_read_only(service,settings):
    protected = (settings.catalog/'strategies.sqlite3',settings.runtime/'queue.sqlite3',
                 settings.catalog/'research_materials'/'inbox'/'untouched.pdf')
    original = [hashlib.sha256(path.read_bytes()).hexdigest() for path in protected]
    for db_path in protected[:2]:
        with read_database(db_path) as db, pytest.raises(sqlite3.OperationalError,match='readonly'):
            db.execute('create table forbidden(id)')
    service.lookup_candidate('趋势轮动')
    task = service.request_review(CID,'核对净值路径',['ledger.csv'])
    service.get_task(task['task_id'])
    assert [hashlib.sha256(path.read_bytes()).hexdigest() for path in protected]==original


@pytest.mark.parametrize('unsafe',('../queue.sqlite3','..\\..\\source.pdf','D:\\x\\ledger.csv','//host/file',
                                    'ledger.csv:alternate','folder/./ledger.csv','AUX.txt','folder/.. /file.csv'))
def test_path_escape_rejected(service,settings,unsafe):
    with pytest.raises(ContractError,match='路径'):
        service.request_review(CID,'核对', [unsafe])
    assert not list(settings.task_root.iterdir())


def test_existing_symlink_is_not_a_valid_input(service,settings):
    link = settings.jobs/SHA/'external.csv'
    try:
        link.symlink_to(settings.catalog/'strategies.sqlite3')
    except OSError:
        pytest.skip('当前 Windows 会话未授予创建软链接的权限')
    with pytest.raises(ContractError,match='重解析|软链接'):
        service.request_review(CID,'核对',['external.csv'])


def test_illegal_or_missing_identity_and_empty_brief(service,settings):
    for operation,args in [
        (service.request_review,('../jobs','问题')),
        (service.request_sandbox_experiment,('D:/jobs','请求','正文')),
        (service.request_review,('s-not-found','问题')),
        (service.request_sandbox_experiment,(CID,'请求','   ')),
        (service.get_task,('../runtime/queue.sqlite3',)),
    ]:
        with pytest.raises(ContractError):
            operation(*args)
    assert not list(settings.task_root.iterdir())


def test_shared_sha_never_borrows_another_versions_score(service,settings):
    with sqlite3.connect(settings.catalog/'strategies.sqlite3') as db:
        db.execute('update entries set record_json=? where id=?',
                   (json.dumps({'pdf_sha256':SHA,'broker':'东岸券商'}),RECON_ID))
    # Keep the fixture's explicit queue binding when the queue still points elsewhere.
    with sqlite3.connect(settings.runtime/'queue.sqlite3') as db:
        db.execute('delete from queue where candidate=?',(RECON_ID,))
    result = service.lookup_candidate(SHA)
    assert result['match_status']=='ambiguous'
    alternate = next(item for item in result['candidates'] if item['candidate_id']==RECON_ID)
    assert alternate['result_tier']=='pending' and alternate['net_cagr'] is None
    with pytest.raises(ContractError,match='多个版本'):
        service.request_review(SHA,'不要擅自猜版本')


def test_score_mismatched_version_is_not_official(service,settings):
    data = read_json(settings.jobs/SHA/'v1_result.json')
    data['strategy_version'] = 'previous-version'
    put(settings.jobs/SHA,'v1_result.json',data)
    result = service.lookup_candidate(CID)
    assert result['result_tier']=='pending' and result['metrics']['net_cagr'] is None
    assert result['audit_summary']['simulation_outcome'] is None


@pytest.mark.parametrize('changed',['ledger.csv','official_submission.json'])
def test_changed_v1_input_cannot_reuse_pass_or_audit(service,settings,changed):
    path = settings.jobs/SHA/changed
    with path.open('ab') as stream:
        stream.write(b'\n')
    result = service.lookup_candidate(CID)
    assert result['stage_status']['status']=='v1_receipt_unverified'
    assert result['stage_status']['recorded_v1']=='PASS' and result['stage_status']['v1'] is None
    assert result['result_tier']=='pending' and result['metrics']['net_cagr'] is None
    assert result['audit_summary']['simulation_outcome'] is None
    assert service.lookup_candidate(status_filter='passed')['match_status']=='not_found'


def test_independent_audit_needs_its_own_matching_cli_receipt(service,settings):
    put(settings.jobs/SHA,'audit_dispatch.json',{'returncode':0,'sha256':'3'*64,'decision_sha256':'4'*64})
    result = service.lookup_candidate(CID)
    assert result['result_tier']=='official_v1' and result['stage_status']['v1']=='PASS'
    assert not result['audit_summary']['independent_22_complete']
    assert result['audit_summary']['simulation_outcome'] is None


def test_sandbox_dispatch_is_nonblocking_and_preserves_spec(settings):
    issued = []
    def launch(config,identity,work):
        issued.append((config,identity,work))
        assert not (work/'input').exists()
        assert service.store.read(identity)['status']=='queued'
        return os.getpid()
    service = ManualService(settings,launcher=launch)
    brief = '# 固定规格\r\n保留基线，只验证延迟一日。  \r\n'
    start = time.monotonic()
    task = service.request_sandbox_experiment(CID,'延迟一个交易日',brief,'../延迟 + Delay 1!!')
    elapsed = time.monotonic()-start
    assert elapsed<2 and len(issued)==1
    assert task['status']=='queued' and task['result_tier']=='sandbox'
    assert Path(task['brief_path']).read_bytes()==brief.encode('utf-8')
    work = Path(task['sandbox_dir'])
    assert work.is_relative_to(settings.task_root)
    assert read_json(work/'request.json')['experiment_name']=='delay-1'


def test_snapshot_only_copies_allowed_files_and_detects_baseline_drift(service,settings):
    job = settings.jobs/SHA
    (job/'secret.env').write_text('DO_NOT_COPY',encoding='utf-8')
    (job/'sample.csv').write_text('date,price\n2026-11-18,10\n',encoding='utf-8')
    put(job,'replay_inputs.json',{'files':['sample.csv','secret.env','../../queue.sqlite3']})
    task = service.request_review(CID,'收盘后核对',['ledger.csv'])
    work = Path(task['workspace_dir'])
    plan = read_json(work/'request.json')
    result = stage_inputs(job,work/'copy',plan)
    assert 'baseline/ledger.csv' in result['files'] and 'baseline/sample.csv' in result['files']
    assert not (work/'copy'/'baseline'/'secret.env').exists() and not (work/'copy'/'queue.sqlite3').exists()
    put(job,'protocol.json',{'version':'new'})
    with pytest.raises(ContractError,match='变化'):
        stage_inputs(job,work/'other_copy',plan)


def test_claim_is_atomic_and_terminal_is_stable(service,settings):
    ticket = service.request_review(CID,'核对这一本账')
    task_id = ticket['task_id']
    with ThreadPoolExecutor(max_workers=4) as pool:
        won = list(pool.map(lambda _:service.store.claim(task_id,os.getpid()),range(4)))
    assert won.count(True)==1
    assert service.get_task(task_id)['status']=='running'
    work = settings.task_dir(task_id)
    put(work,'codex_report.json',{'result':{'summary':'齐全'}})
    service.store.finish(task_id,'succeeded',previous='running',worker_pid=os.getpid(),exit_code=0,
                         summary={'summary':'齐全'},raw_report='codex_report.json',evidence=['codex_report.json'])
    service.store.finish(task_id,'failed',previous='running',worker_pid=os.getpid())
    result = service.get_task(task_id)
    assert result['status']=='succeeded' and result['summary']=={'summary':'齐全'}
    assert Path(result['raw_report_path']).is_file() and result['exit_code']==0
    assert result['started_at'] and result['finished_at'] and result['elapsed_seconds']>=0


def test_dead_worker_is_reconciled_with_stderr_tail(service,settings):
    task = service.request_review(CID,'核对日志')
    identity = task['task_id']
    with subprocess.Popen([sys.executable,'-c','import time; time.sleep(0.1)']) as child:
        assert service.store.claim(identity,child.pid)
        child.wait(timeout=5)
    work = settings.task_dir(identity)
    (work/'stderr.log').write_text('worker died\nTUSHARE_TOKEN=fixture-sensitive\n',encoding='utf-8')
    report = service.get_task(identity)
    assert report['status']=='failed' and report['error']['code']=='worker_lost'
    assert 'worker died' in report['error']['stderr_tail'] and 'fixture-sensitive' not in report['error']['stderr_tail']


def test_reused_pid_and_expired_queue_are_not_left_running(service,settings):
    task = service.request_review(CID,'核对')
    assert service.store.claim(task['task_id'],os.getpid())
    with service.store.write() as db:
        db.execute('update manual_tasks set worker_start=? where task_id=?',
                   ((process_start(os.getpid()) or 10)-2,task['task_id']))
    assert service.get_task(task['task_id'])['status']=='failed'
    ticket = service.request_review(CID,'待启动')
    with service.store.write() as db:
        db.execute('update manual_tasks set launcher_pid=null,created_at=? where task_id=?',
                   (time.time()-5,ticket['task_id']))
    error = service.get_task(ticket['task_id'])
    assert error['status']=='failed' and error['error']['code']=='worker_lost'


def test_running_deadline_preserved_when_lease_is_held(service,settings):
    task = service.request_review(CID,'核对时间')
    assert service.store.claim(task['task_id'],os.getpid())
    with service.store.write() as db:
        db.execute('update manual_tasks set started_at=? where task_id=?',
                   (time.time()-settings.timeout-120,task['task_id']))
    with file_lease(settings.task_dir(task['task_id'])/'task.lock'):
        status = service.get_task(task['task_id'])
    assert status['status']=='timed_out'
    assert status['error']['code']=='deadline_exceeded'
    assert (settings.task_dir(task['task_id'])/'cancel.requested').is_file()


def test_zero_exit_with_no_terminal_or_wrong_tier_is_rejected(tmp_path):
    answer = dict(result_tier='official_v1',summary='test',comparison_metrics=[],key_risks=[],
                  unverified_assumptions=[],produced_files=[],basic_checks_passed=False)
    log = tmp_path/'stdout.log'
    events = [{'type':'thread.started','thread_id':'fixture'},
              {'type':'item.completed','item':{'type':'agent_message','text':json.dumps(answer)}}]
    for tail in ([],[{'type':'turn.completed'}]):
        log.write_text('\n'.join(json.dumps(e) for e in events+tail),encoding='utf-8')
        with pytest.raises(ContractError):
            parse_codex(log,EXPERIMENT)
    review = dict(summary='只读核证',findings=[],key_gaps=[],evidence_paths=[],basic_checks_passed=True)
    events[1]['item']['text'] = json.dumps(review)
    log.write_text('\n'.join(json.dumps(e) for e in events+[{'type':'turn.completed'}]),encoding='utf-8')
    assert parse_codex(log,REVIEW)==('fixture',review)
    log.write_text('\n'.join(json.dumps(e) for e in [events[0],{'type':'turn.completed'},events[1]]),encoding='utf-8')
    with pytest.raises(ContractError,match='完成事件'):
        parse_codex(log,REVIEW)


def test_output_paths_cannot_escape_or_claim_nonexistent_artifacts(tmp_path):
    (tmp_path/'work').mkdir()
    (tmp_path/'work'/'pnl.csv').write_text('series,value\n1,10\n',encoding='utf-8')
    summary = dict(summary='测试',comparison_metrics=[],produced_files=['pnl.csv'])
    report,paths = verified_reports(tmp_path,'sandbox_experiment',summary)
    assert paths==['work/pnl.csv'] and Path(report['produced_files'][0]).exists()
    for invalid in ('../private.json','nonexistent.csv'):
        with pytest.raises(ContractError):
            verified_reports(tmp_path,'sandbox_experiment',{**summary,'produced_files':[invalid]})
