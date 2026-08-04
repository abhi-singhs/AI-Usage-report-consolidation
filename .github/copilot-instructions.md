# Copilot instructions

Community tool (not an official GitHub product) that pulls **AI credit usage** for a GitHub
Enterprise Cloud enterprise and joins it against a **Copilot licence roster**, so users who held a
seat but consumed nothing still appear. Python 3.10+, FastAPI + async `httpx`, dependency-free
static UI, plus a CLI. No build step for the frontend.

`README.md` documents usage and configuration; **`ARCHITECTURE.md` is the design reference** and
explains every API call, the identity ledger, and the join — read it before changing `roster.py`,
`identity.py`, or `aggregate.user_report`.

## Setup, test, run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

.venv/bin/python -m pytest                                # full suite
.venv/bin/python -m pytest tests/test_roster.py            # one file
.venv/bin/python -m pytest tests/test_roster.py::test_name # one test
.venv/bin/python -m pytest -k "audit and rename"           # by expression

.venv/bin/python -m uvicorn app.main:app --port 8000 --reload   # UI at 127.0.0.1:8000
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 --users
```

On Windows use `.venv\Scripts\python` (never activate the venv — see README).

There is no linter, formatter, or type-checker configured. `pytest.ini` sets `asyncio_mode = auto`,
so `async def test_*` needs no decorator. The suite needs no network and no token.

## Architecture

Dependency direction is strictly one-way and should stay that way:

```
main.py / cli.py → jobs.py → engine.collect → {reports.py, roster.py}
                                            → {github_client.py, identity.py, audit_log.py,
                                               enterprise_teams.py}
                                            → ratelimit.py / config.py
```

`aggregate.py` is a leaf: `roster.py` imports from it, never the reverse. `logging_setup.py` sits
below everything and imports only `config`.

Two independent data sides meet in `aggregate.user_report`:

- **Usage** (`reports.py`, `report_type: ai_credit`) — the export API is asynchronous:
  create → poll → download a pre-signed artifact → parse. Only emits rows for users who *consumed*
  credits.
- **Entitlement** (`roster.py`) — four sources: the `detailed` export's Copilot licence line items
  (the only per-user *retrospective* source, capped at 31 days), the live seats API, consumed
  licences, and the audit log. Every source degrades to a warning independently; a partial roster
  is never presented as complete.

A fifth source answers *where* a licence came from, not whether it existed. `roster`'s
`_settle_license_source` fills `license_source` / `license_source_type` / `license_source_origin`,
first match wins: the organisation billed for the seat, then the local enterprise team list
(`enterprise_teams.py`, cached at `out/identity/enterprise-teams-<ent>.json` and re-read from the
API only on request), then the seat's own enterprise `assigning_team`, then a
`copilot.cfb_seat_added` audit event. Nothing left over is guessed — the column stays blank. Note
the general `organizations` list must never feed this; only the *granting* organisation does.
`aggregate.assigned_by` folds the name and its type into the single `assigned_by` field the CSV
carries (`org:acme-eng` / `ent_team:Payments`); the JSON keeps the underlying fields as well.

`user_report` is a **LEFT JOIN from roster onto usage** — the roster decides who appears, usage only
decides their numbers. Statuses: `licensed_active`, `licensed_idle`, `usage_unlicensed`.

`identity.py` keys people by numeric user ID / SAML NameID / SCIM ID — **never by login**, because
logins are renamed, rewritten to SCIM IDs on EMU deprovisioning, and recycled. Merge rule: agreement
on any strong identifier wins; differing `user_id`s are decisive. When evidence is ambiguous the
ledger keeps records apart and warns rather than guessing — silently fusing two people misattributes
credits. Don't relax this.

Nothing about the `ai_credit` report schema is hard-coded. `aggregate.detect_schema` infers the
date, credit, and user columns plus every measure and dimension at runtime, matching known names
first then inspecting values. Add candidate names there rather than hard-coding a column anywhere.

`engine.collect` picks the collection strategy: `auto` tries one range export and falls back to
one-export-per-day when rows carry no usable per-row date; `range` and `per-day` force either.
Fallbacks surface as user-visible warnings.

## Conventions

- **All GitHub HTTP goes through `GitHubClient`**, which goes through the single shared
  `RateLimiter` (pacing, `x-ratelimit-remaining` floor, `retry-after`, jittered backoff). Never call
  `httpx` directly against the API.
- **`Settings` is a frozen dataclass.** Read env only in `Settings.from_env`; apply per-request
  overrides with `settings.merge(**overrides)` (ignores `None`). Tests construct `Settings(...)`
  directly with zeroed intervals.
- **Tests inject a fake API, not network mocks scattered around.** `tests/fake_github.py` is an
  `httpx.MockTransport` implementation of the whole surface; pass it via the `transport=` kwarg
  threaded through `collect` → `GitHubClient`. `tests/conftest.py` autouse-isolates logging per test.
- **Log with `logging_setup.get_logger(__name__)`**, a `StepLogger`: `log.info("msg", key=value)`,
  `log.step(name, ...)`, and `with log.timed("name", ...) as done:` (mutate `done` to record what
  the step found). Everything is redacted for tokens and pre-signed signatures, including inside
  tracebacks — don't bypass it with `print` or the stdlib logger.
- **Progress is a string-kind event bus.** `engine`/`ratelimit` call `emit(kind, payload)`;
  `jobs._make_emitter` translates kinds (`phase`, `create`, `reuse`, `cache_hit`, `poll`, `day_start`,
  `day_done`, `day_error`, `roster_source`, `fallback`, `rate_limit_pause`, `retry`) into job state
  and SSE. Adding an event means handling it there and, if the UI shows it, in `static/app.js`.
- **Degrade, don't fail.** A missing scope or unavailable source appends to `warnings` and continues.
- **The UI is plain ES5-ish JS with no bundler or dependencies.** Edit `app/static/*` directly; the
  browser loads them as-is.
- **All writable state lives under `out/`** (gitignored): `cache/`, `jobs/`, `identity/`, `logs/`.
  Resolve paths from the constants in `config.py`, never relative to the cwd. The identity ledger
  holds personal data — treat it as HR-adjacent.
- **Spelling:** prose, comments, and UI text use British "licence"; code identifiers and API fields
  use "license" (`license_report`, `is_copilot_license_row`, `consumed_licenses`). Keep both.
- **Commit messages** are imperative sentence-case statements of intent, not conventional-commit
  prefixes — e.g. "Count licence holders for the reported window, not for today".
- When behaviour documented in `README.md` or `ARCHITECTURE.md` changes, update those files in the
  same change; they are the product documentation, not incidental notes.
