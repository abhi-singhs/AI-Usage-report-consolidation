"""Headless CLI:

    python -m app.cli --enterprise ACME --start 2026-07-01 --end 2026-07-28
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import aggregate as agg
from .config import ConfigError, Settings, ensure_dirs, validate_range
from .engine import MODES, Cancelled, collect
from .github_client import GitHubError
from .logging_setup import configure_logging, get_logger
from .reports import ReportError

QUIET_EVENTS = {"poll"}

log = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Per-day GitHub Enterprise Cloud AI credit usage report.",
    )
    parser.add_argument("--enterprise", "-e", required=True, help="Enterprise slug")
    parser.add_argument("--start", "-s", required=True, help="Start date, YYYY-MM-DD")
    parser.add_argument("--end", help="End date, YYYY-MM-DD (defaults to today UTC)")
    parser.add_argument("--mode", choices=MODES, default="auto", help="Collection strategy")
    parser.add_argument("--concurrency", "-c", type=int, help="Max parallel daily exports")
    parser.add_argument("--group-by", "-g", default="", help="Comma-separated dimension columns")
    parser.add_argument("--filter", "-f", action="append", default=[], help="col=value (repeatable)")
    parser.add_argument("--format", choices=("table", "csv", "json"), default="table")
    parser.add_argument(
        "--users",
        action="store_true",
        help="Per-user view: every licence holder, including those with zero usage",
    )
    parser.add_argument(
        "--seat-status",
        default="",
        help="With --users, keep only these licence dispositions "
        "(active, pending_cancellation, revoked, inactive, none; comma-separated)",
    )
    parser.add_argument(
        "--user-status",
        default="",
        help="With --users, keep only these usage states (active, inactive; comma-separated)",
    )
    parser.add_argument(
        "--account-status",
        default="",
        help="With --users, keep only these account states "
        "(active, deprovisioned, unknown; comma-separated)",
    )
    parser.add_argument(
        "--no-roster",
        action="store_true",
        help="Skip the licence roster (usage-only, the old behaviour)",
    )
    parser.add_argument(
        "--no-enterprise-teams",
        action="store_true",
        help="Skip the enterprise team list, leaving team-granted licences unattributed",
    )
    parser.add_argument(
        "--refresh-enterprise-teams",
        action="store_true",
        help="Re-read the enterprise team list from the API instead of the local copy",
    )
    parser.add_argument("--out", "-o", help="Write output to this file instead of stdout")
    parser.add_argument("--raw", action="store_true", help="Emit raw rows instead of the rollup")
    parser.add_argument("--token", help="GitHub token (defaults to GITHUB_TOKEN / .env)")
    parser.add_argument("--api-url", help="API base URL (defaults to GITHUB_API_URL)")
    parser.add_argument("--no-reuse", action="store_true", help="Never reuse existing exports")
    parser.add_argument("--no-cache", action="store_true", help="Ignore the local cache")
    parser.add_argument("--send-email", action="store_true", help="Ask GitHub to email when ready")
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress progress output")
    parser.add_argument(
        "--log-file",
        help="Write the detailed step log here (defaults to out/logs/app.log)",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Verbosity of the log file (default INFO, file handler records DEBUG)",
    )
    parser.add_argument(
        "--no-log-file", action="store_true", help="Do not write a log file for this run"
    )
    return parser


def parse_filters(pairs: list[str]) -> dict[str, str]:
    filters: dict[str, str] = {}
    for pair in pairs:
        if "=" not in pair:
            raise ConfigError(f"--filter expects col=value, got {pair!r}")
        column, value = pair.split("=", 1)
        filters[column.strip()] = value.strip()
    return filters


def render_table(result: dict[str, Any]) -> str:
    group_by = result.get("group_by") or []
    rows = result.get("detail") if group_by else result.get("days")
    header = ["date", *group_by, "credits", "rows", "users"]
    table = [header]
    for row in rows or []:
        key = row.get("key") or {}
        table.append(
            [
                str(row.get("date", "")),
                *[str(key.get(g, "")) for g in group_by],
                f"{row.get('credits', 0):,.2f}",
                str(row.get("rows", 0)),
                str(row.get("unique_users", 0)),
            ]
        )

    totals = result.get("totals") or {}
    table.append(
        [
            "TOTAL",
            *["" for _ in group_by],
            f"{totals.get('credits', 0):,.2f}",
            str(totals.get("rows", 0)),
            str(totals.get("unique_users", 0)),
        ]
    )

    widths = [max(len(row[i]) for row in table) for i in range(len(header))]
    lines = []
    for index, row in enumerate(table):
        cells = [cell.ljust(widths[i]) if i < len(group_by) + 1 else cell.rjust(widths[i])
                 for i, cell in enumerate(row)]
        lines.append("  ".join(cells).rstrip())
        if index == 0 or index == len(table) - 2:
            lines.append("  ".join("-" * w for w in widths))
    return "\n".join(lines)


def _merge_warnings(*groups: Any) -> list[str]:
    """Combine warning lists in order, keeping the first occurrence of each."""
    merged: list[str] = []
    for group in groups:
        for warning in group or []:
            if warning not in merged:
                merged.append(warning)
    return merged


def render_users_table(result: dict[str, Any]) -> str:
    header = [
        "user", "login", "seat", "usage", "account", "revoked", "credits", "lic.days",
        "active days", "unlic.days", "org", "assigned by",
    ]
    table = [header]
    for user in result.get("users") or []:
        table.append(
            [
                str(user.get("display_name") or ""),
                str(user.get("login") or ""),
                str(user.get("seat_status") or ""),
                str(user.get("user_status") or ""),
                str(user.get("account_status") or ""),
                str(user.get("user_revoked_date") or ""),
                f"{user.get('credits', 0):,.2f}",
                str(user.get("licensed_days", 0)),
                str(user.get("active_days", 0)),
                str(user.get("unlicensed_active_days", 0) or ""),
                ", ".join(user.get("organizations") or []),
                str(user.get("assigned_by") or ""),
            ]
        )

    totals = result.get("totals") or {}
    table.append(
        [
            f"TOTAL ({totals.get('users', 0)} users)",
            "",
            "",
            f"{totals.get('licensed_inactive', 0)} idle",
            f"{totals.get('licensed_deprovisioned', 0)} deprov.",
            "",
            f"{totals.get('credits', 0):,.2f}",
            "",
            "",
            str(totals.get("users_active_beyond_licence", 0) or ""),
            "",
            "",
        ]
    )

    widths = [max(len(row[i]) for row in table) for i in range(len(header))]
    lines = []
    for index, row in enumerate(table):
        cells = [
            cell.ljust(widths[i]) if i in (0, 1, 2, 3, 4, 5, 10, 11) else cell.rjust(widths[i])
            for i, cell in enumerate(row)
        ]
        lines.append("  ".join(cells).rstrip())
        if index == 0 or index == len(table) - 2:
            lines.append("  ".join("-" * w for w in widths))
    return "\n".join(lines)


async def run(args: argparse.Namespace) -> int:
    ensure_dirs()
    log_target = configure_logging(
        force=True,
        level=args.log_level,
        path=args.log_file,
        enabled=False if args.no_log_file else None,
    )

    settings = Settings.from_env().merge(
        token=args.token,
        api_url=args.api_url,
        max_concurrency=args.concurrency,
        reuse_existing=False if args.no_reuse else None,
        cache_enabled=False if args.no_cache else None,
        send_email=True if args.send_email else None,
        enterprise_teams=False if args.no_enterprise_teams else None,
        enterprise_teams_refresh=True if args.refresh_enterprise_teams else None,
    )
    if not settings.token:
        log.error("no GitHub token configured", step="cli_start")
        print("error: no GitHub token. Set GITHUB_TOKEN, use .env, or pass --token.", file=sys.stderr)
        return 2

    start_d, end_d = validate_range(args.start, args.end)
    filters = parse_filters(args.filter)
    log.info(
        "cli run starting",
        step="cli_start",
        enterprise=args.enterprise,
        start=start_d.isoformat(),
        end=end_d.isoformat(),
        mode=args.mode,
        format=args.format,
        users=args.users,
        raw=args.raw,
        group_by=args.group_by or None,
        filters=",".join(f"{k}={v}" for k, v in filters.items()) or None,
        out=args.out,
        log_file=str(log_target) if log_target else "disabled",
    )
    if log_target and not args.quiet:
        print(f"logging to {log_target}", file=sys.stderr)
    started = time.perf_counter()

    def emit(kind: str, payload: dict[str, Any]) -> None:
        if args.quiet or kind in QUIET_EVENTS:
            return
        label = payload.get("label") or payload.get("date") or ""
        if kind == "phase" and payload.get("message"):
            print(f"[{payload.get('phase')}] {payload['message']}", file=sys.stderr)
        elif kind == "created":
            print(f"  queued export {payload.get('report_id')} for {label}", file=sys.stderr)
        elif kind == "reuse":
            print(f"  reusing export {payload.get('report_id')} for {label}", file=sys.stderr)
        elif kind == "cache_hit":
            print(f"  cache hit for {label} ({payload.get('rows')} rows)", file=sys.stderr)
        elif kind == "downloaded":
            print(f"  {label}: {payload.get('rows')} rows", file=sys.stderr)
        elif kind == "day_done":
            print(f"  {payload.get('date')}: {payload.get('rows')} rows "
                  f"({payload.get('completed')} done)", file=sys.stderr)
        elif kind == "day_error":
            print(f"  {payload.get('date')}: ERROR {payload.get('error')}", file=sys.stderr)
        elif kind == "fallback":
            print(f"  falling back to per-day: {payload.get('reason')}", file=sys.stderr)
        elif kind in ("rate_limit_pause", "retry"):
            print(f"  rate limit: waiting {payload.get('seconds')}s "
                  f"({payload.get('reason')})", file=sys.stderr)

    try:
        collected = await collect(
            settings,
            args.enterprise,
            start_d,
            end_d,
            mode=args.mode,
            emit=emit,
            include_roster=False if args.no_roster else None,
        )
    except Cancelled:
        log.warning("cli run cancelled", step="cli_done", status="cancelled")
        print("cancelled", file=sys.stderr)
        return 130
    except (ReportError, GitHubError, ConfigError) as exc:
        log.error("cli run failed", step="cli_done", status="failed", error=str(exc))
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for warning in collected.warnings:
        print(f"warning: {warning}", file=sys.stderr)

    group_by = [g.strip() for g in args.group_by.split(",") if g.strip()]
    fallback = start_d.isoformat() if start_d == end_d else None
    result = agg.aggregate(
        collected.rows,
        collected.schema,
        group_by=group_by,
        filters=filters,
        fallback_date=fallback,
    )
    result["mode_used"] = collected.mode_used
    result["warnings"] = collected.warnings
    result["enterprise"] = collected.enterprise
    result["start_date"] = collected.start_date
    result["end_date"] = collected.end_date

    if args.raw:
        rows = agg.apply_filters(collected.rows, filters)
        output = (
            json.dumps({"headers": collected.headers, "rows": rows}, indent=2, default=str)
            if args.format == "json"
            else agg.rows_to_csv(rows, collected.headers)
        )
    elif args.users:
        users = agg.user_report(
            collected.rows, collected.schema, collected.roster, filters=filters
        )
        for field, raw in (
            ("seat_status", args.seat_status),
            ("user_status", args.user_status),
            ("account_status", args.account_status),
        ):
            wanted = {s.strip() for s in raw.split(",") if s.strip()}
            if wanted:
                users["users"] = [u for u in users["users"] if u.get(field) in wanted]
        users["enterprise"] = collected.enterprise
        users["start_date"] = collected.start_date
        users["end_date"] = collected.end_date
        # Collection warnings and join warnings are different findings, so the run's
        # must be added to the report's rather than replace them.
        users["warnings"] = _merge_warnings(collected.warnings, users.get("warnings"))
        if args.format == "json":
            output = json.dumps(users, indent=2, default=str)
        elif args.format == "csv":
            output = agg.users_to_csv(users)
        else:
            output = render_users_table(users)
    elif args.format == "json":
        output = json.dumps(result, indent=2, default=str)
    elif args.format == "csv":
        output = agg.days_to_csv(result)
    else:
        output = render_table(result)

    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output)
        log.info("output written", step="cli_output", path=str(path), bytes=len(output))
        print(f"wrote {path} ({len(output)} bytes)", file=sys.stderr)
    else:
        log.debug("output written to stdout", step="cli_output", bytes=len(output))
        print(output)

    if not collected.rows:
        print("warning: no usage rows returned for this range", file=sys.stderr)
    log.info(
        "cli run finished",
        step="cli_done",
        status="ok",
        rows=len(collected.rows),
        mode_used=collected.mode_used,
        warnings=len(collected.warnings),
        seconds=round(time.perf_counter() - started, 2),
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(run(args))
    except ConfigError as exc:
        log.error("invalid configuration", step="cli_done", status="config_error", error=str(exc))
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        log.warning("interrupted by the user", step="cli_done", status="interrupted")
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
