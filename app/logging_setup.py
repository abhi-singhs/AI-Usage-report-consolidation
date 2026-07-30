"""Structured step logging to a rotating log file.

Every meaningful step of a run - each HTTP call, export create/poll/download,
cache hit, rate limit pause, roster source, aggregation and job transition -
is written here with a timestamp, a duration where one applies, and structured
``key=value`` fields.

Two destinations:

``out/logs/app.log``
    Everything from every run in this process, rotated by size.
``out/logs/jobs/<job_id>.log``
    Just the steps of one job. Records are routed by a :mod:`contextvars`
    binding, so any coroutine spawned inside :func:`job_logging` lands in the
    right file without having to thread a job id through every call.

Nothing here ever writes a credential: :class:`RedactionFilter` scrubs tokens
and pre-signed URL signatures out of every record before it reaches a handler.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

from .config import LOGS_DIR, ROOT

LOGGER_ROOT = "app"
JOB_LOGGER_ROOT = "app.job"

DEFAULT_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)-16s %(job)s%(message)s"
DEFAULT_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Bound for the duration of one job so records can be routed to its own file.
_current_job: ContextVar[str | None] = ContextVar("current_job", default=None)

_configured = False
_job_handlers: dict[str, logging.Handler] = {}

# Explicit overrides (from CLI flags) that win over the environment without
# mutating ``os.environ`` for the rest of the process.
_overrides: dict[str, str] = {}


# --------------------------------------------------------------------------
# env helpers
# --------------------------------------------------------------------------


def _env(name: str, default: str = "") -> str:
    value = _overrides.get(name, os.environ.get(name))
    return default if value is None or value.strip() == "" else value.strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    return default if not raw else raw.lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _level(name: str, default: int) -> int:
    raw = _env(name).upper()
    if not raw:
        return default
    resolved = logging.getLevelName(raw)
    return resolved if isinstance(resolved, int) else default


def log_dir() -> Path:
    """Directory holding the log files (``LOG_DIR`` overrides ``out/logs``).

    Always normalised: ``logging.FileHandler`` stores ``os.path.abspath`` of the
    path it was given, and the prune guard compares those strings, so a
    ``LOG_DIR`` carrying ``..`` must not produce two spellings of one file.
    """
    raw = _env("LOG_DIR")
    if not raw:
        return LOGS_DIR
    path = Path(raw).expanduser()
    return (path if path.is_absolute() else (ROOT / path)).resolve()


def log_path() -> Path:
    return log_dir() / (_env("LOG_FILE") or "app.log")


def job_log_dir() -> Path:
    return log_dir() / "jobs"


def job_log_path(job_id: str) -> Path:
    return job_log_dir() / f"{_safe(job_id)}.log"


def _safe(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))[:64] or "job"


# --------------------------------------------------------------------------
# redaction
# --------------------------------------------------------------------------

# GitHub token shapes, Authorization headers, and the signature/credential
# query parameters that make a report download URL replayable.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,})"), "***"),
    (re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})"), "***"),
    (re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9._\-]{8,})"), r"\1 ***"),
    (
        re.compile(
            r"(?i)([?&](?:x-amz-signature|x-amz-security-token|x-amz-credential"
            r"|signature|sig|token|access_token|awsaccesskeyid)=)[^&\s]+"
        ),
        r"\1***",
    ),
    (re.compile(r"(?i)(\"?(?:authorization|token|password|secret)\"?\s*[:=]\s*\"?)[^\s,\"}&]+"), r"\1***"),
)


def redact(text: str) -> str:
    """Return ``text`` with anything credential-shaped replaced by ``***``."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactionFilter(logging.Filter):
    """Scrub secrets from the message and its arguments before formatting."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._clean(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(self._clean(a) for a in record.args)
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            record.fields = {k: self._clean(v) for k, v in fields.items()}
        return True

    @staticmethod
    def _clean(value: Any) -> Any:
        return redact(value) if isinstance(value, str) else value


class ContextFilter(logging.Filter):
    """Stamp every record with the job it belongs to."""

    def filter(self, record: logging.LogRecord) -> bool:
        job_id = getattr(record, "job_id", None) or _current_job.get()
        record.job_id = job_id
        record.job = f"job={job_id} " if job_id else ""
        return True


# --------------------------------------------------------------------------
# formatting
# --------------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for shipping into a log collector."""

    def formatException(self, exc_info: Any) -> str:
        return redact(super().formatException(exc_info))

    def formatStack(self, stack_info: str) -> str:
        return redact(super().formatStack(stack_info))

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
            + f".{int(record.msecs):03d}",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        job_id = getattr(record, "job_id", None)
        if job_id:
            payload["job_id"] = job_id
        step = getattr(record, "step", None)
        if step:
            payload["step"] = step
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict) and fields:
            payload["fields"] = {k: _jsonable(v) for k, v in fields.items()}
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class TextFormatter(logging.Formatter):
    """The default line format, with tracebacks scrubbed.

    Tracebacks are rendered at format time, *after* every filter has run, so
    redacting them has to happen here rather than in :class:`RedactionFilter`.
    An exception message routinely carries the URL that failed, and a report
    artifact URL is pre-signed.
    """

    def formatException(self, exc_info: Any) -> str:
        return redact(super().formatException(exc_info))

    def formatStack(self, stack_info: str) -> str:
        return redact(super().formatStack(stack_info))


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _formatter() -> logging.Formatter:
    if _env_bool("LOG_JSON", False):
        return JsonFormatter()
    return TextFormatter(DEFAULT_FORMAT, datefmt=DEFAULT_DATE_FORMAT)


