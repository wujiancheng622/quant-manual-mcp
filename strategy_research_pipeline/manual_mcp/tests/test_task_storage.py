import os
from pathlib import Path

import pytest

from manual_mcp import paths
from manual_mcp.tasks import ManualService, TaskStore


@pytest.mark.skipif(os.name != 'nt', reason='Windows deployment')
def test_default_manual_storage_shared_by_cli_and_worker(tmp_path, monkeypatch):
    project = tmp_path / 'research'
    project.mkdir()
    private = tmp_path / 'manual-data'
    monkeypatch.setattr(paths, 'DEFAULT_PROJECT', project)
    monkeypatch.setattr(paths, 'MANUAL_STORAGE', private)
    historical = tmp_path / 'snapshot'
    monkeypatch.setattr(paths, 'RESEARCH_WINDOWS', historical)
    monkeypatch.setenv('MANUAL_MCP_PROJECT_ROOT', str(project))
    settings = paths.Settings.from_env()
    service = ManualService(settings, launcher=lambda *_: os.getpid())
    ticket = service.request_sandbox_experiment(user_intent='offline', study_brief='Storage check')
    worker = paths.Settings(project, settings.timeout)
    assert worker.task_db == private / 'runtime' / 'manual_mcp_tasks.sqlite3'
    assert worker.task_dir(ticket['task_id']) == private / 'pilot_manual_runs' / ticket['task_id']
    assert TaskStore(worker).read(ticket['task_id'])['status'] == 'queued'
    assert settings.runtime == historical / 'strategy_research_pipeline' / 'runtime'
    assert not settings.runtime.exists()
    assert not settings.catalog.exists()
    other = paths.Settings(tmp_path / 'isolated')
    assert other.task_db == other.runtime / 'manual_mcp_tasks.sqlite3'
