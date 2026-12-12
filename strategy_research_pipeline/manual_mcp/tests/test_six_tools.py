import json
import hashlib
import os
from pathlib import Path
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from manual_mcp import market_probe,wsl_exec
from manual_mcp.evidence import stage_inputs
from manual_mcp.market_probe import classify
from manual_mcp.paths import ContractError,read_json
from manual_mcp.tasks import ManualService,TaskStore,file_lease
from manual_mcp.wsl_exec import allowed_authority

from conftest import CID,RECON_ID,SHA,put


@pytest.fixture
def service(settings):
    return ManualService(settings,launcher=lambda *_:os.getpid())


def test_token_matching_prefers_all_terms_and_browses_status(service,settings):
    full = 's-bbbbbbbbbbbbbbbb'
    with sqlite3.connect(settings.catalog/'strategies.sqlite3') as db:
        db.execute('INSERT INTO entries VALUES (?,?,?,?,?,?)',(full,'东吴行业择时','低波筛选','ETF','https://example.test/low',
                   json.dumps({'recorded_at':'2026-11-29T09:00:00+08:00','institution':'东吴证券'})))
        db.execute('INSERT INTO entries VALUES (?,?,?,?,?,?)',('s-cccccccccccccccc','东吴高频择时','短期','ETF','',
                   json.dumps({'recorded_at':'2026-12-03T09:00:00+08:00'})))
    with sqlite3.connect(settings.runtime/'queue.sqlite3') as db:
        db.execute('INSERT INTO queue (sha,title,status,updated) VALUES (?,?,?,?)',
                   ('8'*64,'只入队未分配候选','queued','2026-12-04'))
    assert service.lookup_candidate('东吴，低波')['candidate_id']==full
    fallback = service.lookup_candidate('低波 东吴 公告中没有这个词')
    assert fallback['match_status']=='ambiguous' and fallback['candidates'][0]['candidate_id']==full
    assert service.lookup_candidate(status_filter='passed')['candidate_id']==CID
    assert service.lookup_candidate(status_filter='diagnostic')['candidate_id']==RECON_ID
    assert service.lookup_candidate(status_filter='pending')['match_status']=='ambiguous'


def test_pending_filter_excludes_closed_and_out_of_scope_candidates(service,settings):
    with sqlite3.connect(settings.catalog/'strategies.sqlite3') as db:
        db.execute('INSERT INTO entries VALUES (?,?,?,?,?,?)',('s-closed','已结束研报','旧版','ETF','',
                   json.dumps({'research_status':'stopped'})))
    with sqlite3.connect(settings.runtime/'queue.sqlite3') as db:
        db.execute('INSERT INTO queue (sha,title,status,updated) VALUES (?,?,?,?)',
                   ('8'*64,'已结束研报，无归属候选','scope_excluded','2026-12-04'))
    assert service.lookup_candidate('已结束研报',status_filter='pending')['match_status']=='not_found'


def test_free_review_projects_only_allowlisted_research_files(service,settings):
    target = settings.project/'old-strategy'
    target.mkdir()
    (target/'signals.py').write_text('PERIOD = 20',encoding='utf-8')
    (target/'research.env').write_text('SECRET=never include',encoding='utf-8')
    (target/'old-mail.json').write_text('{}',encoding='utf-8')
    denied = target/'qmt_real_policy'
    denied.mkdir()
    (denied/'signals.py').write_text('forbidden',encoding='utf-8')
    ticket = service.request_review(question='核对均线代码',target_paths=[str(target)])
    assert ticket['candidate_id'] is None and ticket['sha'] is None
    root = Path(ticket['workspace_dir'])
    request = read_json(root/'request.json')
    staged = stage_inputs(None,root/'projection',request,settings=settings)
    assert set(staged['files'])=={'targets/01-old-strategy/signals.py'}
    assert service.get_task(ticket['task_id'])['target_paths']==[str(target)]


def test_explicit_reference_denylist_and_traversal(service,settings,tmp_path):
    folder = settings.project/'allowed'
    folder.mkdir()
    allowed = folder/'valid.py'
    allowed.write_text('x=1',encoding='utf-8')
    for name in (str(settings.project/'..'/'outside.py'),str(tmp_path/'outside.py'),
                 str(folder/'.env'),str(folder/'secret.txt'),str(folder/'mail.json'),
                 str(settings.project/'qmt_real_policy'/'code.py'),
                 str(settings.project/'strategy_research_pipeline'/'runtime'/'queue.sqlite3'),
                 r'C:\Users\me\AppData\Local\QuantResearchPipeline\mail.json'):
        with pytest.raises(ContractError):
            service.request_review(question='核查',target_paths=[name])
        with pytest.raises(ContractError):
            service.request_sandbox_experiment(user_intent='试验',study_brief='验证信号',reference_paths=[name])
    assert not list(settings.task_root.iterdir())
    assert service.request_review(question='核查',target_paths=[str(allowed)])['status']=='queued'


