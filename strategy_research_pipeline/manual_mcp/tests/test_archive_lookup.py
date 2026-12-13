import sqlite3

from manual_mcp import archive_lookup
from manual_mcp.paths import Settings, DEFAULT_PROJECT
from manual_mcp.tasks import ManualService


def test_archive_lookup_selects_version_without_touching_databases(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("unexpected database access")
    monkeypatch.setattr(sqlite3, "connect", unexpected)
    service = ManualService(Settings(DEFAULT_PROJECT))
    common = dict(sha="1"*64, title="ETF", status="audit_hold", v1="PASS", net_cagr=.1, mdd=.2)
    formal = dict(common, scope="formal", source="historical", candidate_id="s-1111111111111111",
                  path="results/"+"1"*16+"/initial")
    batch = dict(common, scope="batch", source="example", candidate_id="r01_case",
                 status="STOPPED_V1_FAIL", v1="FAIL", path="live/records/"+"1"*64+"/version")
    def read(settings, name, expected=None):
        if name=="live/index.json":
            return dict(reports=[formal], runs=[batch])
        if name.startswith("results/"):
            return dict(report_sha256=common["sha"], official=dict(result=dict(
                screening_status="PASS", cagr=.1, mdd=.2)))
        return dict(screening_status="FAIL", cagr=.1, mdd=.2)
    monkeypatch.setattr(archive_lookup, "read_archive", read)
    result = service.lookup_candidate(common["sha"])
    assert result["stage_status"]["status"]=="audit_hold"
    assert result["other_runs"][0]["stage_status"]["v1"] is None
    assert service.lookup_candidate("r01_case")["result_tier"]=="batch"
    assert service.lookup_candidate("", status_filter="v1_fail")["match_status"]=="not_found"
    monkeypatch.setattr(service.catalog,"lookup", lambda query,*rest:query)
    assert service.lookup_candidate("catalog: ABC")=="ABC"