def _prepare(handler: logging.Handler) -> logging.Handler:
    """Give a handler the context and redaction filters, plus the formatter.

    Filters live on handlers rather than on the ``app`` logger because a filter
    attached to a logger is not applied to records that merely *propagate*
    through it from a child logger such as ``app.engine``.
    """
    handler.addFilter(ContextFilter())
    handler.addFilter(RedactionFilter())
    handler.setFormatter(_formatter())
    return handler


# --------------------------------------------------------------------------
# per-job routing
# --------------------------------------------------------------------------


class JobFileRouter(logging.Handler):
    """Fan a record out to the log file of the job it was emitted under."""

    def emit(self, record: logging.LogRecord) -> None:
        job_id = getattr(record, "job_id", None)
        if not job_id:
            return
        handler = _job_handlers.get(job_id)
        if handler is None or record.levelno < handler.level:
            return
        try:
            handler.handle(record)
        except Exception:  # a broken job file must not break the run
            self.handleError(record)


def open_job_log(job_id: str) -> Path | None:
    """Start a dedicated log file for ``job_id``. Returns its path."""
    if not _env_bool("LOG_ENABLED", True) or not _env_bool("LOG_JOB_FILES", True):
        return None
    configure_logging()
    existing = _job_handlers.get(job_id)
    if existing is not None:
        return Path(getattr(existing, "baseFilename", job_log_path(job_id)))

    path = job_log_path(job_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path,
            maxBytes=_env_int("LOG_MAX_BYTES", 5_000_000),
            backupCount=_env_int("LOG_JOB_BACKUP_COUNT", 1),
            encoding="utf-8",
            delay=True,
        )
    except OSError:
        return None
    handler.setLevel(_level("LOG_FILE_LEVEL", logging.DEBUG))
    _prepare(handler)
    _job_handlers[job_id] = handler
    prune_job_logs()
    return path


def prune_job_logs(keep: int | None = None) -> int:
    """Delete the oldest job logs, keeping the newest ``keep`` runs.

    One file per job would otherwise accumulate forever, since the job store
    only bounds what it holds in memory. ``keep <= 0`` disables pruning.
    """
    keep = _env_int("LOG_JOB_KEEP", 50) if keep is None else keep
    directory = job_log_dir()
    if keep <= 0 or not directory.exists():
        return 0

    open_files = {
        os.path.abspath(getattr(handler, "baseFilename", ""))
        for handler in _job_handlers.values()
    }
    candidates: list[tuple[float, Path]] = []
    for path in directory.glob("*.log"):
        if os.path.abspath(path) in open_files:
            continue
        try:
            candidates.append((path.stat().st_mtime, path))
        except OSError:
            continue

    removed = 0
    candidates.sort(reverse=True)
    for _, path in candidates[max(0, keep - len(open_files)) :]:
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
        for backup in directory.glob(f"{path.name}.*"):
            try:
                backup.unlink()
            except OSError:
                pass
    return removed