def test_candidate_focus_cannot_project_email_or_terminal_files(service,settings):
    job = settings.jobs/SHA
    put(job,'sample-mail.json',{'recipient':'classified-fixture@example.test'})
    put(job,'userdata_mini/sample.json',{'value':'synthetic only'})
    for name in ('sample-mail.json','userdata_mini/sample.json'):
        with pytest.raises(ContractError,match='重点工件'):
            service.request_review(CID,'检查取样文件',focus_paths=[name])
    put(job,'replay_inputs.json',{'files':['sample-mail.json','userdata_mini/sample.json']})
    ticket = service.request_review(CID,'检查允许的研究输入')
    work = settings.task_dir(ticket['task_id'])
    manifest = stage_inputs(job,work/'input',read_json(work/'request.json'),settings=settings)
    assert 'baseline/sample-mail.json' not in manifest['files']
    assert 'baseline/userdata_mini/sample.json' not in manifest['files']


def test_unbound_market_probe_has_explicit_read_scope(service,settings):
    with pytest.raises(ContractError,match='明确的行情'):
        service.request_review(question='请随便研究')
    with pytest.raises(ContractError,match='不读取交易口'):
        service.request_review(question='请看 QMT 8001 账户行情数据')
    question = '核对 QMT 8002、Tushare、FtShare 的 ETF 510300.SH 日线 2026-11-23 至 2026-11-27 数据覆盖'
    ticket = service.request_review(question=question)
    request = read_json(Path(ticket['workspace_dir'])/'request.json')
    assert request['market_probe']==dict(providers=['QMT 8002','Tushare','FtShare'],operation='daily_coverage',
                                        symbol='510300.SH',first='2026-11-23',last='2026-11-27',kind='etf')
    assert classify('查询 FtShare 接口可用性')['operation']=='capabilities'
    one_day = classify('核对 FtShare ETF 510300.SH 在 2026-11-23 当日的行情')
    assert one_day['operation']=='daily_coverage' and one_day['first']==one_day['last']=='2026-11-23'


def test_tushare_stdout_does_not_substitute_for_a_request_bound_receipt(tmp_path,monkeypatch):
    plan = classify('核对 Tushare ETF 510300.SH 在 2026-11-23 当日的行情')
    data = tmp_path/'tushare.parquet'
    data.write_bytes(b'fixture data')
    digest = hashlib.sha256(data.read_bytes()).hexdigest()
    monkeypatch.setattr(market_probe,'discrete_command',lambda *_:{'status':'ok','sha256':digest,'rows':1})
    with pytest.raises(ValueError,match='回执'):
        market_probe.probe_tushare(plan,tmp_path,str)
    put(tmp_path,'tushare.json',dict(provider='Tushare',receipt='tushare.json',data='tushare.parquet',
        request=dict(api='fund_daily',params=dict(ts_code='510300.SH',start_date='20261123',end_date='20261123'),
                     fields='ts_code,trade_date,open,high,low,close,vol,amount'),
        status='ok',rows=1,columns=['ts_code','trade_date'],sha256=digest))
    assert market_probe.probe_tushare(plan,tmp_path,str)['rows']==1
    data.write_bytes(b'changed fixture data')
    with pytest.raises(ValueError,match='指纹'):
        market_probe.probe_tushare(plan,tmp_path,str)


def finish_experiment(service,settings,name='zero trend'):
    ticket = service.request_sandbox_experiment(user_intent='验证新策略',study_brief='20 日均线，固定成本',
                                                 experiment_name=name)
    assert ticket['candidate_id'] is None and ticket['result_tier']=='sandbox'
    parent = Path(ticket['sandbox_dir'])
    assert service.store.claim(ticket['task_id'],os.getpid())
    (parent/'work').mkdir()
    (parent/'work'/'signal.py').write_text('PERIOD = 20',encoding='utf-8')
    put(parent,'codex_report.json',{'result':{'summary':'趋势通过'}})
    service.store.finish(ticket['task_id'],'succeeded',previous='running',worker_pid=os.getpid(),
                         summary={'summary':'趋势通过'},raw_report='codex_report.json')
    return ticket,parent


