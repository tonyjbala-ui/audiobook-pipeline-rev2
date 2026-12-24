"""#143: tests must never default DATABASE_URL to a Postgres on port 5432."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.db_url import (
    UNSET_REASON,
    configured_database_url,
    require_test_database_url,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DSN_RE = re.compile(
    r"postgres(?:ql)?://[^\"'\s]*(?::5432\b|/audiobook_test\b)"
)


def test_database_url_returns_none_when_unset_or_blank(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert configured_database_url() is None

    for blank in ("", "   ", "\t\n"):
        monkeypatch.setenv("DATABASE_URL", blank)
        assert configured_database_url() is None


def test_database_url_returns_stripped_explicit_value(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "  postgresql://u:p@127.0.0.1:55432/iso  ")
    assert configured_database_url() == "postgresql://u:p@127.0.0.1:55432/iso"
    assert require_test_database_url() == "postgresql://u:p@127.0.0.1:55432/iso"


def test_require_test_database_url_skips_when_unset(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(pytest.skip.Exception, match=re.escape(UNSET_REASON)):
        require_test_database_url()


def test_db_suites_skip_without_connecting_when_database_url_unset():
    """With DATABASE_URL unset, non-DB tests pass and DB fixtures never connect."""
    pytest.importorskip("psycopg", reason="coordinator test deps not installed")
    pytest.importorskip("psycopg_pool", reason="coordinator test deps not installed")
    pytest.importorskip("fastapi.testclient", reason="coordinator test deps not installed")
    pytest.importorskip("jsonschema", reason="coordinator test deps not installed")
    script = """
import psycopg, psycopg_pool, pytest

class ForbiddenConnect(BaseException):
    pass

def _forbid(*args, **kwargs):
    raise ForbiddenConnect(f"Postgres connection attempted with DATABASE_URL unset: {args!r}")

psycopg.connect = _forbid
psycopg_pool.ConnectionPool = _forbid

raise SystemExit(pytest.main([
    "-q",
    "-rs",
    "coordinator/tests/test_rules.py",
    "coordinator/tests/test_api.py::test_health_is_open",
    "coordinator/tests/test_uploads_106.py::test_operator_upload_is_attributed",
    "coordinator/tests/test_storage_presign.py::test_presign_get_url_for_submission_prefix",
    "tests/test_e2e.py::test_e2e_prep_job",
]))
"""
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "failed" not in proc.stdout, proc.stdout
    assert "4 skipped" in proc.stdout, proc.stdout
    assert "refusing to default to Postgres on 5432" in proc.stdout, proc.stdout
    assert "Postgres connection attempted" not in proc.stdout + proc.stderr


def test_no_test_file_hardcodes_default_5432_or_audiobook_test_dsn():
    this_file = Path(__file__).resolve()
    skip_dirs = {".git", ".worktrees", ".venv", "venv", "node_modules"}
    test_files = [
        p
        for p in REPO_ROOT.glob("**/tests/**/*.py")
        if not skip_dirs.intersection(p.relative_to(REPO_ROOT).parts)
    ]
    offenders = []
    for path in sorted(set(test_files)):
        if path.resolve() == this_file:
            continue
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            if DEFAULT_DSN_RE.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "Test files must not hardcode a default Postgres DSN on :5432 or /audiobook_test:\n"
        + "\n".join(offenders)
    )
