"""Resolve all host paths before reading, staging, or writing anything."""
from dataclasses import dataclass
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat


SHA = re.compile(r'[0-9a-f]{64}')
CANDIDATE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}')
TASK_ID = re.compile(r'(?:rev|exp)_\d{8}_[0-9a-f]{24}')
MAX_EVIDENCE_BYTES = 96*1024**2
SECRET_NAME = re.compile(r'(?:^|[_.-])auth(?:entication|orization)?(?:$|[_.-])|secret|credential|password|api[_-]?key|token|cookie', re.I)
RESERVED = re.compile(r'(?i)^(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)')
MANUAL_STORAGE = Path('D:/CodexTasks/quant-manual-mcp-data')
DEFAULT_PROJECT = MANUAL_STORAGE
LEGACY_PROJECT = Path('D:/src/new_policy_test')
ARCHIVE_LINUX = '/home/wjc/src/quant-report-archive'
ARCHIVE_WINDOWS = Path(r'\\wsl.localhost\Ubuntu-24.04\home\wjc\src\quant-report-archive')
RESEARCH_WINDOWS = Path(r'\\wsl.localhost\Ubuntu-24.04\home\wjc\data\quant-report-research')
REFERENCE_ROOTS = tuple(map(Path,(
    'D:/src/new_policy_test','D:/src/etf',ARCHIVE_WINDOWS,
    'D:/网页端研报目录',
)))
PRIVATE_DIR = re.compile(r'(?i)^(?:qmt(?:$|[-_].*)|xtquant|userdata(?:_mini)?|国金证券.*|国金QMT.*|QuantResearchPipeline|credential[s]?)$')


class ContractError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Settings:
    project: Path
    timeout: int = 1200
    startup_timeout: int = 90
    reference_roots: tuple[Path,...] = REFERENCE_ROOTS
    max_active_tasks: int = 5

    @classmethod
    def from_env(cls):
        project = Path(os.environ.get('MANUAL_MCP_PROJECT_ROOT', DEFAULT_PROJECT))
        # Older Commander and stdio configurations still pass the original root.
        # Translate the identifier before probing any filesystem paths.
        if os.name == 'nt' and project == LEGACY_PROJECT:
            project = DEFAULT_PROJECT
        if not project.is_absolute():
            raise ContractError('invalid_root', '研究根目录必须是绝对路径')
        timeout = int(os.environ.get('MANUAL_MCP_TIMEOUT_SECONDS', '1200'))
        if not 10 <= timeout <= 7200:
            raise ValueError('MANUAL_MCP_TIMEOUT_SECONDS 须在 10 至 7200 秒之间')
        max_active = int(os.environ.get('MANUAL_MCP_MAX_ACTIVE_TASKS', '5'))
        if not 1 <= max_active <= 10:
            raise ValueError('MANUAL_MCP_MAX_ACTIVE_TASKS 须在 1 至 10 之间')
        checked(project, directory=True)
        return cls(project, timeout, max_active_tasks=max_active)

    @property
    def deployed(self):
        return self.project == DEFAULT_PROJECT or (os.name == 'nt' and self.project == LEGACY_PROJECT)

    @property
    def archive_enabled(self):
        return self.deployed and ARCHIVE_WINDOWS in self.reference_roots

    @property
    def pipeline(self):
        return self.project / 'strategy_research_pipeline'

    @property
    def historical_root(self):
        # Only the installed Windows deployment uses this frozen, SHA-verified snapshot.
        if os.name == 'nt' and self.deployed:
            return RESEARCH_WINDOWS
        return self.project

    @property
    def runtime(self):
        return self.historical_root / 'strategy_research_pipeline' / 'runtime'

    @property
    def jobs(self):
        return self.runtime / 'jobs'

    @property
    def catalog(self):
        return self.historical_root / 'strategy_catalog'

    @property
    def task_storage(self):
        # The stdio server, Commander and detached worker all construct Settings.
        # Keep the default deployment independent of the formal research runtime.
        if os.name == 'nt' and self.deployed:
            return MANUAL_STORAGE
        return self.pipeline

    @property
    def task_root(self):
        return self.task_storage / 'pilot_manual_runs'

    @property
    def task_db(self):
        return self.task_storage / 'runtime' / 'manual_mcp_tasks.sqlite3'

    def task_dir(self, task_id, *, exists=True):
        if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
            raise ContractError('invalid_task_id', '任务号格式无效')
        return contained(self.task_root, task_id, exists=exists, directory=True)


def relative_path(value):
    """Treat Windows and POSIX separators identically and reject ambiguous names."""
    if not isinstance(value, str) or not 1 <= len(value) <= 400:
        raise ContractError('invalid_path', '工件路径须为任务内的相对路径')
    parts = value.replace('\\','/').split('/')
    if any(not p or p in ('.','..') or p != p.rstrip(' .') or RESERVED.match(p)
           or any(ord(c)<32 or c in '<>:"|?*' for c in p) for p in parts):
        raise ContractError('invalid_path', '工件路径包含越界或不安全的名称')
    return Path(*parts)


def snapshot_database(path):
    return os.name == 'nt' and path in (
        RESEARCH_WINDOWS/'strategy_catalog/strategies.sqlite3',
        RESEARCH_WINDOWS/'strategy_research_pipeline/runtime/queue.sqlite3',
    )