def test_zero_experiment_and_parent_iteration_never_touch_parent(service,settings):
    prior,parent = finish_experiment(service,settings)
    before = {file.relative_to(parent):file.read_bytes() for file in parent.rglob('*') if file.is_file()}
    child = service.request_sandbox_experiment(user_intent='将均线改作 60 日',study_brief='只变更周期为 60',
                                                parent_task_id=prior['task_id'])
    again = service.request_review(question='核查实验信号',parent_task_id=prior['task_id'])
    for ticket in (child,again):
        assert ticket['parent_task_id']==prior['task_id'] and ticket['task_id']!=prior['task_id']
        work = settings.task_dir(ticket['task_id'])
        request = read_json(work/'request.json')
        manifest = stage_inputs(None,work/'input',request,settings=settings,parent=parent)
        key = 'parent/work/signal.py'
        assert key in manifest['files']
        (work/'input'/key).write_text('PERIOD = 60',encoding='utf-8')
    assert {file.relative_to(parent):file.read_bytes() for file in parent.rglob('*') if file.is_file()}==before


def test_running_parent_and_reference_path_are_not_rewritten(service,settings):
    item = service.request_sandbox_experiment(user_intent='验证',study_brief='规则')
    with pytest.raises(ContractError,match='父任务仍在运行'):
        service.request_sandbox_experiment(user_intent='新任务',study_brief='规则',parent_task_id=item['task_id'])
    reference = settings.project/'old-code.py'
    reference.write_text('period=20',encoding='utf-8')
    created = service.request_sandbox_experiment(user_intent='验证',study_brief='规则',reference_paths=[str(reference)])
    assert service.get_task(created['task_id'])['reference_paths']==[str(reference)]
    work = settings.task_dir(created['task_id'])
    stage_inputs(None,work/'input',read_json(work/'request.json'),settings=settings)
    (work/'input'/'references'/'01-old-code.py').write_text('period=60',encoding='utf-8')
    assert reference.read_text(encoding='utf-8')=='period=20'


def test_task_list_uses_title_words_filters_and_repairs_dead_pid(service,settings):
    fixture,_ = finish_experiment(service,settings,name='mean reversal')
    active = service.request_review(CID,'验证持仓风险')
    assert service.store.claim(active['task_id'],2147483619)
    hits = service.list_tasks(query='mean reversal',task_type='sandbox_experiment',status='succeeded')['tasks']
    assert [entry['task_id'] for entry in hits]==[fixture['task_id']]
    assert hits[0]['summary_preview']=='趋势通过'
    failures = service.list_tasks(status='failed',query='趋势轮动 持仓')['tasks']
    assert [entry['task_id'] for entry in failures]==[active['task_id']]
    assert service.list_tasks(status='active')['tasks']==[]
    review = service.list_tasks(query='趋势轮动 持仓')['tasks'][0]
    assert review['status']=='failed' and review['task_id']==active['task_id']


def test_task_list_can_find_chinese_experiment_name_after_reopen(service,settings):
    ticket,_ = finish_experiment(service,settings,name='红利低波 第二轮')
    reopened = ManualService(settings)
    hits = reopened.list_tasks(query='红利低波，第二轮',task_type='sandbox_experiment',status='succeeded')['tasks']
    assert [(row['task_id'],row['title_or_name']) for row in hits]==[(ticket['task_id'],'红利低波 第二轮')]


def test_cancel_only_owned_tasks_and_retains_logs(service,settings,monkeypatch):
    running = service.request_review(CID,'验证账本')
    queued = service.request_review(CID,'验证日期')
    finished,_ = finish_experiment(service,settings)
    identity = running['task_id']
    assert service.store.claim(identity,os.getpid())
    location = settings.task_dir(identity)
    marker = location/'stdout.log'
    marker.write_text('kept',encoding='utf-8')
    monkeypatch.setattr(os,'kill',lambda *args: pytest.fail('unexpected host PID termination'))
    with pytest.raises(ContractError):
        service.cancel_task('runner-123')
    with pytest.raises(ContractError,match='未找到'):
        service.cancel_task('rev_20261203_'+'a'*24)
    assert service.cancel_task(finished['task_id'])['status']=='succeeded'
    gone = service.cancel_task(queued['task_id'],'暂不需要')
    assert gone['status']=='cancelled' and gone['cancel_cleanup']=='not_started'
    assert not service.store.claim(queued['task_id'],os.getpid())
    with file_lease(location/'task.lock'):
        stop = service.cancel_task(identity,'保留日志')
    assert stop['status']=='cancelled' and stop['cancel_cleanup']=='pending'
    assert stop['cancel_reason']=='保留日志' and marker.read_text(encoding='utf-8')=='kept'
    assert (location/'cancel.requested').is_file()
    put(location,'wsl-exited.json',{'task_id':identity,'exit_code':130})
    again = service.cancel_task(identity,'不应覆盖原因')
    assert again['cancel_cleanup']=='confirmed' and again['cancel_reason']=='保留日志'
    with sqlite3.connect(settings.runtime/'queue.sqlite3') as db:
        assert db.execute('select status from queue where sha=?',(SHA,)).fetchone()[0]=='passed'


