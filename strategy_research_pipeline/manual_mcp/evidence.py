"""Validate and stage explicit, bounded copies of a candidate's evidence."""
import re
import shutil
import stat
from collections import deque
from itertools import islice
from pathlib import Path

from .catalog import object_file,sha256_file
from .paths import MAX_EVIDENCE_BYTES,ContractError,checked,contained,optional_file,private_reference_part,reference_path,relative_path


SUFFIXES = {'.csv','.parquet','.json','.jsonl','.txt','.md','.py','.pdf','.docx','.xlsx',
            '.png','.jpg','.jpeg','.yaml','.yml','.toml'}
MAX_FILE_BYTES = MAX_EVIDENCE_BYTES
MAX_SNAPSHOT_BYTES = 384*1024**2
MAX_SNAPSHOT_FILES = 320
MAX_REFERENCE_ENTRIES = 5000
CORE = (
    'protocol.json','freeze_receipt.json','official_submission.json','v1_result.json','v1_result_verified.json',
    'v1_quality.json','v1_diagnostic.json','simulation_decision.json','audit_decision.json','audit.md',
    'evidence.md','replay.md','source.txt','source.pdf','replay.py','replay_inputs.json',
    'replay_seal.json','replay_sample_result.json','account_validation.json','account_evidence.json',
    'fee_schedule.csv','calendar.json',
)
DATA_WORD = re.compile(r'.*(?:token|password|secret|credential|api[_-]?key|cookie|auth)\s*(?:=|:)',re.I)
KEY_VALUE = re.compile(
    r'(?i)(\bBearer\s+|(?:api[_-]?key|token|secret|password|refresh_token|authorization)\s*["\x27]?\s*[:=]\s*["\x27]?)'
    r'[^ \r\n,"\x27\]}]+')
KEY_TOKEN = re.compile(r'\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{10,}|eyJ[A-Za-z0-9_.-]{20,})\b')


def redact(value):
    return KEY_TOKEN.sub('[REDACTED]',KEY_VALUE.sub(r'\1[REDACTED]',value))


def evidence_path(job,name):
    relative = relative_path(name)
    if relative.suffix.lower() not in SUFFIXES or any(private_reference_part(part) for part in relative.parts):
        raise ContractError('invalid_focus_path','重点工件必须是可用的研报、研究代码或只读数据文件')
    try:
        file = contained(job,relative.as_posix())
    except FileNotFoundError as exc:
        raise ContractError('invalid_focus_path','指定重点工件不存在') from exc
    if any(private_reference_part(part) for part in file.resolve().relative_to(job.resolve()).parts):
        raise ContractError('invalid_focus_path','禁止读取邮件、凭据和交易工件')
    if file.stat().st_size>MAX_FILE_BYTES:
        raise ContractError('focus_too_large','重点工件超过单文件复制上限')
    return file


def validate_focus(job,paths):
    if paths is None:
        return []
    if not isinstance(paths,list) or len(paths)>16:
        raise ContractError('invalid_focus_path','focus_paths 须为最多 16 项的相对文件路径列表')
    result = []
    for name in paths:
        try:
            relative = evidence_path(job,name).relative_to(job).as_posix()
        except ContractError as exc:
            raise ContractError('invalid_focus_path',str(exc)) from exc
        if relative not in result:
            result.append(relative)
    return result


def validate_references(settings,paths):
    if paths is None:
        return []
    if not isinstance(paths,list) or len(paths)>12:
        raise ContractError('invalid_reference_path','参考路径须为最多 12 项的绝对文件或目录列表')
    result = []
    for name in paths:
        actual = reference_path(settings,name)
        if actual.is_file() and actual.suffix.lower() not in SUFFIXES:
            raise ContractError('invalid_reference_path','此文件类型不适合投影到研究沙盒')
        if str(actual) not in result:
            result.append(str(actual))
    return result


