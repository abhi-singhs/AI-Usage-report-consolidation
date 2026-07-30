"""Shared test fixtures."""

from __future__ import annotations

import pytest

from app import logging_setup as ls


@pytest.fixture(autouse=True)
def isolated_logs(monkeypatch, tmp_path):
    """Keep every test's log output inside its own tmp directory."""
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    ls.reset_logging()
    ls.configure_logging(force=True)
    yield tmp_path / "logs"
    ls.reset_logging()
