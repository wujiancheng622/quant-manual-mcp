"""Read-only views of the historical research catalog and queue."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime,timezone
import hashlib
import json
import math
import ntpath
import re
import sqlite3
import unicodedata

from .paths import CANDIDATE_ID,MAX_EVIDENCE_BYTES,SHA,ContractError,checked,contained,optional_file,read_json,snapshot_database


DIAGNOSTIC_STATES = {'diagnostic','v1_diagnostic_fail'}
CLOSED_WITHOUT_V1 = {'stopped','backtested','scope_excluded','invalid_replay','previous','audit_rejected'}


def fold(text):
    return unicodedata.normalize('NFKC',str(text or '')).casefold()


def search_terms(text):
    return tuple(dict.fromkeys(re.findall(r'[^\W_]+',fold(text))))


def recency(item):
    value = item.queue.get('updated') if item.owns_queue else None
    value = value or item.record.get('recorded_at')
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.timestamp()
    except (ValueError,TypeError,OverflowError,OSError):
        return 0


def sha256_file(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def matches_digest(path,expected,limit=MAX_EVIDENCE_BYTES):
    if path is None or not isinstance(expected,str) or not SHA.fullmatch(expected):
        return False
    try:
        before = path.stat()
        if before.st_nlink!=1 or not 0<before.st_size<=limit or sha256_file(path)!=expected:
            return False
        after = path.stat()
        return (before.st_ino,before.st_size,before.st_mtime_ns)==(after.st_ino,after.st_size,after.st_mtime_ns)
    except OSError:
        return False


def as_object(data):
    return data if isinstance(data,dict) else {}


def object_file(path):
    try:
        return as_object(read_json(path)) if path else {}
    except (OSError,ValueError):
        return {}


@contextmanager
def read_database(path):
    """Read the fixed WSL snapshot immutably. Local project databases remain WAL-aware."""
    frozen = snapshot_database(path)
    path = checked(path, snapshot_read=frozen)
    uri = path.as_uri()+'?mode=ro'
    if frozen:
        # SQLite on Windows requires an empty URI authority with a UNC filename.
        # A non-empty journal would make immutable reads unsafe, so fail closed.
        if not uri.startswith('file://wsl.localhost/'):
            raise ContractError('source_unavailable','历史快照路径不符合固定部署')
        for suffix in ('-wal','-journal'):
            try:
                meta = path.with_name(path.name+suffix).lstat()
            except FileNotFoundError:
                continue
            if meta.st_size or getattr(meta,'st_file_attributes',0) & 0x400:
                raise ContractError('source_unavailable','历史快照存在未合并日志，请先完成对账')
        uri = 'file://' + uri[5:] + '&immutable=1'
    with closing(sqlite3.connect(uri,uri=True,timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only = ON')
        yield db


@dataclass
class Candidate:
    candidate_id: str | None
    sha: str | None
    title: str
    variant: str
    family: str
    record: dict
    queue: dict
    aliases: tuple[str,...] = ()
    source_name: str = ''

    @property
    def owns_queue(self):
        return bool(self.queue) and (not self.candidate_id or self.queue.get('candidate')==self.candidate_id)


class Catalog:
    def __init__(self,settings):
        self.settings = settings

    def candidates(self):
        try:
            with read_database(self.settings.catalog/'strategies.sqlite3') as entries, \
                    read_database(self.settings.runtime/'queue.sqlite3') as queue:
                versions = [dict(row) for row in entries.execute('select id,title,variant,family,url,record_json from entries')]
                alias_map = {}
                for url,entry_id in entries.execute('select url,entry_id from aliases'):
                    alias_map.setdefault(entry_id,[]).append(url)
                jobs = {row['sha']:dict(row) for row in queue.execute('select * from queue')
                        if isinstance(row['sha'],str) and SHA.fullmatch(row['sha'])}
        except (OSError,sqlite3.Error) as exc:
            raise ContractError('source_unavailable','正式台账或队列暂不可读') from exc
        by_id = {j['candidate']:j for j in jobs.values() if j.get('candidate')}
        items = []
        covered = set()
        for ver in versions:
            try:
                meta = as_object(json.loads(ver['record_json']))
            except (TypeError,ValueError):
                meta = {}
            job = by_id.get(ver['id'])
            sha = job['sha'] if job else meta.get('pdf_sha256')
            if sha and (not isinstance(sha,str) or not SHA.fullmatch(sha)):
                sha = None
            source = job or jobs.get(sha,{})
            if job:
                covered.add(sha)
            items.append(Candidate(ver['id'],sha,ver['title'],ver['variant'],ver['family'],
                                   meta,source,tuple(alias_map.get(ver['id'],[]))+((ver['url'] or ''),),
                                   ntpath.basename(source.get('original') or source.get('archived') or '')))
        for sha,job in jobs.items():
            if sha not in covered:
                items.append(Candidate(job.get('candidate'),sha,job['title'],'','',{},job,(),
                                       ntpath.basename(job.get('original') or job.get('archived') or '')))
        return items

    def matches(self,query,*,exact=False):
        if not isinstance(query,str) or len(query)>300 or exact and not query.strip():
            raise ContractError('invalid_query','查询最多 300 字符，发单候选必须非空')
        q = fold(query.strip())
        if exact and not (CANDIDATE_ID.fullmatch(q) or SHA.fullmatch(q)):
            raise ContractError('invalid_candidate_id','候选须使用精确 candidate_id 或完整 SHA-256')
        noticed,matched = [],[]
        stem = bool(re.fullmatch(r'[0-9a-f]{6,64}',q))
        terms = search_terms(q)
        if q and not terms:
            return []
        for item in self.candidates():
            if q and q==fold(item.candidate_id):
                noticed.append(item)
            if exact:
                if q==item.sha:
                    matched.append((item,1,1))
                continue
            fields = ((item.title,5),(item.queue.get('title'),4),(item.source_name,4),
                      (item.variant,3),(item.family,3),(item.candidate_id,3),(item.sha,3),
                      *((value,2) for value in item.aliases),(json.dumps(item.record,ensure_ascii=False),1))
            fields = [(fold(value),weight) for value,weight in fields]
            if stem:
                if (item.sha or '').startswith(q):
                    matched.append((item,1,5))
                continue
            weights = [max((weight for value,weight in fields if term in value),default=0) for term in terms]
            count = sum(weight>0 for weight in weights)
            if count or not q:
                phrase = max((weight for value,weight in fields if q and q in value),default=0)
                matched.append((item,count,sum(weights)+phrase))
        if noticed:
            matched = [(item,1,1) for item in noticed]
        return sorted(matched,key=lambda hit:(hit[1],hit[2],recency(hit[0]),hit[0].candidate_id or ''),reverse=True)

    def for_task(self,identifier):
        if not isinstance(identifier,str) or not CANDIDATE_ID.fullmatch(identifier):
            raise ContractError('invalid_candidate_id','候选须使用精确 candidate_id 或完整 SHA-256')
        items = self.matches(identifier,exact=True)
        if not items:
            raise ContractError('candidate_not_found','未找到此候选')
        if len(items)>1:
            raise ContractError('ambiguous_candidate','此指纹关联多个版本，请使用精确 candidate_id')
        item = items[0][0]
        job = self.job_dir(item)
        if not job or not first_file(job,'source.pdf','source.txt','protocol.json','official_submission.json',
                                     'evidence.md','replay.md','v1_diagnostic.json'):
            raise ContractError('artifacts_unavailable','此候选暂无可定位的独立研究工件')
        return item,job

    def job_dir(self,item):
        if not item.sha:
            return None
        if item.queue and not item.owns_queue:
            return None
        try:
            base = contained(self.settings.jobs,item.sha,directory=True)
            retest = item.queue.get('retest')
            if retest:
                if not isinstance(retest,str) or not re.fullmatch(r'retest-[0-9a-f]{8,64}',retest):
                    return None
                return contained(base,retest,directory=True)
            return base
        except (FileNotFoundError,ContractError):
            return None

    def lookup(self,query='',limit=10,status_filter='all'):
        if type(limit) is not int or not 1<=limit<=50:
            raise ContractError('invalid_limit','limit 须在 1 至 50 之间')
        if status_filter not in ('all','passed','v1_fail','pending','diagnostic'):
            raise ContractError('invalid_status_filter','不支持该候选状态')
        matches = []
        verified = {}
        for item,count,_ in self.matches(query):
            row = item.queue if item.owns_queue else {}
            state = row.get('status') or item.record.get('research_status')
            if status_filter=='passed' and row.get('v1')!='PASS':
                continue
            if status_filter=='v1_fail' and row.get('v1')!='FAIL':
                continue
            if status_filter=='diagnostic' and state not in DIAGNOSTIC_STATES:
                continue
            if status_filter=='pending' and (row.get('v1') in ('PASS','FAIL') or
                                             state in DIAGNOSTIC_STATES or state in CLOSED_WITHOUT_V1):
                continue
            if status_filter in ('passed','v1_fail'):
                full = self.describe(item)
                if full['result_tier']!='official_v1':
                    continue
                verified[id(item)] = full
            matches.append((item,count))
        full_count = len(search_terms(query))
        # A hex prefix or an exact candidate is a direct identifier, not a term query.
        if matches and matches[0][1]==full_count:
            matches = [hit for hit in matches if hit[1]==full_count]
        hits = [item for item,_ in matches]
        if not hits:
            return {'match_status':'not_found','candidates':[]}
        if len(hits)>1:
            rows = []
            for item in hits[:limit]:
                full = verified.get(id(item)) or self.describe(item)
                rows.append(dict(candidate_id=item.candidate_id,sha=item.sha,title=item.title,variant=item.variant,
                                 result_tier=full['result_tier'],status=full['stage_status']['status'],
                                 v1=full['stage_status']['v1'],net_cagr=full['metrics']['net_cagr'],
                                 mdd=full['metrics']['mdd'],updated=full['updated']))
            return {'match_status':'ambiguous','total_matches':len(hits),'candidates':rows}
        return {'match_status':'exact',**(verified.get(id(hits[0])) or self.describe(hits[0]))}

    def describe(self,item):
        job = self.job_dir(item)
        row = item.queue if item.owns_queue else {}
        paths = {}
        tier = 'pending'
        score = quality = decision = {}
        recorded_v1 = row.get('v1')
        audit_valid = False
        if job:
            paths['job_dir'] = str(job)
            for key,names in {
                'source_document':('source.pdf','source.txt'), 'freeze_receipt':('freeze_receipt.json',),
                'protocol':('protocol.json',),'replay_md':('replay.md',),'review_md':('evidence.md',),
                'v1_quality':('v1_quality.json',),'v1_diagnostic':('v1_diagnostic.json',),
                'official_submission':('official_submission.json',),'replay_sample':('replay_sample_result.json',),
            }.items():
                add_file(paths,key,job,*names)
            quality = object_file(optional_file(job,'v1_quality.json'))
            if recorded_v1 in ('PASS','FAIL'):
                score, score_path, ledger = official_score(job,item.candidate_id,recorded_v1)
                if score:
                    tier = 'official_v1'
                    paths.update(v1_result=str(score_path),ledger=str(ledger))
            if not score and row.get('status') in DIAGNOSTIC_STATES:
                value = object_file(optional_file(job,'v1_diagnostic.json'))
                if value.get('run_role')=='DIAGNOSTIC_ONLY':
                    score = value
                    tier = 'diagnostic'
            audit_dir = current_audit(job)
            if audit_dir is not None:
                file = optional_file(audit_dir,'simulation_decision.json')
                candidate = object_file(file)
                if (tier=='official_v1' and as_object(score.get('inputs')).get('ledger_sha256')
                        and candidate.get('v1_ledger_sha256')==score['inputs']['ledger_sha256']
                        and {'passed':'approved','audit_hold':'pending','audit_rejected':'rejected'}.get(row.get('status'))
                        == candidate.get('outcome') and candidate.get('outcome') in ('approved','pending','rejected')
                        and not (candidate['outcome']=='approved' and (candidate.get('hard') or candidate.get('pending')))
                        and audit_matches(audit_dir,candidate)):
                    decision = candidate
                    audit_valid = True
                    paths['simulation_decision'] = str(file)
                add_file(paths,'audit_md',audit_dir,'audit.md')
        add_file(paths,'batch_summary',self.settings.catalog,'workflow_batches/windows_research_latest.md')
        result_metrics = {k:score.get(f) for k,f in (('net_cagr','cagr'),('mdd','mdd'),('sharpe','sharpe'))}
        if result_metrics['sharpe'] is None:
            result_metrics['sharpe'] = score.get('sharpe_ratio')
        result_metrics.update(date_range=dict(start=score.get('start'),end=score.get('end')),
                              cost_profile=score.get('cost_profile'),run_role=score.get('run_role'),
                              benchmark_revision=score.get('benchmark_revision'),scoring_mdd=score.get('scoring_mdd'),
                              ledger_sha256=as_object(score.get('inputs')).get('ledger_sha256'))
        state = row.get('status') or item.record.get('research_status') or 'pending'
        v1_mismatch = recorded_v1 in ('PASS','FAIL') and tier!='official_v1'
        return dict(candidate_id=item.candidate_id,sha=item.sha,title=item.title,variant=item.variant,
                    family=item.family,result_tier=tier,updated=row.get('updated') or item.record.get('recorded_at'),
                    stage_status=dict(status='v1_receipt_unverified' if v1_mismatch else state,
                                      recorded_status=state,recorded_v1=recorded_v1,
                                      v1=recorded_v1 if tier=='official_v1' else None,pending_audit=row.get('pending_audit'),
                                      mail=row.get('mail'),evidence_status=score.get('evidence_status')),
                    metrics=result_metrics,audit_summary=dict(
                        independent_22_complete=audit_valid,passed_22=audit_valid and decision.get('outcome')=='approved',
                        simulation_outcome=decision.get('outcome'),policy=decision.get('policy')),
                    gaps=dict(key_gaps=quality.get('key_gaps',[]),reported_gaps=quality.get('reported_gaps',[]),
                              pending=decision.get('pending',[]),detail=row.get('detail')),
                    evidence_paths=paths)


def official_score(job,candidate_id,grade):
    score_file = first_file(job,'v1_result_verified.json','v1_result.json')
    score = object_file(score_file)
    submission_file = optional_file(job,'official_submission.json')
    submission = object_file(submission_file)
    inputs = as_object(score.get('inputs'))
    ledger_path = submission.get('ledger_path')
    ledger = optional_file(job,ledger_path) if isinstance(ledger_path,str) else None
    if (score.get('run_role')=='OFFICIAL_MAIN' and score.get('cost_scenario')=='NORMAL'
            and score.get('screening_status')==grade and score.get('name')
            and (not candidate_id or score['name']==candidate_id)
            and score['name']==submission.get('strategy_id') and score.get('strategy_version')
            and score['strategy_version']==submission.get('strategy_version')
            and matches_digest(ledger,inputs.get('ledger_sha256'))
            and matches_digest(submission_file,inputs.get('submission_sha256'),8*1024**2)):
        if 'quality_sha256' in submission and (
                submission['quality_sha256']!=inputs.get('quality_sha256') or
                not matches_digest(optional_file(job,'v1_quality.json'),inputs.get('quality_sha256'),8*1024**2)):
            return {},None,None
        return score,score_file,ledger
    return {},None,None


def first_file(root,*names):
    return next((file for name in names if (file:=optional_file(root,name)) is not None),None)


def add_file(result,key,root,*names):
    file = first_file(root,*names)
    if file:
        result[key] = str(file)


def current_audit(job):
    latest = object_file(optional_file(job,'latest_audit.json')).get('id')
    if latest is None:
        return job
    if not isinstance(latest,str) or not re.fullmatch(r'[0-9a-f]{20}',latest):
        return None
    try:
        return contained(job,f'audits/{latest}',directory=True)
    except (FileNotFoundError,ContractError):
        return None


def audit_matches(audit_dir,decision):
    expected = decision.get('audit_sha256')
    if not isinstance(expected,str) or not SHA.fullmatch(expected) or not optional_file(audit_dir,'audit.md'):
        return False
    ids = {f'QG-{number:02d}' for number in range(1,23)}
    for file in audit_dir.glob('audit*decision.json'):
        path = optional_file(audit_dir,file.name)
        if not matches_digest(path,expected,8*1024**2):
            continue
        audit = object_file(path)
        checks, numbers = audit.get('checks'),audit.get('numbers')
        if not (isinstance(checks,list) and len(checks)==22 and all(
                isinstance(check,dict) and isinstance(check.get('id'),str)
                and check.get('status') in ('pass','hit','unverified','not_applicable')
                and check.get('severity') in (('P0','P1') if check['status']=='hit' else ('none',))
                and isinstance(check.get('evidence'),str) for check in checks)
                and {check['id'] for check in checks}==ids
                and isinstance(audit.get('key_evidence_complete'),bool)
                and isinstance(numbers,dict) and set(numbers)=={'trials_per_year','cagr_without_top','break_even_cost_bp'}
                and all(isinstance(point,dict) and isinstance(point.get('basis'),str) and point['basis'].strip()
                        and 'value' in point and (point['value'] is None or
                        type(point['value']) in (int,float) and -math.inf<point['value']<math.inf)
                        for point in numbers.values())):
            return False
        phase = file.name.removesuffix('_decision.json')
        dispatch = object_file(optional_file(audit_dir,f'{phase}_dispatch.json'))
        if dispatch.get('returncode')!=0 or not isinstance(dispatch.get('sha256'),str) or not SHA.fullmatch(dispatch['sha256']):
            return False
        if 'decision_sha256' in dispatch:
            return dispatch['decision_sha256']==expected
        # Older receipts bound the input only. Their independent output is kept in JSONL.
        log = optional_file(audit_dir,f'{phase}.jsonl')
        if log is None or log.stat().st_size>MAX_EVIDENCE_BYTES:
            return False
        answer = None
        with log.open(encoding='utf-8-sig',errors='replace') as stream:
            for line in stream:
                try:
                    event = as_object(json.loads(line.lstrip('\x00\ufeff')))
                    item = as_object(event.get('item'))
                    if event.get('type')=='item.completed' and item.get('type')=='agent_message':
                        answer = as_object(json.loads(item.get('text')))
                except (TypeError,ValueError):
                    continue
        return bool(answer and answer==audit)
    return False