def fingerprint(job):
    result = {}
    for key in ('source.pdf','source.txt','protocol.json','freeze_receipt.json','official_submission.json',
                'replay_seal.json','v1_result.json','v1_result_verified.json','v1_diagnostic.json'):
        if path := optional_file(job,key):
            info = path.stat()
            if info.st_nlink!=1 or info.st_size>MAX_FILE_BYTES:
                raise ContractError('unsafe_baseline','候选的身份工件超过限制或使用硬链接')
            result[key] = sha256_file(path)
    return result


def metadata_files(job,view):
    paths = view.get('evidence_paths',{})
    result = []
    for key in ('simulation_decision','audit_md','ledger'):
        if key in paths:
            try:
                result.append(Path(paths[key]).relative_to(job).as_posix())
            except ValueError:
                continue
    return result


def listed_files(job,view):
    """Only explicit replay dependencies. Never enumerate raw trees or credentials."""
    sources = [(job,'')]
    ledger = view.get('evidence_paths',{}).get('ledger')
    if ledger:
        try:
            parent = Path(ledger).parent
            if parent!=job:
                sources.append((parent,parent.relative_to(job).as_posix()+'/'))
        except ValueError:
            pass
    for root,prefix in sources:
        manifest = object_file(optional_file(root,'replay_inputs.json'))
        files = manifest.get('files',[])
        if isinstance(files,list):
            for name in files[:MAX_SNAPSHOT_FILES]:
                if isinstance(name,str):
                    yield prefix + name
        account = object_file(optional_file(root,'account_evidence.json'))
        for key in ('quotes','fills','positions','events','fee_schedule','cash_actions'):
            if isinstance(account.get(key),str):
                yield prefix + account[key]


def credentials_in_text(path):
    if path.suffix.lower() not in {'.txt','.md','.py','.json','.jsonl','.toml','.yaml','.yml','.csv'}:
        return False
    with path.open('r',encoding='utf-8',errors='replace') as stream:
        for line in stream:
            if KEY_TOKEN.search(line):
                return True
            # Ordinary data keys are common. Skip lines only for actual assigned secrets.
            if DATA_WORD.search(line) and KEY_VALUE.search(line):
                return True
    return False


def reference_files(root,omitted,label,cancelled=None, *, file_allowed=None):
    """Bound the walk and never follow links or protected directory names."""
    queue = deque([(root,0)])
    visits = 0
    while queue and visits<MAX_REFERENCE_ENTRIES:
        directory,depth = queue.popleft()
        if cancelled and cancelled():
            raise ContractError('task_cancelled','任务已取消')
        try:
            remaining = MAX_REFERENCE_ENTRIES-visits
            entries = list(islice(directory.iterdir(),remaining+1))
        except OSError:
            omitted[f'{label}/{directory.relative_to(root).as_posix()}'] = '目录不可读取'
            continue
        if len(entries)>remaining:
            omitted[label] = '达到目录快照遍历上限'
        for entry in sorted(entries[:remaining],key=lambda p:p.name.casefold()):
            visits += 1
            if private_reference_part(entry.name):
                continue
            try:
                if stat.S_ISDIR(entry.lstat().st_mode):
                    if depth<8:
                        queue.append((checked(entry,directory=True,archive_read=True),depth+1))
                    continue
                if (file_allowed(entry) if file_allowed else entry.suffix.lower() in SUFFIXES):
                    yield checked(entry,archive_read=True)
            except (OSError,ContractError):
                omitted[f'{label}/{entry.relative_to(root).as_posix()}'] = '工件不可安全读取'
    if queue or visits>=MAX_REFERENCE_ENTRIES:
        omitted[label] = '达到目录快照遍历上限'


