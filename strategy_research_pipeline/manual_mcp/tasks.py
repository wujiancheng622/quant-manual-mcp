"""Durable queue and process liveness for the manual MCP service."""
from base64 import b64encode
from functools import cached_property
from contextlib import closing,contextmanager
from datetime import datetime,timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

import psutil

from .catalog import Catalog,fold,search_terms
from .evidence import fingerprint,redact,validate_focus,validate_references
from .market_probe import classify
from .paths import ContractError,cannot_write_formal,checked,optional_file,read_json
from .wsl_exec import EFFORTS,EXECUTION_PROFILES,resolve_profile


def validate_codex_execution(model=None,reasoning_effort=None):
    if model is not None and not isinstance(model,str):
        raise ContractError('invalid_codex_model','model 须为字符串')
    if reasoning_effort is not None and not isinstance(reasoning_effort,str):
        raise ContractError('invalid_codex_model','reasoning_effort 须为字符串')
    raw_model = (model or '').strip()
    raw_effort = (reasoning_effort or '').strip().lower()
    if raw_model in EXECUTION_PROFILES and not raw_effort:
        resolved_model, resolved_effort = EXECUTION_PROFILES[raw_model]
    elif ':' in raw_model and not raw_effort:
        try:
            resolved_model, resolved_effort = resolve_profile(raw_model)
        except ValueError as exc:
            raise ContractError('invalid_codex_model',f'无效的 Codex 模型或推理强度，推理强度支持：{"/".join(EFFORTS)}') from exc
    else:
        chosen_model = raw_model or os.environ.get('MANUAL_MCP_DEFAULT_MODEL','gpt-6.2-sol')
        chosen_effort = raw_effort or os.environ.get('MANUAL_MCP_DEFAULT_EFFORT','high')
        try:
            resolved_model, resolved_effort = resolve_profile(f'{chosen_model}:{chosen_effort}')
        except ValueError as exc:
            raise ContractError('invalid_codex_model',f'无效的 Codex 模型或推理强度，推理强度支持：{"/".join(EFFORTS)}') from exc
    return resolved_model, resolved_effort, f'{resolved_model}:{resolved_effort}'


ACTIVE = ('queued','running')
TERMINAL = {'succeeded','failed','timed_out','cancelled'}
CANCEL_MARKER = 'cancel.requested'
WSL_START_MARKER = 'wsl-starting.json'
TABLE = """
CREATE TABLE {name} (
    task_id TEXT PRIMARY KEY,
    task_type TEXT NOT NULL,
    candidate_id TEXT,
    sha TEXT,
    parent_task_id TEXT,
    title_or_name TEXT,
    search_text TEXT,
    target_paths TEXT,
    reference_paths TEXT,
    result_tier TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','timed_out','cancelled')),
    progress_note TEXT NOT NULL,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    launcher_pid INTEGER,
    launcher_start REAL,
    worker_pid INTEGER,
    worker_start REAL,
    child_pid INTEGER,
    child_started_at REAL,
    exit_code INTEGER,
    summary TEXT,
    raw_report TEXT,
    evidence TEXT,
    error TEXT,
    cancel_reason TEXT
)
"""


def timestamp(value):
    return datetime.fromtimestamp(value,timezone.utc).isoformat(timespec='seconds') if value is not None else None


def process_start(pid):
    try:
        process = psutil.Process(pid)
        if process.status() not in (psutil.STATUS_ZOMBIE,psutil.STATUS_DEAD):
            return process.create_time()
    except (psutil.NoSuchProcess,psutil.AccessDenied):
        return None
    return None


def process_alive(pid,started):
    if not pid or started is None:
        return False
    try:
        process = psutil.Process(pid)
        return process.status() not in (psutil.STATUS_ZOMBIE,psutil.STATUS_DEAD) and (
            abs(started-process.create_time())<0.001)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


