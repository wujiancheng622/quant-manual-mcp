"""Archive references stay confined to the fixed WSL checkout."""
import os
from dataclasses import replace

import pytest

from manual_mcp import paths
from manual_mcp.evidence import validate_references


@pytest.mark.skipif(os.name != "nt", reason="Windows host path routing")
def test_archive_aliases_and_boundaries(settings, tmp_path, monkeypatch):
    root = tmp_path / "archive"
    root.mkdir()
    index = root / "index.csv"
    index.write_text("sha256,title", encoding="utf-8")
    monkeypatch.setattr(paths, "ARCHIVE_WINDOWS", root)
    for original in [paths.ARCHIVE_LINUX, "D:/src/quant-report-archive"]:
        with pytest.raises(paths.ContractError):
            validate_references(settings, [original + "/index.csv"])
        scoped = replace(settings, reference_roots=(root,))
        assert validate_references(scoped, [original + "/index.csv"]) == [str(index)]
        for suffix in ["/../other.csv", "/.git/config", "/runtime/report.md", "/.env"]:
            with pytest.raises(paths.ContractError):
                validate_references(scoped, [original + suffix])


@pytest.mark.skipif(os.name != "nt", reason="Windows host path routing")
def test_unc_permission_is_limited_to_archive_reads():
    with pytest.raises(paths.ContractError):
        paths.checked(paths.ARCHIVE_WINDOWS / "index.csv", writable_file=True, archive_read=True)
    with pytest.raises(paths.ContractError):
        paths.checked(paths.ARCHIVE_WINDOWS.parent / "other" / "index.csv", archive_read=True)