def stage_inputs(job,destination,request,*,settings=None,parent=None,market=None,cancelled=None):
    if job and fingerprint(job)!=request['fingerprint']:
        raise ContractError('candidate_changed','候选的账本版本或冻结证据在排队后发生变化，请重新选择')
    destination.mkdir(exist_ok=False)
    limit = MAX_SNAPSHOT_BYTES
    required = set(request['focus_paths'])
    expected_ledger = request['candidate']['metrics'].get('ledger_sha256')
    ledger = request['candidate']['evidence_paths'].get('ledger')
    staged, omitted = {}, {}

    def take(source,name,owner):
        nonlocal limit
        if cancelled and cancelled():
            raise ContractError('task_cancelled','任务已取消')
        if name in staged:
            return
        if len(staged)>=MAX_SNAPSHOT_FILES:
            raise ContractError('snapshot_limit','快照文件数上限')
        info = source.stat()
        size = info.st_size
        if size>limit or size>MAX_FILE_BYTES:
            raise ContractError('snapshot_limit','快照字节上限')
        if info.st_nlink!=1 or credentials_in_text(source):
            raise ContractError('sensitive_evidence','检测到硬链接或可能包含凭据的文件')
        target = contained(destination,name,exists=False)
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,target)
        copied = sha256_file(target)
        if copied != sha256_file(source) or target.stat().st_size!=size:
            raise ContractError('candidate_changed','工件在复制时发生变化，请重新派单')
        if expected_ledger and ledger and str(source)==ledger and copied!=expected_ledger:
            raise ContractError('candidate_changed','主账本指纹与正式评分不符')
        limit -= size
        staged[name] = {'sha256':copied,'bytes':size,'source':owner}

    def optional_take(source,name,owner):
        try:
            take(source,name,owner)
        except ContractError as exc:
            if exc.code in ('task_cancelled','candidate_changed'):
                raise
            omitted[name] = str(exc)

    if job:
        desired = dict.fromkeys([*request['focus_paths'],*metadata_files(job,request['candidate']),
                                 *CORE,*listed_files(job,request['candidate'])])
        for name in desired:
            try:
                take(evidence_path(job,name),'baseline/'+name,'candidate')
            except ContractError as exc:
                if name in required or exc.code in ('task_cancelled','candidate_changed'):
                    raise
                if optional_file(job,name):
                    omitted['baseline/'+name] = str(exc)
    for group in ('target_paths','reference_paths'):
        namespace = 'targets' if group=='target_paths' else 'references'
        for number,value in enumerate(request.get(group,()),1):
            source = reference_path(settings,value)
            label = f'{namespace}/{number:02d}-{source.name}'
            if source.is_file():
                take(source,label,group)
            else:
                for child in reference_files(source,omitted,label,cancelled):
                    optional_take(child,label+'/'+child.relative_to(source).as_posix(),group)
                    if len(staged)>=MAX_SNAPSHOT_FILES:
                        omitted[label] = '达到快照文件数上限'
                        break
    if parent:
        label = 'parent'
        for name in ('study_brief.md','codex_report.json'):
            if source := optional_file(parent,name):
                optional_take(source,label+'/'+name,'parent')
        if source := optional_file(parent,'input/probe.json'):
            optional_take(source,label+'/probe.json','parent')
        for name,namespace in (('work','work'),('input/baseline','source/baseline'),
                               ('input/references','source/references'),('input/targets','source/targets'),
                               ('input/parent/source','source')):
            try:
                source = contained(parent,name,directory=True)
            except FileNotFoundError:
                continue
            for child in reference_files(source,omitted,label+'/'+namespace,cancelled):
                optional_take(child,label+'/'+namespace+'/'+child.relative_to(source).as_posix(),'parent')
                if len(staged)>=MAX_SNAPSHOT_FILES:
                    omitted[label] = '达到快照文件数上限'
                    break
    if market is not None:
        import json

        probe = destination/'probe.json'
        probe.write_text(json.dumps(market,ensure_ascii=False,indent=2),encoding='utf-8')
        staged['probe.json'] = {'sha256':sha256_file(probe),'bytes':probe.stat().st_size,'source':'probe'}
    if job and fingerprint(job)!=request['fingerprint']:
        raise ContractError('candidate_changed','冻结证据在复制时发生变化，请重新派单')
    return dict(files=staged,omitted=omitted)