@contextmanager
def file_lease(path,*,create=True):
    checked(path,exists=False,writable_file=True)
    try:
        handle = path.open('a+b' if create else 'r+b')
    except FileNotFoundError:
        if create:
            raise
        yield True
        return
    with handle as file:
        if os.name=='nt':
            import msvcrt
            file.seek(0)
            try:
                msvcrt.locking(file.fileno(),msvcrt.LK_NBLCK,1)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                file.seek(0)
                msvcrt.locking(file.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            try:
                fcntl.flock(file.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(file.fileno(),fcntl.LOCK_UN)


class TaskStore:
    def __init__(self,settings,*,init=False):
        self.settings = settings
        if init:
            for path in (settings.task_db.parent, settings.task_root):
                checked(path,exists=False,directory=True)
                cannot_write_formal(path,settings)
                path.mkdir(parents=True,exist_ok=True)
            with self.write() as db:
                self.initialize_schema(db)

    @staticmethod
    def initialize_schema(db):
        old = {row[1] for row in db.execute('PRAGMA table_info(manual_tasks)')}
        if not old:
            db.execute(TABLE.format(name='manual_tasks'))
        elif not {'parent_task_id','cancel_reason','search_text','target_paths','reference_paths'} <= old:
            db.execute(TABLE.format(name='manual_tasks_upgrade'))
            columns = ','.join(row[1] for row in db.execute('PRAGMA table_info(manual_tasks_upgrade)') if row[1] in old)
            db.execute(f'INSERT INTO manual_tasks_upgrade ({columns}) SELECT {columns} FROM manual_tasks')
            db.execute('DROP TABLE manual_tasks')
            db.execute('ALTER TABLE manual_tasks_upgrade RENAME TO manual_tasks')
        db.execute('CREATE INDEX IF NOT EXISTS manual_tasks_created ON manual_tasks(created_at DESC)')
        db.execute('CREATE INDEX IF NOT EXISTS manual_tasks_status_created ON manual_tasks(status,created_at DESC,task_id DESC)')

    @contextmanager
    def write(self):
        path = self.settings.task_db
        cannot_write_formal(path,self.settings)
        checked(path,exists=False,writable_file=True)
        for suffix in ('-journal','-wal','-shm'):
            checked(Path(str(path)+suffix),exists=False,writable_file=True)
        with closing(sqlite3.connect(path,timeout=3)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    @contextmanager
    def reading(self):
        path = checked(self.settings.task_db)
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            yield db

    def read(self,task_id):
        with self.reading() as db:
            row = db.execute('SELECT * FROM manual_tasks WHERE task_id=?',(task_id,)).fetchone()
        if row is None:
            raise ContractError('task_not_found','未找到此任务')
        return dict(row)

    def listing(self,kind,status,terms=()):
        where,args = [],[]
        if kind!='all':
            where.append('task_type=?')
            args.append(kind)
        if status=='active':
            where.append('status IN (?,?)')
            args.extend(ACTIVE)
        elif status!='all':
            where.append('status=?')
            args.append(status)
        if terms:
            contains_terms = ' AND '.join('instr(search_text,?)>0' for _ in terms)
            where.append(f'(search_text IS NULL OR search_text=\'\' OR ({contains_terms}))')
            args.extend(terms)
        cursor = None
        while True:
            filters,params = where.copy(),args.copy()
            if cursor:
                filters.append('(created_at,task_id)<(?,?)')
                params.extend(cursor)
            condition = ' WHERE '+' AND '.join(filters) if filters else ''
            with self.reading() as db:
                rows = db.execute('SELECT * FROM manual_tasks'+condition+
                                  ' ORDER BY created_at DESC,task_id DESC LIMIT 64',params).fetchall()
            if not rows:
                break
            cursor = (rows[-1]['created_at'],rows[-1]['task_id'])
            yield from map(dict,rows)

    def insert(self,request,work,brief):
        fields = ('task_id','task_type','candidate_id','sha','result_tier','created_at',
                  'parent_task_id','title_or_name','search_text')
        with self.write() as db:
            active = db.execute('SELECT COUNT(*) FROM manual_tasks WHERE status IN (?,?)',ACTIVE).fetchone()[0]
            if active>=self.settings.max_active_tasks:
                raise ContractError('manual_capacity_reached','人工任务工位已满，请等待已有任务结案后再发单')
            work.mkdir(exist_ok=False)
            if brief is not None:
                (work/'study_brief.md').write_bytes(brief.encode('utf-8'))
            (work/'request.json').write_text(json.dumps(request,ensure_ascii=False),encoding='utf-8')
            db.execute('INSERT INTO manual_tasks (task_id,task_type,candidate_id,sha,result_tier,created_at,'
                       'parent_task_id,title_or_name,search_text,target_paths,reference_paths,status,progress_note)'
                       ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (*(request[k] for k in fields),json.dumps(request['target_paths'],ensure_ascii=False),
                        json.dumps(request['reference_paths'],ensure_ascii=False),'queued','任务已落盘，等待 Windows 进程启动'))

    def launcher(self,task_id,pid):
        with self.write() as db:
            db.execute('UPDATE manual_tasks SET launcher_pid=?,launcher_start=? WHERE task_id=? AND status=?',
                       (pid,process_start(pid),task_id,'queued'))

    def claim(self,task_id,pid):
        with self.write() as db:
            row = db.execute("""
                UPDATE manual_tasks SET status='running',started_at=?,worker_pid=?,worker_start=?,progress_note=?
                WHERE task_id=? AND status='queued'
            """,(time.time(),pid,process_start(pid),'准备只读输入快照',task_id))
            return row.rowcount==1

    def child(self,task_id,pid):
        with self.write() as db:
            db.execute('UPDATE manual_tasks SET child_pid=?,child_started_at=?,'
                       "progress_note=CASE WHEN status='running' THEN ? ELSE progress_note END"
                       " WHERE task_id=? AND status IN ('running','cancelled')",
                       (pid,time.time(),'WSL Codex 正在处理隔离任务',task_id))

    def cancel(self,task_id,work,reason):
        with self.write() as db:
            row = db.execute('SELECT status FROM manual_tasks WHERE task_id=?',(task_id,)).fetchone()
            if row is None:
                raise ContractError('task_not_found','未找到此人工任务')
            if row[0] in TERMINAL:
                return False
            # Only the Windows supervisor and WSL parent can access the marker.
            request_stop(work)
            db.execute("UPDATE manual_tasks SET status='cancelled',finished_at=?,cancel_reason=?,progress_note=?"
                       " WHERE task_id=? AND status IN ('queued','running')",
                       (time.time(),reason,'取消已登记，保留工作目录与日志',task_id))
            return True

    def finish(self,task_id,status,*,previous,worker_pid=None,exit_code=None,summary=None,raw_report=None,
               evidence=None,error=None,stop_work=None):
        with self.write() as db:
            updated = db.execute("""
                UPDATE manual_tasks
                SET status=?,finished_at=?,exit_code=?,progress_note=?,summary=?,raw_report=?,evidence=?,error=?
                WHERE task_id=? AND status=? AND worker_pid IS ?
            """,(status,time.time(),exit_code,
                 {'succeeded':'已完成并通过报告校验','failed':'任务失败','timed_out':'任务超时'}[status],
                 json.dumps(summary,ensure_ascii=False) if summary is not None else None,
                 raw_report,json.dumps(evidence or []),json.dumps(error,ensure_ascii=False) if error else None,
                 task_id,previous,worker_pid))
            if updated.rowcount and stop_work is not None:
                request_stop(stop_work)

    def reconcile(self,row,work):
        now = time.time()
        status = row['status']
        failure = None
        terminal = 'failed'
        if status=='running':
            if now-row['started_at'] > self.settings.timeout+60:
                failure = '从领取任务起超过执行时限'
                terminal = 'timed_out'
            elif not process_alive(row['worker_pid'],row['worker_start']):
                failure = 'Windows 后台进程退出，未写入终态'
        elif status=='queued' and (
                now-row['created_at'] > self.settings.startup_timeout or
                now-row['created_at'] > 2 and row['launcher_pid']
                and not process_alive(row['launcher_pid'],row['launcher_start'])):
            failure = '后台进程未在启动时限内领取任务'
            if process_alive(row['launcher_pid'],row['launcher_start']):
                terminal = 'timed_out'
        if not failure:
            return row
        # Re-read under the per-task lease so this cannot overwrite a worker's completed receipt.
        with file_lease(work/'task.lock',create=False) as acquired:
            if not acquired and terminal!='timed_out':
                return self.read(row['task_id'])
            current = self.read(row['task_id'])
            if current['status']!=status or current['worker_pid']!=row['worker_pid']:
                return current
            self.finish(row['task_id'],terminal,previous=status,worker_pid=row['worker_pid'],
                         error=error_info(work,'worker_lost' if terminal=='failed' else 'deadline_exceeded',failure),
                         stop_work=work)
            return self.read(row['task_id'])


def request_stop(work):
    if work.is_dir():
        checked(work/CANCEL_MARKER,exists=False,writable_file=True).touch(exist_ok=True)


def error_info(work,code,message):
    tail = ''
    try:
        path = optional_file(work,'stderr.log') or optional_file(work,'worker.log')
        if path:
            with path.open('rb') as stream:
                end = stream.seek(0,os.SEEK_END)
                stream.seek(max(0,end-4096))
                tail = redact(stream.read(4096).decode('utf-8',errors='replace')).strip()[-2000:]
    except OSError:
        pass
    return dict(code=code,message=redact(message)[:500],stderr_tail=tail)


def json_value(value,default=None):
    return json.loads(value) if value else default


def cleanup_state(row,work):
    if row['status'] not in TERMINAL:
        return None
    if row['worker_pid'] is None:
        return 'not_started'
    wsl_started = row['child_pid'] is not None or (work/WSL_START_MARKER).is_file()
    for name in ('wsl-exited.json','worker-exited.json'):
        if output := optional_file(work,name):
            try:
                receipt = read_json(output)
                if receipt.get('task_id')!=row['task_id']:
                    continue
                if (name=='wsl-exited.json' and type(receipt.get('exit_code')) is int or
                        name=='worker-exited.json' and receipt.get('child_started') is False):
                    return 'confirmed'
            except (OSError,ValueError,AttributeError):
                continue
    if not wsl_started and (row['status']=='succeeded' or not process_alive(row['worker_pid'],row['worker_start'])):
        return 'confirmed'
    return 'pending'


def text_arg(value,name,limit):
    if not isinstance(value,str) or not value.strip() or '\x00' in value or len(value.encode('utf-8'))>limit:
        raise ContractError('invalid_argument',f'{name} 需要非空文本，且不可超过 {limit} 字节')
    return value


def launch_worker(settings,task_id,work):
    command = [sys.executable,'-E','-s','-B','-X','utf8','-m','manual_mcp.worker',task_id,
               '--project-root',str(settings.project),'--timeout',str(settings.timeout)]
    cwd = Path(__file__).resolve().parent.parent
    if os.name=='nt':
        return start_windows_worker(command,cwd)
    with checked(work/'worker.log',exists=False,writable_file=True).open('ab') as log:
        proc = subprocess.Popen(command,cwd=cwd,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                                start_new_session=True)
    return proc.pid


def start_windows_worker(command,cwd):
    """Use local WMI as the parent, outside the stdio client's process tree."""
    script = '''
$ErrorActionPreference = 'Stop'
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow=[UInt16]0}
$result = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $request.command_line
    CurrentDirectory = $request.working_directory
    ProcessStartupInformation = $startup
}
if ($result.ReturnValue -ne 0) { exit 1 }
[Console]::Out.WriteLine($result.ProcessId)
'''
    powershell = Path(os.environ.get('SystemRoot','C:/Windows'))/'System32/WindowsPowerShell/v1.0/powershell.exe'
    request = json.dumps(dict(command_line=subprocess.list2cmdline(command),working_directory=str(cwd))).encode('ascii')
    encoded = b64encode(script.encode('utf-16-le')).decode('ascii')
    result = subprocess.run([str(powershell),'-NoLogo','-NoProfile','-NonInteractive','-EncodedCommand',encoded],
                            input=request,capture_output=True,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
    pid = result.stdout.strip()
    if result.returncode or not pid.isdigit() or int(pid)<=0:
        raise OSError('本机 WMI 无法在桌面客户端进程树之外启动任务')
    return int(pid)


class ManualService:
    def __init__(self,settings,*,launcher=launch_worker):
        self.settings = settings
        self.catalog = Catalog(settings)
        self.launcher = launcher
        if not settings.archive_enabled:
            self.store = TaskStore(settings, init=True)

    @cached_property
    def store(self):
        return TaskStore(self.settings, init=True)

    def lookup_candidate(self,query='',limit=10,status_filter='all'):
        if self.settings.archive_enabled:
            if isinstance(query,str) and query.startswith('catalog:'):
                return self.catalog.lookup(query[8:].strip(),limit,status_filter)
            from .archive_lookup import lookup
            return lookup(self.settings,query,limit,status_filter)
        return self.catalog.lookup(query,limit,status_filter)

    def request_review(self,candidate_id=None,question=None,focus_paths=None,*,parent_task_id=None,target_paths=None,
                       model=None,reasoning_effort=None):
        question = text_arg(question,'question',16_000)
        codex_model, codex_effort, codex_profile = validate_codex_execution(model,reasoning_effort)
        item,job = self.catalog.for_task(candidate_id) if candidate_id is not None else (None,None)
        if focus_paths and not job:
            raise ContractError('invalid_focus_path','无候选时请改用 target_paths 或 parent_task_id')
        paths = validate_focus(job,focus_paths) if job else []
        targets = validate_references(self.settings,target_paths)
        parent = self.parent(parent_task_id)
        probe = classify(question) if not (item or parent or targets) else None
        if not (item or parent or targets or probe):
            raise ContractError('review_scope_required','请提供候选、父任务、白名单路径或明确的行情覆盖问题')
        return self.submit(item,job,'review',dict(question=question,focus_paths=paths,
                           target_paths=targets,reference_paths=[],market_probe=probe,
                           codex_model=codex_model,codex_effort=codex_effort,codex_profile=codex_profile),parent=parent)

    def request_sandbox_experiment(self,candidate_id=None,user_intent=None,study_brief=None,experiment_name=None,
                                   *,parent_task_id=None,reference_paths=None,model=None,reasoning_effort=None):
        intent = text_arg(user_intent,'user_intent',12_000)
        brief = text_arg(study_brief,'study_brief',48_000)
        codex_model, codex_effort, codex_profile = validate_codex_execution(model,reasoning_effort)
        if experiment_name is not None and not isinstance(experiment_name,str):
            raise ContractError('invalid_argument','experiment_name 须为字符串')
        name = ' '.join((experiment_name or '').split())
        name = text_arg(name,'experiment_name',400) if name else 'experiment'
        slug = re.sub(r'[^a-z0-9]+','-',name.lower()).strip('-')[:48] or 'experiment'
        item,job = self.catalog.for_task(candidate_id) if candidate_id is not None else (None,None)
        parent = self.parent(parent_task_id,for_experiment=True)
        references = validate_references(self.settings,reference_paths)
        return self.submit(item,job,'sandbox_experiment',dict(user_intent=intent,focus_paths=[],experiment_name=slug,
                           experiment_title=name,reference_paths=references,target_paths=[],
                           codex_model=codex_model,codex_effort=codex_effort,codex_profile=codex_profile),
                           brief=brief,parent=parent)

    def parent(self,task_id,*,for_experiment=False):
        if task_id is None:
            return None
        work = self.settings.task_dir(task_id,exists=False)
        row = self.store.reconcile(self.store.read(task_id),work)
        if for_experiment and row['task_type']!='sandbox_experiment':
            raise ContractError('invalid_parent_task','实验迭代的父任务须为沙盒实验')
        if row['status'] not in TERMINAL or cleanup_state(row,work)=='pending':
            raise ContractError('parent_task_not_ready','父任务仍在运行或清理，暂不能制作稳定快照')
        work = self.settings.task_dir(task_id)
        with file_lease(work/'task.lock',create=False) as acquired:
            if not acquired:
                raise ContractError('parent_task_not_ready','父任务仍在写入最终回执，稍后再试')
        return {'task_id':task_id,'task_type':row['task_type'],'status':row['status'],
                'candidate_id':row['candidate_id'],'summary':json_value(row['summary']),
                'error':json_value(row['error']),'workspace':str(work)}

    def submit(self,item,job,kind,details,*,brief=None,parent=None):
        identifier = f"{'rev' if kind=='review' else 'exp'}_{time.strftime('%Y%m%d')}_{uuid4().hex[:24]}"
        work = self.settings.task_dir(identifier,exists=False)
        cannot_write_formal(work,self.settings)
        candidate = self.catalog.describe(item) if item else dict(metrics={},evidence_paths={})
        title = candidate.get('title') or ''
        name = details.get('experiment_title') or details.get('experiment_name') or title or details.get('question','')[:100]
        search = ' '.join(str(value or '') for value in
                          (name,title,details.get('user_intent'),details.get('question'),candidate.get('candidate_id')))
        request = dict(task_id=identifier,task_type=kind,candidate_id=candidate.get('candidate_id'),sha=candidate.get('sha'),
                       result_tier='review' if kind=='review' else 'sandbox',created_at=time.time(),
                       candidate=candidate,job_dir=str(job) if job else None,fingerprint=fingerprint(job) if job else {},
                       parent=parent,parent_task_id=parent['task_id'] if parent else None,
                       title_or_name=name,search_text=fold(search),**details)
        for row in self.store.listing('all','active'):
            self.store.reconcile(row,self.settings.task_dir(row['task_id'],exists=False))
        self.store.insert(request,work,brief)
        try:
            pid = self.launcher(self.settings,identifier,work)
        except (OSError,subprocess.TimeoutExpired) as exc:
            self.store.finish(identifier,'failed',previous='queued',
                              error=error_info(work,'launch_failed',str(exc)))
            return self.get_task(identifier)
        try:
            self.store.launcher(identifier,pid)
        except (OSError,sqlite3.Error) as exc:
            # The worker claims the already durable ticket on its own. A missing
            # launcher hint must not make the client retry a submitted experiment.
            logging.getLogger(__name__).warning('Launcher metadata unavailable for %s (%s)',identifier,type(exc).__name__)
        response = dict(task_id=identifier,task_type=kind,result_tier=request['result_tier'],status='queued',
                        candidate_id=request['candidate_id'],sha=request['sha'],parent_task_id=request['parent_task_id'],
                        codex_model=request.get('codex_model'),codex_effort=request.get('codex_effort'),
                        created_at=timestamp(request['created_at']))
        if kind=='review':
            response['workspace_dir'] = str(work)
        else:
            response.update(sandbox_dir=str(work),brief_path=str(work/'study_brief.md'))
        return response

    def list_tasks(self,query='',task_type='all',status='all',limit=10):
        if not isinstance(query,str) or len(query)>300 or type(limit) is not int or not 1<=limit<=100:
            raise ContractError('invalid_filter','查询最多 300 字符，limit 须在 1 至 100 之间')
        if task_type not in ('all','review','sandbox_experiment') or status not in ('all','active',*ACTIVE,*TERMINAL):
            raise ContractError('invalid_filter','任务类型或状态筛选无效')
        output = []
        terms = search_terms(query)
        if status in ('failed','timed_out'):
            for row in self.store.listing(task_type,'active',terms):
                self.store.reconcile(row,self.settings.task_dir(row['task_id'],exists=False))
        for row in self.store.listing(task_type,status,terms):
            if len(output)>=limit:
                break
            work = self.settings.task_dir(row['task_id'],exists=False)
            name = row['title_or_name']
            search = row['search_text']
            if not search:
                # Rows written before the upgrade still have their original request log.
                request_path = optional_file(work,'request.json')
                try:
                    request = read_json(request_path) if request_path else {}
                except (OSError,ValueError):
                    request = {}
                request = request if isinstance(request,dict) else {}
                candidate = request.get('candidate')
                title = candidate.get('title') if isinstance(candidate,dict) else None
                name = name or request.get('experiment_title') or request.get('experiment_name') or title or row['candidate_id'] or row['task_id']
                search = fold(' '.join(str(value or '') for value in
                                      (name,title,request.get('user_intent'),request.get('question'),row['candidate_id'])))
            if terms and not all(term in search for term in terms):
                continue
            row = self.store.reconcile(row,work)
            if status=='active' and row['status'] not in ACTIVE or status not in ('all','active') and row['status']!=status:
                continue
            result = {key:row[key] for key in ('task_id','task_type','result_tier','status','candidate_id','parent_task_id')}
            summary = json_value(row['summary'],{}) or {}
            result.update(title_or_name=name,created_at=timestamp(row['created_at']),finished_at=timestamp(row['finished_at']),
                          summary_preview=str(summary.get('summary') or '')[:280])
            output.append(result)
        return {'tasks':output}

    def cancel_task(self,task_id,reason=None):
        note = redact(text_arg(reason,'reason',1000)) if reason is not None else '用户取消'
        work = self.settings.task_dir(task_id,exists=False)
        changed = self.store.cancel(task_id,work,note)
        if changed:
            until = time.monotonic()+2
            while cleanup_state(self.store.read(task_id),work)=='pending' and time.monotonic()<until:
                time.sleep(.1)
        result = self.get_task(task_id)
        result['message'] = '人工任务已取消，已有日志保留' if changed else '原终态已保留'
        return result

    def get_task(self,task_id):
        work = self.settings.task_dir(task_id,exists=False)
        row = self.store.reconcile(self.store.read(task_id),work)
        evidence = []
        for name in [*(json_value(row['evidence'],[]) or []),'stdout.log','stderr.log','worker.log']:
            path = optional_file(work,name)
            if path and str(path) not in evidence:
                evidence.append(str(path))
        raw = optional_file(work,row['raw_report']) if row['raw_report'] else None
        elapsed = None
        if row['started_at'] is not None:
            elapsed = round(max(0,(row['finished_at'] or time.time())-row['started_at']),2)
        result = {key:row[key] for key in ('task_id','task_type','candidate_id','sha','parent_task_id','result_tier','status',
                                          'progress_note','launcher_pid','child_pid','worker_pid','exit_code','cancel_reason')}
        cleanup = cleanup_state(row,work)
        req_file = optional_file(work,'request.json')
        req_meta = {}
        if req_file:
            try:
                loaded = read_json(req_file)
                if isinstance(loaded,dict):
                    req_meta = loaded
            except (OSError,ValueError):
                req_meta = {}
        result.update(summary=json_value(row['summary']),raw_report_path=str(raw) if raw else None,
                      evidence_paths=evidence,error=json_value(row['error']),elapsed_seconds=elapsed,
                      codex_model=req_meta.get('codex_model','gpt-6.2-sol'),
                      codex_effort=req_meta.get('codex_effort','high'),
                      target_paths=json_value(row['target_paths'],[]),reference_paths=json_value(row['reference_paths'],[]),
                      cancel_cleanup=cleanup if row['status']=='cancelled' else None, execution_cleanup=cleanup,
                      **{key:timestamp(row[key]) for key in ('created_at','started_at','finished_at','child_started_at')})
        return result
