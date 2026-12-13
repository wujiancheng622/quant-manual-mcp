"""Only the configured, immutable historical source may be opened over WSL UNC."""
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from manual_mcp import catalog, paths

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='WSL host integration')
SHA = 'a'*64


def test_legacy_project_alias_needs_no_old_directory(tmp_path, monkeypatch):
    data = tmp_path/'manual-data'
    data.mkdir()
    legacy = tmp_path/'retired-project'
    monkeypatch.setattr(paths, 'DEFAULT_PROJECT', data)
    monkeypatch.setattr(paths, 'MANUAL_STORAGE', data)
    monkeypatch.setattr(paths, 'LEGACY_PROJECT', legacy)
    monkeypatch.setattr(paths, 'RESEARCH_WINDOWS', tmp_path/'historical')
    monkeypatch.setenv('MANUAL_MCP_PROJECT_ROOT', str(legacy))
    cfg = paths.Settings.from_env()
    assert not legacy.exists() and cfg.project == data
    assert cfg.task_db == data/'runtime/manual_mcp_tasks.sqlite3'
    assert cfg.archive_enabled and paths.Settings(legacy).task_db == cfg.task_db
    for forbidden in ('strategy_catalog/strategies.sqlite3', 'strategy_research_pipeline/runtime/queue.sqlite3',
                      'strategy_research_pipeline/runtime/jobs/any'):
        with pytest.raises(paths.ContractError):
            paths.cannot_write_formal(legacy/forbidden, cfg)
    monkeypatch.delenv('MANUAL_MCP_PROJECT_ROOT')
    assert paths.Settings.from_env() == cfg
    assert not legacy.exists()


def test_default_and_isolated_sources_stay_separate(tmp_path):
    cfg = paths.Settings(paths.DEFAULT_PROJECT)
    root = paths.RESEARCH_WINDOWS
    assert cfg.catalog == root/'strategy_catalog'
    assert cfg.jobs == root/'strategy_research_pipeline/runtime/jobs'
    assert cfg.task_root == paths.MANUAL_STORAGE/'pilot_manual_runs'
    assert root not in cfg.reference_roots
    assert not paths.snapshot_evidence(root/'strategy_catalog/research_materials/inbox/report.pdf')
    assert not paths.snapshot_evidence(cfg.jobs/'other/source.pdf')
    assert not paths.snapshot_evidence(cfg.jobs/SHA/'..'/'elsewhere')
    assert paths.snapshot_evidence(cfg.jobs/SHA/'retest-12345678/protocol.json')
    assert paths.snapshot_database(cfg.runtime/'queue.sqlite3')
    assert not paths.snapshot_database(cfg.task_db)
    other = paths.Settings(tmp_path)
    assert other.runtime == tmp_path/'strategy_research_pipeline/runtime'
    assert other.catalog == tmp_path/'strategy_catalog'


def test_snapshot_is_not_a_generic_unc_allowlist():
    cfg = paths.Settings(paths.DEFAULT_PROJECT)
    file = cfg.jobs/SHA/'source.pdf'
    with pytest.raises(paths.ContractError):
        paths.checked(file)
    with pytest.raises(paths.ContractError):
        paths.checked(file, archive_read=True)
    with pytest.raises(paths.ContractError):
        paths.checked(file, snapshot_read=True, writable_file=True)
    with pytest.raises(paths.ContractError):
        paths.checked(file, snapshot_read=True, exists=False)
    with pytest.raises(paths.ContractError):
        paths.checked(paths.RESEARCH_WINDOWS/'strategy_catalog/research_materials/inbox/a.pdf', snapshot_read=True)
    with pytest.raises(paths.ContractError):
        paths.reference_path(cfg, str(file))
    with pytest.raises(paths.ContractError):
        paths.contained(cfg.jobs, SHA+'/result.json', exists=False)


@pytest.mark.parametrize('sidecar', ['-wal','-journal','reparse',None])
def test_snapshot_requires_clean_journal_and_readonly_uri(monkeypatch, sidecar):
    cfg = paths.Settings(paths.DEFAULT_PROJECT)
    filename = cfg.runtime/'queue.sqlite3'
    monkeypatch.setattr(catalog, 'checked', lambda path, *, snapshot_read: path if snapshot_read else None)
    def lstat(path):
        if sidecar == 'reparse' and path.name.endswith('-wal'):
            return MagicMock(st_size=0, st_file_attributes=0x400)
        if sidecar and path.name.endswith(sidecar):
            return MagicMock(st_size=1, st_file_attributes=0)
        raise FileNotFoundError
    monkeypatch.setattr(Path, 'lstat', lstat)
    connect = MagicMock()
    monkeypatch.setattr(catalog.sqlite3, 'connect', connect)
    if sidecar:
        with pytest.raises(paths.ContractError, match='未合并日志'), catalog.read_database(filename):
            pytest.fail('unexpected SQLite open')
        connect.assert_not_called()
    else:
        with catalog.read_database(filename):
            pass
        connect.assert_called_once_with('file://'+filename.as_posix()+'?mode=ro&immutable=1', uri=True,timeout=1)
        connect.return_value.execute.assert_called_once_with('PRAGMA query_only = ON')
        connect.return_value.close.assert_called_once()