def close_job_log(job_id: str) -> None:
    handler = _job_handlers.pop(job_id, None)
    if handler is not None:
        try:
            handler.close()
        except OSError:
            pass


@contextmanager
def job_logging(job_id: str) -> Iterator[Path | None]:
    """Bind ``job_id`` to this context so every step lands in its log file."""
    path = open_job_log(job_id)
    token = _current_job.set(job_id)
    try:
        yield path
    finally:
        _current_job.reset(token)
        # Nothing more can be routed here, so do not hold the file open.
        close_job_log(job_id)


def current_job_id() -> str | None:
    return _current_job.get()


def read_job_log(job_id: str, *, limit: int | None = None) -> str:
    """Read back a job's log file, optionally only the last ``limit`` lines."""
    path = job_log_path(job_id)
    if not path.exists():
        return ""
    if limit is None or limit <= 0:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    # Tail from the end rather than loading a job log that may be megabytes.
    # The window grows until it actually holds ``limit`` whole lines, because a
    # fixed bytes-per-line guess silently under-delivers on long error records.
    window = max(8192, limit * 512)
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            while True:
                offset = max(0, size - window)
                # Read one byte early to see whether the window opens on a
                # line boundary; if it does not, the first line is a fragment.
                handle.seek(max(0, offset - 1))
                blob = handle.read()
                fragment = False
                if offset > 0:
                    fragment = blob[:1] != b"\n"
                    blob = blob[1:]
                lines = blob.decode("utf-8", errors="replace").splitlines()
                if fragment and lines:
                    lines = lines[1:]
                if len(lines) >= limit or offset == 0:
                    return "\n".join(lines[-limit:])
                window *= 2
    except OSError:
        return ""


def log_files() -> list[dict[str, Any]]:
    """Describe the log files on disk, newest first."""
    directory = log_dir()
    if not directory.exists():
        return []
    found: list[dict[str, Any]] = []
    for path in sorted(directory.rglob("*.log*")):
        try:
            stat = path.stat()
        except OSError:
            continue
        found.append(
            {
                "name": str(path.relative_to(directory)),
                "path": str(path),
                "bytes": stat.st_size,
                "modified": stat.st_mtime,
            }
        )
    found.sort(key=lambda item: item["modified"], reverse=True)
    return found


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def configure_logging(
    *,
    force: bool = False,
    level: str | None = None,
    path: str | None = None,
    enabled: bool | None = None,
) -> Path | None:
    """Install the file (and optional console) handlers. Idempotent.

    ``LOG_ENABLED=false`` turns file logging off entirely; ``LOG_LEVEL``,
    ``LOG_FILE_LEVEL``, ``LOG_CONSOLE``, ``LOG_CONSOLE_LEVEL``, ``LOG_DIR``,
    ``LOG_FILE``, ``LOG_MAX_BYTES``, ``LOG_BACKUP_COUNT`` and ``LOG_JSON``
    tune the rest. The keyword arguments are explicit overrides for callers
    such as the CLI, and last until :func:`reset_logging`.
    """
    global _configured

    if level:
        _overrides["LOG_LEVEL"] = level
    if enabled is not None:
        _overrides["LOG_ENABLED"] = "true" if enabled else "false"
    if path:
        # An explicit --log-file is always a file path, and a relative one is
        # relative to where the user ran the command, not to the repo.
        target = Path(path).expanduser()
        if not target.is_absolute():
            target = Path.cwd() / target
        _overrides["LOG_DIR"] = str(target.parent)
        _overrides["LOG_FILE"] = target.name

    if _configured and not force:
        return log_path() if _env_bool("LOG_ENABLED", True) else None

    logger = logging.getLogger(LOGGER_ROOT)
    logger.setLevel(_level("LOG_LEVEL", logging.INFO))
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        if isinstance(handler, (logging.FileHandler, JobFileRouter)):
            try:
                handler.close()
            except OSError:
                pass

    _configured = True

    if not _env_bool("LOG_ENABLED", True):
        logger.addHandler(logging.NullHandler())
        return None

    target_path = log_path()
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            target_path,
            maxBytes=_env_int("LOG_MAX_BYTES", 5_000_000),
            backupCount=_env_int("LOG_BACKUP_COUNT", 5),
            encoding="utf-8",
            delay=True,
        )
    except OSError:
        logger.addHandler(logging.NullHandler())
        return None

    file_handler.setLevel(_level("LOG_FILE_LEVEL", logging.DEBUG))
    logger.addHandler(_prepare(file_handler))

    router = JobFileRouter()
    router.setLevel(logging.DEBUG)
    logger.addHandler(_prepare(router))

    if _env_bool("LOG_CONSOLE", False):
        console = logging.StreamHandler()
        console.setLevel(_level("LOG_CONSOLE_LEVEL", logging.WARNING))
        logger.addHandler(_prepare(console))

    return target_path