def snapshot_evidence(path):
    if os.name != 'nt' or not path.is_relative_to(RESEARCH_WINDOWS):
        return False
    if path in (RESEARCH_WINDOWS/'strategy_catalog',
                RESEARCH_WINDOWS/'strategy_catalog/workflow_batches/windows_research_latest.md'):
        return True
    jobs = RESEARCH_WINDOWS/'strategy_research_pipeline/runtime/jobs'
    if not path.is_relative_to(jobs):
        return False
    parts = path.relative_to(jobs).parts
    return not parts or (bool(SHA.fullmatch(parts[0])) and '..' not in parts)


def checked(path, *, exists=True, directory=False, writable_file=False, archive_read=False, snapshot_read=False):
    """Reject symlinks, junctions, and reparse points even when resolving in-bound."""
    path = Path(os.path.abspath(path))
    if os.name == 'nt' and not re.fullmatch(r'[A-Za-z]:', path.drive):
        trusted = ((archive_read and path.is_relative_to(ARCHIVE_WINDOWS)) or
                   (snapshot_read and (snapshot_database(path) or snapshot_evidence(path))))
        if not (trusted and exists and not writable_file):
            raise ContractError('invalid_path', '只支持本机盘符路径')
    chain = [*reversed(path.parents), path]
    for item in chain:
        try:
            info = item.lstat()
        except FileNotFoundError:
            if exists:
                raise
            continue
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info,'st_file_attributes',0) & getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',0x400)):
            raise ContractError('invalid_path', '不允许软链接、目录联接或其他重解析点')
        if item != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                raise ContractError('invalid_path', '工件目录无效')
        elif not stat.S_ISREG(info.st_mode):
            raise ContractError('invalid_path', '工件须为普通文件')
        elif writable_file and info.st_nlink != 1:
            raise ContractError('invalid_path', '不允许写入硬链接文件')
    return path


def contained(root, name, *, exists=True, directory=False):
    evidence = exists and snapshot_evidence(root)
    base = checked(root, exists=exists, directory=True, snapshot_read=evidence)
    path = checked(base / relative_path(name),exists=exists,directory=directory,snapshot_read=evidence)
    if not path.resolve().is_relative_to(base.resolve()):
        raise ContractError('invalid_path', '工件不在许可目录内')
    return path


def optional_file(root, name):
    try:
        return contained(root,name)
    except (FileNotFoundError,ContractError):
        return None


def cannot_write_formal(path, settings):
    actual = Path(path).resolve()
    project = LEGACY_PROJECT if settings.deployed and os.name == 'nt' else settings.project
    runtime = project/'strategy_research_pipeline/runtime'
    protected = (settings.catalog.resolve(),settings.jobs.resolve(),(settings.runtime/'queue.sqlite3').resolve(),
                 (project/'strategy_catalog').resolve(),(runtime/'jobs').resolve(),(runtime/'queue.sqlite3').resolve())
    if any(actual.is_relative_to(item) for item in protected):
        raise ContractError('protected_path','拒绝写入正式台账、队列或研究目录')


def private_reference_part(part):
    stem = part.casefold()
    return bool(part.startswith('.') or SECRET_NAME.search(part) or PRIVATE_DIR.fullmatch(part)
                or '实盘' in part or stem in ('inbox','runtime','pilot_manual_runs','__pycache__','node_modules')
                or stem.endswith(('.env','mail.json','.sqlite','.sqlite3','.db')))


def reference_path(settings,value):
    """Resolve one caller-selected absolute path within the fixed research roots."""
    if not isinstance(value,str) or not 1<=len(value)<=420:
        raise ContractError('invalid_reference_path','参考路径须使用本机研究目录内的绝对路径')
    normalized = value.replace('\\','/').rstrip('/')
    # Accept only this deployment's fixed archive. Resolve saved Windows references here too.
    for prefix in (ARCHIVE_LINUX, ARCHIVE_WINDOWS.as_posix(), 'D:/src/quant-report-archive'):
        if os.name == 'nt' and (normalized == prefix or normalized.startswith(prefix + '/')):
            relative = relative_path(normalized[len(prefix)+1:]) if normalized != prefix else Path()
            candidate = ARCHIVE_WINDOWS / relative
            break
    else:
        drive,separator,tail = normalized.partition('/')
        if not separator or not re.fullmatch(r'[A-Za-z]:',drive):
            raise ContractError('invalid_reference_path','请使用本机盘符或指定的 WSL 成果库路径')
        relative = relative_path(tail)
        candidate = Path(drive+'/') / relative
    if any(private_reference_part(part) for part in relative.parts):
        raise ContractError('forbidden_reference_path','禁止读取实盘、交易终端、生产运行目录或凭据配置')
    roots = [root for root in settings.reference_roots if candidate.is_relative_to(root)]
    if not roots:
        raise ContractError('reference_outside_allowlist','参考路径不在已授权的研究白名单内')
    try:
        directory = stat.S_ISDIR(candidate.lstat().st_mode)
        actual = checked(candidate,directory=directory,archive_read=True)
    except FileNotFoundError as exc:
        raise ContractError('reference_not_found','参考文件或目录不存在') from exc
    canonical = actual.resolve()
    for root in roots:
        base = root.resolve()
        if canonical.is_relative_to(base) and not any(
                private_reference_part(part) for part in canonical.relative_to(base).parts):
            return canonical
    raise ContractError('forbidden_reference_path','参考路径的真实位置超出许可范围')


def read_json(path, limit=8*1024**2):
    with path.open('rb') as stream:
        data = stream.read(limit+1)
    if len(data)>limit:
        raise ValueError('JSON 工件超出读取上限')
    return json.loads(data.decode('utf-8-sig'))
