"""Detailed step logging: file output, redaction, per-job routing and the API."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from app import logging_setup as ls


@pytest.fixture
def logs(monkeypatch, tmp_path):
    """Point every log destination at a temp directory and start clean."""
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LOG_FILE", "app.log")
    monkeypatch.delenv("LOG_JSON", raising=False)
    monkeypatch.delenv("LOG_ENABLED", raising=False)
    ls.reset_logging()
    ls.configure_logging(force=True)
    yield tmp_path
    ls.reset_logging()


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


# -- file output -----------------------------------------------------------


def test_steps_are_written_to_the_log_file(logs):
    log = ls.get_logger("app.test")
    log.info("export created", step="create_export", report_id="abc", rows=3)

    text = read(logs / "app.log")
    assert "export created" in text
    assert "report_id=abc" in text
    assert "rows=3" in text
    assert "INFO" in text


def test_timed_step_logs_start_finish_and_duration(logs):
    log = ls.get_logger("app.test")
    with log.timed("fetch_export", label="2026-07-01") as done:
        done["rows"] = 7

    lines = read(logs / "app.log").splitlines()
    assert any("fetch_export started" in line and "label=2026-07-01" in line for line in lines)
    finished = [line for line in lines if "fetch_export finished" in line]
    assert finished and "rows=7" in finished[0] and "ms=" in finished[0]


def test_timed_step_logs_the_failure_and_reraises(logs):
    log = ls.get_logger("app.test")
    with pytest.raises(ValueError):
        with log.timed("risky"):
            raise ValueError("boom")

    text = read(logs / "app.log")
    assert "risky failed" in text
    assert "error=ValueError: boom" in text


def test_levels_below_the_threshold_are_dropped(monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    ls.reset_logging()
    ls.configure_logging(force=True)
    try:
        log = ls.get_logger("app.test")
        log.info("quiet step")
        log.warning("loud step")
        text = read(tmp_path / "app.log")
        assert "loud step" in text
        assert "quiet step" not in text
    finally:
        ls.reset_logging()


def test_logging_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_ENABLED", "false")
    ls.reset_logging()
    assert ls.configure_logging(force=True) is None
    try:
        ls.get_logger("app.test").error("should not be written")
        assert not (tmp_path / "app.log").exists()
    finally:
        ls.reset_logging()


def test_json_format_emits_one_object_per_line(monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LOG_JSON", "true")
    ls.reset_logging()
    ls.configure_logging(force=True)
    try:
        ls.get_logger("app.test").info("downloaded", step="download", rows=2)
        entry = json.loads(read(tmp_path / "app.log").splitlines()[0])
        assert entry["message"].startswith("downloaded")
        assert entry["step"] == "download"
        assert entry["fields"]["rows"] == 2
        assert entry["level"] == "INFO"
    finally:
        ls.reset_logging()


# -- redaction -------------------------------------------------------------


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_abcdefghijklmnopqrstuvwxyz012345",
        "github_pat_11ABCDEFG0abcdefghijklmnop",
        "Bearer sk-verysecrettokenvalue",
    ],
)
def test_tokens_never_reach_the_log_file(logs, secret):
    ls.get_logger("app.test").info("authenticating", header=secret)
    text = read(logs / "app.log")
    assert secret not in text
    assert "***" in text


def test_presigned_download_signatures_are_scrubbed(logs):
    url = "https://blob.example/artifact/1?X-Amz-Signature=deadbeefcafe&x-amz-credential=AKIA123"
    ls.get_logger("app.test").info("artifact downloaded", url=url)
    text = read(logs / "app.log")
    assert "deadbeefcafe" not in text
    assert "AKIA123" not in text
    assert "blob.example/artifact/1" in text


def test_a_long_field_is_redacted_before_it_is_truncated(logs):
    """Truncation must not cut a secret into a shape the filter no longer matches."""
    padding = "x" * 290
    ls.get_logger("app.test").error("http request failed", body=f"{padding} ghp_abcdefghijklmnopqrstuvwxyz012345")
    text = read(logs / "app.log")
    assert "ghp_" not in text


def test_reopening_a_job_log_appends_rather_than_truncating(logs):
    log = ls.get_logger("app.test")
    with ls.job_logging("job-twice"):
        log.info("first pass")
    with ls.job_logging("job-twice"):
        log.info("second pass")

    text = read(logs / "jobs" / "job-twice.log")
    assert "first pass" in text and "second pass" in text


def test_redact_leaves_ordinary_text_alone():
    assert ls.redact("2026-07-01: 12 rows for octocat") == "2026-07-01: 12 rows for octocat"


# -- per-job routing -------------------------------------------------------


def test_job_steps_land_in_a_dedicated_file(logs):
    log = ls.get_logger("app.test")
    with ls.job_logging("job-a") as path:
        assert path == logs / "jobs" / "job-a.log"
        log.info("inside the job", step="day", date="2026-07-01")
    log.info("outside the job", step="idle")

    job_text = read(logs / "jobs" / "job-a.log")
    assert "inside the job" in job_text
    assert "job=job-a" in job_text
    assert "outside the job" not in job_text

    # The shared log keeps everything.
    shared = read(logs / "app.log")
    assert "inside the job" in shared and "outside the job" in shared


def test_two_jobs_do_not_share_a_log_file(logs):
    log = ls.get_logger("app.test")
    with ls.job_logging("job-a"):
        log.info("first job step")
    with ls.job_logging("job-b"):
        log.info("second job step")

    assert "second job step" not in read(logs / "jobs" / "job-a.log")
    assert "first job step" not in read(logs / "jobs" / "job-b.log")


def test_job_binding_is_restored_after_the_block(logs):
    assert ls.current_job_id() is None
    with ls.job_logging("job-a"):
        assert ls.current_job_id() == "job-a"
    assert ls.current_job_id() is None


async def test_job_binding_reaches_spawned_tasks(logs):
    import asyncio

    log = ls.get_logger("app.test")

    async def worker(day: str) -> None:
        log.info("day export done", step="day", date=day)

    with ls.job_logging("job-async"):
        await asyncio.gather(worker("2026-07-01"), worker("2026-07-02"))

    text = read(logs / "jobs" / "job-async.log")
    assert "date=2026-07-01" in text
    assert "date=2026-07-02" in text


def test_read_job_log_can_tail(logs):
    log = ls.get_logger("app.test")
    with ls.job_logging("job-tail"):
        for index in range(10):
            log.info("step", index=index)

    assert len(ls.read_job_log("job-tail", limit=3).splitlines()) == 3
    assert ls.read_job_log("missing-job") == ""


def test_a_job_id_cannot_escape_the_log_directory(logs):
    assert ls.job_log_path("../../etc/passwd").parent == logs / "jobs"


def test_log_files_lists_what_is_on_disk(logs):
    log = ls.get_logger("app.test")
    log.info("shared step")
    with ls.job_logging("job-listed"):
        log.info("job step")

    names = {item["name"] for item in ls.log_files()}
    assert "app.log" in names
    assert str(Path("jobs") / "job-listed.log") in names


# -- module wiring ---------------------------------------------------------


def test_every_pipeline_module_logs_to_the_app_logger():
    from app import aggregate, cli, engine, github_client, jobs, main, ratelimit, reports, roster

    for module in (aggregate, cli, engine, github_client, jobs, main, ratelimit, reports, roster):
        assert isinstance(module.log, ls.StepLogger), module.__name__
        assert module.log.logger.name.startswith("app.")


def test_field_named_step_does_not_clash_with_the_message(logs):
    """Event payloads carry keys like ``message``; they must not break logging."""
    ls.get_logger("app.test").debug("event", step="event:phase", message="Aggregating", total=3)
    text = read(logs / "app.log")
    assert "message=Aggregating" in text
    assert "total=3" in text


def test_logger_name_is_namespaced_under_app(logs):
    log = ls.get_logger("app.reports")
    assert log.logger.name == "app.reports"
    assert logging.getLogger("app").level == logging.DEBUG


# -- regressions -----------------------------------------------------------


SIGNED_URL = (
    "https://blob.example/artifact/9?X-Amz-Credential=AKIAREAL%2F20260730"
    "&X-Amz-Signature=1f2e3d4c5b6a7988"
)


def test_traceback_text_is_redacted(logs):
    """A traceback is rendered after the filters run, so the formatter must scrub it."""
    log = ls.get_logger("app.test")
    try:
        raise RuntimeError(f"HTTP 403 for {SIGNED_URL}")
    except RuntimeError as exc:
        log.exception("job raised", error=str(exc))

    text = read(logs / "app.log")
    assert "Traceback (most recent call last)" in text
    assert "1f2e3d4c5b6a7988" not in text
    assert "AKIAREAL" not in text


def test_traceback_text_is_redacted_in_json_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LOG_JSON", "true")
    ls.reset_logging()
    ls.configure_logging(force=True)
    try:
        try:
            raise RuntimeError(f"HTTP 403 for {SIGNED_URL}")
        except RuntimeError:
            ls.get_logger("app.test").exception("job raised")
        entry = json.loads(read(tmp_path / "app.log").splitlines()[0])
        assert "Traceback" in entry["exception"]
        assert "1f2e3d4c5b6a7988" not in entry["exception"]
    finally:
        ls.reset_logging()


def test_a_traceback_in_a_job_log_is_redacted_too(logs):
    log = ls.get_logger("app.test")
    with ls.job_logging("job-trace"):
        try:
            raise RuntimeError(f"Download failed for {SIGNED_URL}")
        except RuntimeError:
            log.exception("job raised")

    assert "1f2e3d4c5b6a7988" not in read(logs / "jobs" / "job-trace.log")


def test_disabled_logging_creates_no_job_file(monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_ENABLED", "false")
    ls.reset_logging()
    ls.configure_logging(force=True)
    try:
        with ls.job_logging("job-off") as path:
            assert path is None
            ls.get_logger("app.test").info("nothing to see")
        assert not (tmp_path / "jobs").exists()
    finally:
        ls.reset_logging()


def test_old_job_logs_are_pruned(logs):
    log = ls.get_logger("app.test")
    for index in range(6):
        with ls.job_logging(f"job-{index}"):
            log.info("step", index=index)
    ls.prune_job_logs(keep=3)

    remaining = sorted(p.name for p in (logs / "jobs").glob("*.log"))
    assert remaining == ["job-3.log", "job-4.log", "job-5.log"]


def test_pruning_never_deletes_a_running_job(logs):
    log = ls.get_logger("app.test")
    for index in range(3):
        with ls.job_logging(f"done-{index}"):
            log.info("finished step")

    with ls.job_logging("live"):
        log.info("live step")
        ls.prune_job_logs(keep=1)
        assert (logs / "jobs" / "live.log").exists()
    assert "live step" in read(logs / "jobs" / "live.log")


def test_tailing_a_large_job_log_reads_only_the_end(logs, monkeypatch):
    log = ls.get_logger("app.test")
    with ls.job_logging("job-big"):
        for index in range(500):
            log.info("step", index=index, padding="y" * 200)

    path = logs / "jobs" / "job-big.log"
    total = path.stat().st_size
    read_bytes = []

    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        if self == path:
            real_read = handle.read

            def read(*a, **kw):
                blob = real_read(*a, **kw)
                read_bytes.append(len(blob))
                return blob

            handle.read = read
        return handle

    monkeypatch.setattr(Path, "open", counting_open)
    tail = ls.read_job_log("job-big", limit=5)

    assert len(tail.splitlines()) == 5
    assert "index=499" in tail
    assert "index=1 " not in tail
    # The whole file was never pulled into memory.
    assert sum(read_bytes) < total / 2, f"read {sum(read_bytes)} of {total} bytes"


def test_tailing_delivers_the_requested_number_of_long_lines(logs):
    """Records wider than the per-line byte budget must not silently under-deliver."""
    log = ls.get_logger("app.test")
    with ls.job_logging("job-wide"):
        for index in range(300):
            log.error(
                "http request failed",
                index=index,
                url="https://api.github.com/enterprises/acme/settings/billing/reports",
                body="z" * 290,
                detail="w" * 290,
            )

    for limit in (10, 20, 50):
        assert len(ls.read_job_log("job-wide", limit=limit).splitlines()) == limit


def test_pruning_matches_open_files_through_a_denormalised_log_dir(monkeypatch, tmp_path):
    """``LOG_DIR=../elsewhere`` must not make the guard miss a running job."""
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "sub" / ".." / "elsewhere"))
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    ls.reset_logging()
    ls.configure_logging(force=True)
    try:
        log = ls.get_logger("app.test")
        for index in range(3):
            with ls.job_logging(f"old-{index}"):
                log.info("finished step")

        with ls.job_logging("running") as path:
            log.info("live step")
            ls.prune_job_logs(keep=1)
            assert path is not None and path.exists()
            assert "live step" in ls.read_job_log("running")
    finally:
        ls.reset_logging()


def test_an_explicit_log_file_keeps_its_name(tmp_path):
    ls.reset_logging()
    try:
        # No extension: still a file, not a directory to put app.log in.
        target = ls.configure_logging(force=True, path=str(tmp_path / "ai-credits"))
        assert target == tmp_path / "ai-credits"
        ls.get_logger("app.test").info("step")
        assert (tmp_path / "ai-credits").is_file()
    finally:
        ls.reset_logging()


def test_a_relative_log_file_resolves_from_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ls.reset_logging()
    try:
        target = ls.configure_logging(force=True, path="nested/run.log")
        assert target == tmp_path / "nested" / "run.log"
        ls.get_logger("app.test").info("step")
        assert (tmp_path / "nested" / "run.log").exists()
    finally:
        ls.reset_logging()