def reset_logging() -> None:
    """Tear everything down (used by tests to re-read the environment)."""
    global _configured
    for job_id in list(_job_handlers):
        close_job_log(job_id)
    _overrides.clear()
    logger = logging.getLogger(LOGGER_ROOT)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except (OSError, ValueError):
            pass
    for log_filter in list(logger.filters):
        logger.removeFilter(log_filter)
    _configured = False


# --------------------------------------------------------------------------
# the logger callers use
# --------------------------------------------------------------------------


def _render(message: str, fields: dict[str, Any]) -> str:
    if not fields:
        return message
    rendered = " ".join(f"{k}={_short(v)}" for k, v in fields.items() if v is not None)
    return f"{message} | {rendered}" if rendered else message


def _short(value: Any) -> str:
    # Redact before truncating: a secret cut in half would no longer match the
    # patterns the handler filter applies later.
    text = redact(str(value))
    if len(text) > 300:
        text = text[:300] + "..."
    return text.replace("\n", " ")


class StepLogger:
    """Thin wrapper that adds ``key=value`` fields and step timing."""

    __slots__ = ("_logger",)

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger

    @property
    def logger(self) -> logging.Logger:
        return self._logger

    def _emit(self, level: int, message: str, fields: dict[str, Any], **kwargs: Any) -> None:
        if not self._logger.isEnabledFor(level):
            return
        step = fields.pop("step", None)
        extra = {"fields": dict(fields)}
        if step:
            extra["step"] = step
        self._logger.log(level, _render(message, fields), extra=extra, **kwargs)

    def debug(self, message: str, /, **fields: Any) -> None:
        self._emit(logging.DEBUG, message, fields)

    def info(self, message: str, /, **fields: Any) -> None:
        self._emit(logging.INFO, message, fields)

    def warning(self, message: str, /, **fields: Any) -> None:
        self._emit(logging.WARNING, message, fields)

    def error(self, message: str, /, **fields: Any) -> None:
        self._emit(logging.ERROR, message, fields)

    def exception(self, message: str, /, **fields: Any) -> None:
        self._emit(logging.ERROR, message, fields, exc_info=True)

    def step(self, name: str, message: str = "", /, **fields: Any) -> None:
        """Log a named step at INFO."""
        self._emit(logging.INFO, message or name, {"step": name, **fields})

    @contextmanager
    def timed(
        self, name: str, level: int = logging.INFO, /, **fields: Any
    ) -> Iterator[dict[str, Any]]:
        """Log ``name`` starting and finishing, with the elapsed milliseconds.

        The yielded dict is merged into the finish record, so a step can report
        what it found::

            with log.timed("fetch_export", label=label) as done:
                ...
                done["rows"] = len(rows)
        """
        started = time.perf_counter()
        self._emit(level, f"{name} started", {"step": name, **fields})
        extra: dict[str, Any] = {}
        try:
            yield extra
        except BaseException as exc:
            self._emit(
                logging.ERROR,
                f"{name} failed",
                {
                    "step": name,
                    **fields,
                    **extra,
                    "error": f"{type(exc).__name__}: {exc}",
                    "ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            raise
        else:
            self._emit(
                level,
                f"{name} finished",
                {
                    "step": name,
                    **fields,
                    **extra,
                    "ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )


def get_logger(name: str) -> StepLogger:
    """Get the step logger for a module (``app.engine``, ``app.reports``, ...)."""
    configure_logging()
    short = name.rsplit(".", 1)[-1]
    return StepLogger(logging.getLogger(f"{LOGGER_ROOT}.{short}"))


__all__ = [
    "StepLogger",
    "close_job_log",
    "configure_logging",
    "current_job_id",
    "get_logger",
    "job_log_path",
    "job_logging",
    "log_files",
    "log_path",
    "prune_job_logs",
    "read_job_log",
    "redact",
    "reset_logging",
]