def test_failed_parent_requires_its_own_wsl_exit_receipt(service,settings):
    ticket = service.request_sandbox_experiment(user_intent='验证基线',study_brief='小样本',experiment_name='parent')
    identity = ticket['task_id']
    work = settings.task_dir(identity)
    assert service.store.claim(identity,2147483601)
    put(work,'wsl-starting.json',{'task_id':identity})
    found = service.get_task(identity)
    assert found['status']=='failed' and found['execution_cleanup']=='pending'
    assert (work/'cancel.requested').is_file()
    put(work,'wsl-exited.json',{'task_id':'exp_20261203_'+'a'*24,'exit_code':130})
    with pytest.raises(ContractError,match='清理'):
        service.request_sandbox_experiment(user_intent='复核父任务',study_brief='小样本',parent_task_id=identity)
    put(work,'wsl-exited.json',{'task_id':identity,'exit_code':130})
    assert service.get_task(identity)['execution_cleanup']=='confirmed'
    assert service.request_sandbox_experiment(user_intent='复核父任务',study_brief='小样本',
                                              parent_task_id=identity)['parent_task_id']==identity


def test_manual_capacity_is_atomic_and_cancellation_frees_a_slot(settings):
    config = replace(settings,startup_timeout=30,max_active_tasks=2)

    def submit(number):
        client = ManualService(config,launcher=lambda *_:os.getpid())
        try:
            return client.request_sandbox_experiment(user_intent=f'合成测试 {number}',study_brief='独立实验')['task_id']
        except ContractError as exc:
            assert exc.code=='manual_capacity_reached'
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        identities = [identity for identity in pool.map(submit,range(8)) if identity]
    assert len(identities)==len(list(config.task_root.iterdir()))==2
    client = ManualService(config,launcher=lambda *_:os.getpid())
    assert client.cancel_task(identities[0])['status']=='cancelled'
    assert submit(8) is not None


def test_missing_launcher_hint_never_discards_the_durable_task_id(service,monkeypatch):
    def unavailable(*_):
        raise sqlite3.OperationalError('fixture temporary write contention')

    monkeypatch.setattr(service.store,'launcher',unavailable)
    ticket = service.request_sandbox_experiment(user_intent='验证任务号',study_brief='独立实验')
    assert service.get_task(ticket['task_id'])['status']=='queued'
    assert service.store.claim(ticket['task_id'],os.getpid())


def test_wsl_outer_rejects_a_late_start_before_starting_a_namespace(tmp_path,monkeypatch):
    work = (tmp_path/'pilot_manual_runs'/'exp_20261203_0123456789abcdef01234567').resolve()
    work.mkdir(parents=True)
    monkeypatch.setattr(wsl_exec.subprocess,'Popen',lambda *args,**kwargs:pytest.fail('WSL deadline was ignored'))
    assert wsl_exec.outer(work,'sandbox_experiment',time.time()-1)==124
    assert read_json(work/'wsl-exited.json')=={'task_id':work.name,'exit_code':124}


def test_previous_task_db_is_upgraded_in_place(settings):
    with sqlite3.connect(settings.task_db) as db:
        db.execute("""CREATE TABLE manual_tasks(
            task_id TEXT PRIMARY KEY,task_type TEXT NOT NULL,candidate_id TEXT,sha TEXT NOT NULL,
            result_tier TEXT NOT NULL,status TEXT NOT NULL CHECK(status IN ('queued','succeeded')),
            progress_note TEXT NOT NULL,created_at REAL NOT NULL)""")
        old = 'rev_20261202_'+'1'*24
        db.execute('INSERT INTO manual_tasks VALUES (?,?,?,?,?,?,?,?)',
                   (old,'review',CID,SHA,'review','succeeded','已完成',100))
    store = TaskStore(settings,init=True)
    assert store.read(old)['status']=='succeeded' and store.read(old)['parent_task_id'] is None


@pytest.mark.parametrize('wire',[
    b'CONNECT 127.0.0.1:8001 HTTP/1.1',b'CONNECT localhost:8003 HTTP/1.1',
    b'CONNECT chatgpt.com:8003 HTTP/1.1',b'CONNECT chatgpt.com.untrusted.test:443 HTTP/1.1',
    b'GET http://127.0.0.1:8002/health HTTP/1.1',
])
def test_outer_egress_rejects_local_and_unapproved_destinations(wire):
    assert allowed_authority(wire) is None
    assert allowed_authority(b'CONNECT chatgpt.com:443 HTTP/1.1')=='chatgpt.com'
