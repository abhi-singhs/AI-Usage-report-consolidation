"""Shared test fixtures."""

from __future__ import annotations

import pytest

from app import enterprise_teams as eteams
from app import identity as ident
from app import logging_setup as ls
from app import roster as roster_mod


@pytest.fixture(autouse=True)
def isolated_logs(monkeypatch, tmp_path):
    """Keep every test's log output inside its own tmp directory."""
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    ls.reset_logging()
    ls.configure_logging(force=True)
    yield tmp_path / "logs"
    ls.reset_logging()


@pytest.fixture(autouse=True)
def isolated_identity_dir(monkeypatch, tmp_path):
    """Keep every snapshot a test writes inside its own tmp directory.

    The identity ledger, the seat snapshot and the enterprise team list all persist under
    ``out/identity`` by default. The team list is read back on the next run, so leaving it
    in the repo would make one test's write decide another test's behaviour.
    """
    target = tmp_path / "identity"
    for module in (ident, roster_mod, eteams):
        monkeypatch.setattr(module, "IDENTITY_DIR", target, raising=False)
    return target
