# AI Credit Usage — monthly reports

> [!IMPORTANT]
> **This is not an official GitHub product.** It is unofficial and community-built, is not endorsed
> or supported by GitHub, and comes with no warranty and no SLA. It is not a billing system of
> record — reconcile against your enterprise's billing page before acting on these numbers. See
> [Disclaimer](#disclaimer).

Pick a billing month for a GitHub Enterprise Cloud enterprise and see **who was active that month
and what they used**: a per-day breakdown of AI credit usage, plus a per-user export joining it with
Copilot licences, SCIM identities and enterprise audit history. Browser UI or command line.

Every column describes the month you asked for, not today. The Copilot seats API and SCIM only
answer for the present, so dated audit log events are replayed to reconstruct the month: a licence
granted in July is not billed to June, and someone suspended in July is still `active` in June.

Built on the [usage report export API](https://docs.github.com/en/enterprise-cloud@latest/rest/billing/usage-reports?apiVersion=2026-03-10)
(`report_type: ai_credit`), which is asynchronous — create an export, poll, download, parse. This
tool handles that, including rate limits.

```
┌── UI / CLI ──┐   ┌───────── engine ─────────┐   ┌───── GitHub ─────┐
│ month        │──▶│ create → poll → download │──▶│ usage reports    │
│ live progress│◀──│ parse → detect → rollup  │◀──│ Copilot seats    │
└──────────────┘   │ seats + SCIM + audit     │   │ enterprise SCIM  │
                   │ → state as of that month │   │ audit log        │
                   └──────────────────────────┘   └──────────────────┘
```

## Contents

| | |
| --- | --- |
| [Quick start](#quick-start) | Install and run |
| [Token](#token) | Scopes each data source needs |
| [The per-user export](#the-per-user-export) | Columns, definitions, how state is resolved |
| [The UI](#the-ui) · [The CLI](#the-cli) · [HTTP API](#http-api) | Interfaces |
| [Configuration](#configuration) | Environment variables |
| [How collection works](#how-collection-works) | Modes, rate limiting, schema detection |
| [Layout](#layout) · [Tests](#tests) | Development |
| [Troubleshooting](#troubleshooting) · [Disclaimer](#disclaimer) | |

## Quick start

Requires **Python 3.10+**.

**macOS / Linux**

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env                      # then put your token in GITHUB_TOKEN
.venv/bin/python -m uvicorn app.main:app --port 8000
```

**Windows** — same steps, in PowerShell or Command Prompt.

```
py -3 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
.venv\Scripts\python -m uvicorn app.main:app --port 8000
```

Open <http://127.0.0.1:8000>, enter the enterprise slug, pick a month, hit **Run report**. Only the
last command is needed on subsequent runs.

| Want | Add |
| --- | --- |
| A different port | `--port 8123` |
| Reachable from other machines | `--host 0.0.0.0` |
| Auto-restart while editing code | `--reload` |

> **Windows note:** if `py` isn't recognised, install Python with `winget install Python.Python.3.12`
> or from <https://www.python.org/downloads/windows/> (tick **Add python.exe to PATH**), then reopen
> the terminal. Calling `.venv\Scripts\python` directly avoids activating the venv, so PowerShell's
> script execution policy never gets in the way.

## Token

The token must belong to an **enterprise owner or billing manager**.

| Token type | What to grant |
| --- | --- |
| Classic PAT | `manage_billing:enterprise` scope |
| Fine-grained PAT | Enterprise permission → *Enterprise billing* (read) |

The same token drives three optional sources. Anything it cannot read degrades to blank columns plus
a warning; the run still completes.

| Source | Endpoint | Adds | What to grant |
| --- | --- | --- | --- |
| Copilot licences | `/enterprises/{ent}/copilot/billing/seats` | Licence, plan, cost, activity columns | `manage_billing:copilot` / `read:enterprise`, or fine-grained *GitHub Copilot Business* (read) |
| SCIM identities | `/scim/v2/enterprises/{ent}/Users/{id}` | Account state behind obfuscated GUID logins | Classic PAT with `scim:enterprise` or `admin:enterprise` |
| Audit log | `/enterprises/{ent}/audit-log` | Real usernames, dated suspensions and removals | Classic PAT with `read:audit_log` |

> **The audit log endpoint accepts classic PATs only.** Fine-grained PATs and GitHub App tokens are
> not supported there, and the caller must be an enterprise owner. If you use a fine-grained token
> for billing, either supply a classic PAT as `GITHUB_TOKEN` or set `FETCH_AUDIT_LOG=false`.

Supply the token via `GITHUB_TOKEN` in `.env` or the environment, or paste it into **Advanced →
Token override** in the UI. The override is held in memory for that request only — never written to
disk, never logged.

| Shell | Command |
| --- | --- |
| bash / zsh | `export GITHUB_TOKEN=ghp_xxx` |
| PowerShell (this session) | `$env:GITHUB_TOKEN = 'ghp_xxx'` |
| PowerShell (persist for your user) | `setx GITHUB_TOKEN ghp_xxx` — then reopen the terminal |
| Command Prompt | `set GITHUB_TOKEN=ghp_xxx` |

`GH_TOKEN` is accepted as a fallback, so a token from `gh auth login` is picked up automatically.
For a `ghe.com` tenant, set `GITHUB_API_URL=https://api.SUBDOMAIN.ghe.com`.

## The per-user export

One row per user for the selected month, covering the union of everyone who held a Copilot licence
that month and everyone who consumed AI credits — so zero-usage seats and suspended users are both
visible.

| Surface | How |
| --- | --- |
| UI | The **Licences & AI credits per user** card, with *Download consolidated CSV / JSON* |
| CLI | `--consolidated` (with `--format csv\|json\|table`) |
| HTTP | `GET /api/jobs/{id}/consolidated`, or `GET /api/jobs/{id}/download?view=consolidated` |

### Columns

| # | Column | Type | In one line |
| --- | --- | --- | --- |
| 1 | `user_login` | text | Who the row is about |
| 2 | `license_assigned_date` | date | When their Copilot licence was granted |
| 3 | `gh_copilot_license_cost` | number | What that licence costs per month |
| 4 | `aic_consumed` | number | AI credits they spent this month |
| 5 | `user_status` | enum | Whether their account still worked at month end |
| 6 | `user_revoked_date` | date | The day their access ended |
| 7 | `plan_type` | enum | Which Copilot plan the licence is |
| 8 | `seat_status` | enum | The state of the licence itself |
| 9 | `assigned_via` | text | How the licence reached them |
| 10 | `last_activity_at` | timestamp | When they last used Copilot |
| 11 | `github_user_id` | number | Stable numeric ID for the account |
| 12 | `aic_consumed_usd` | number | `aic_consumed` in money |
| 13 | `currency` | text | The currency of the money columns |
| 14 | `billing_period` | `YYYY-MM` | The month the row covers |
| 15 | `suspended_at` | date | The day they were suspended |
| 16 | `removed_at` | date | The day they left the enterprise |

### Column reference

#### Identity

**`user_login`** — the person the row is about, as a **GitHub username** (`monalisa_acme`).

Resolved from the best source available, in order: the Copilot seat's login, the real login recorded
by the audit log, SCIM's `userName`, then the raw value from the usage report. That order matters
because a suspended Enterprise Managed User is obfuscated to a bare SCIM GUID in the usage report,
and SCIM's `userName` is an IdP identifier (usually an email) rather than a GitHub handle. An email
here means the audit log had nothing on that person; a raw GUID means no source could name them.

**`github_user_id`** — GitHub's numeric account ID, from the Copilot seat (`assignee.id`). Unlike a
login it never changes, so use it as the join key against your own systems. Blank without a seat,
since the usage report carries no ID.

#### Licence

**`license_assigned_date`** (`YYYY-MM-DD`) — when the Copilot licence was granted, from the seat's
`created_at`. Blank when no licence was held during this month, including when the licence exists
today but was assigned *after* the month ended.

**`plan_type`** — `business` or `enterprise`. Normalised, because the API has spelled this
`business`, `Business` and `copilot_business` at different times. Blank if no licence was held that
month, or if GitHub reported an unrecognised plan.

**`gh_copilot_license_cost`** — monthly list price of that licence, from `plan_type`
(`COPILOT_COST_BUSINESS`, default 19; `COPILOT_COST_ENTERPRISE`, default 39). A **configured price,
not an invoice**. Blank when no licence was held.

**`seat_status`** — state of the licence at the end of the month:

| Value | Meaning |
| --- | --- |
| `active` | They held a working licence |
| `pending_cancellation` | Still active, but scheduled to end on a later date |
| `cancelled` | The scheduled cancellation had already taken effect by month end |
| `no_seat` | No licence that month — none exists, or it was assigned afterwards |

**`assigned_via`** — how the licence reached them, which is where to go to change it: `team:<name>`,
`organization:<login>` or `manual`. Blank when no licence was held.

**`last_activity_at`** — when GitHub last saw this person use Copilot, from the seat. This is the
**only dated column that is not month-scoped**: GitHub reports one latest timestamp per seat with no
history, so it may fall after the month you selected. Read it as "are they still using it at all";
`aic_consumed` answers "did they use it that month".

#### Usage

**`aic_consumed`** — AI credits spent during the month, summed from the usage report rows. `0` means
they consumed nothing.

**`aic_consumed_usd`** — the same figure as money: `aic_consumed ÷ CREDITS_PER_USD`. GitHub prices
AI credits at 100 to the dollar, which is the default.

**`currency`** — currency label for `gh_copilot_license_cost` and `aic_consumed_usd`, from `CURRENCY`
(default `USD`). A **label only** — nothing converts between currencies, so set it to match the
prices you configured.

**`billing_period`** — the month the row covers, as `YYYY-MM`. Constant within one export; kept so
several months can be concatenated safely.

#### Account status

**`user_status`** — whether the GitHub account still worked at the end of the selected month:

| Value | Meaning |
| --- | --- |
| `active` | The account was in good standing |
| `suspended` | Deprovisioned by the identity provider — signed out, licence still billable |
| `removed` | Removed from the enterprise outright |
| `unknown` | No source could say; usually usage with no seat, SCIM or audit record |

**`user_revoked_date`** (`YYYY-MM-DD`) — the day access actually ended: a seat cancellation that had
taken effect, else the audit log's removal or suspension date, else SCIM's `meta.lastModified`.
Blank while they still had access that month, so it never contradicts `user_status` — an `active`
row never carries a revocation date. A cancellation dated after month end is also blank.

**`suspended_at`** (`YYYY-MM-DD`) — the day they were suspended, from the newest
`external_identity.deprovision` audit event on or before month end. Unlike `user_revoked_date` this
is **history, not state**: it stays populated even after reinstatement, when the row reads `active`.
Blank if it never happened, happened after this month, or the audit log is unavailable.

**`removed_at`** (`YYYY-MM-DD`) — the day they were removed from the enterprise, from the newest
`business.remove_member` audit event on or before month end. Same rules as `suspended_at`.

### Rows worth looking for

| The row says | It means |
| --- | --- |
| `seat_status: active`, `aic_consumed: 0` | A paid licence nobody used that month |
| `seat_status: no_seat`, `aic_consumed: 250` | Credit spend with no Copilot licence behind it |
| `user_status: suspended`, `seat_status: active` | Still billing for somebody who cannot sign in |
| `user_login` is a GUID | Nobody could name them; enable the audit log or SCIM |

### How state is resolved

The seats API and SCIM are snapshots of the present, so a closed month has to be reconstructed:

| Situation | Naive snapshot | What this reports |
| --- | --- | --- |
| Licence assigned 10 July, reporting June | `active`, billed for June | `no_seat`, no licence cost |
| Suspended 20 July, reporting June | `suspended` | `active` — nothing had happened yet |
| Suspended 10 June, reinstated 24 June | `active` | June closes `active`, `suspended_at` = 2026-06-10 |
| Cancellation dated 1 August, reporting July | `pending_cancellation` + a revoked date | `pending_cancellation`, `user_revoked_date` blank |

Precedence, applied to every state column at the same instant so they cannot contradict each other:

1. **Dated audit events** — the only source that can answer for a month that has already closed.
2. **SCIM** — discounted when its `meta.lastModified` shows the change happened after the month.
3. **A Copilot seat** — weakest; it only implies the person existed.

### Identity resolution

When an Enterprise Managed User is suspended or deleted, GitHub obfuscates their handle: the usage
report carries an opaque SCIM GUID where a login used to be, and the same person appears as a login
one month and a GUID the next.

Each GUID is looked up once against
[`GET /scim/v2/enterprises/{enterprise}/Users/{scim_user_id}`](https://docs.github.com/en/enterprise-cloud@latest/rest/enterprise-admin/scim?apiVersion=2026-03-10#get-scim-provisioning-information-for-an-enterprise-user),
cached in memory and under `out/cache/scim/` for `SCIM_CACHE_TTL` seconds. Account state is live
data, so unlike report rows the cache expires.

SCIM alone cannot supply a username: `mona.lisa@corp.com` is `monalisa_acme` on github.com. EMU
logins are the `userName` normalised and suffixed with the enterprise short code, so the two never
match exactly. Where a GUID resolves to a live Copilot seat, the seat's real handle is used. That
fuzzy match applies **only** to values that cannot be a GitHub login (a SCIM identity, or a report
whose user column holds emails), never one live login against another, and a fuzzy key claimed by
two seats is discarded rather than guessed — usage cannot be billed to the wrong person. A person
seen both ways merges into one identity.

### The audit log

The audit log is the only source that names a user after SCIM has forgotten them, and the only one
that dates an event precisely rather than inferring it from `meta.lastModified`. Every relevant
event carries `user` — the real GitHub username — next to `scim_user_id`, the same GUID the usage
report leaves behind.

[`GET /enterprises/{enterprise}/audit-log`](https://docs.github.com/en/enterprise-cloud@latest/rest/enterprise-admin/audit-log?apiVersion=2026-03-10#get-the-audit-log-for-an-enterprise)
is read with one `phrase` search per action, 100 events a page:

| Action | Meaning | Fields used |
| --- | --- | --- |
| `external_identity.deprovision` | Identity deprovisioned, **suspending** the linked user | `user`, `scim_user_id`, `actor`, `@timestamp` |
| `external_identity.provision` | Identity (re)provisioned — active again | `user`, `scim_user_id`, `actor`, `@timestamp` |
| `business.remove_member` | Member **removed from the enterprise** | `user`, `user_id`, `actor`, `@timestamp` |

Events are indexed by username, SCIM GUID *and* numeric user ID, and records arriving under
different keys are merged, so somebody seen as a GUID on one event and a login on another becomes
one person with one history. The newest state-changing event on or before month end wins, which is
what resolves a suspend → reinstate → suspend sequence correctly.

**Window.** Searched from `AUDIT_LOG_LOOKBACK_DAYS` before the month start (default 180, matching
GitHub's default enterprise audit log retention), because a suspension that explains the month's
numbers usually happened before it. At most `AUDIT_LOG_MAX_PAGES` pages (default 10, so 1,000
events) per action; hitting that ceiling raises a warning rather than silently truncating.

**Rate limit.** This endpoint has its own budget of 1,750 requests per hour per user and IP; three
searches per run, all through the shared [limiter](#rate-limiting).

### When a source is unavailable

No source failure fails the run.

| What happened | Result |
| --- | --- |
| Copilot seats unreadable | Licence columns blank, `seat_status = no_seat`, one warning |
| Token cannot read SCIM (`401`/`403`) | Resolution stops after the first attempt, one warning, GUIDs kept unless the audit log names them |
| SCIM record deleted (`404`) | The audit log is asked for the username; failing that the GUID stays as `user_login` and the user reads as `removed` |
| Audit log unreadable (`403`) | One attempt, one warning, audit columns blank, state falls back to SCIM |
| More history than the page budget | Warning naming the truncated action; raise `AUDIT_LOG_MAX_PAGES` |
| Events fall outside the lookback | State falls back to SCIM, so a long-closed month may read as today's state |
| `FETCH_AUDIT_LOG=false` / `--no-audit-log` | The lookup is skipped entirely |

> **There is no historical seat API.** The audit log supplies *when* a licence was assigned and when
> access was lost, so a seat can be excluded from months that pre-date it. Plan and cost for a seat
> held across the month are still today's values.

## The UI

**Filters** — enterprise slug and a billing month (this month / last month / 2 / 3 months ago
presets), collection mode, concurrency, toggles for reusing exports, the local cache, Copilot
licence lookup, SCIM GUID resolution and the audit log, plus pricing overrides under **Advanced**. A
month still running is measured up to today, which the hint under the picker states. Months are
counted from the server's UTC date, not the browser's clock.

**Progress** — a live SSE stream drives the progress bar, current phase, a per-day cell grid in
per-day mode, a rate-limit meter (remaining budget, reset countdown, active pauses, retry count) and
an activity log. **Cancel** stops a run mid-flight.

**Results** — totals, a per-day bar chart and table, a group-by selector across every dimension in
the report (organization, repository, user, model, product, cost center, …), per-column filters, and
CSV/JSON downloads of the rollup or the raw rows.

**Licences & AI credits per user** — the per-user table, with counts of users, licence matches,
resolved GUIDs and suspended/removed users, a preview of the first 200 rows and CSV/JSON downloads
of all of them. Active column filters apply here too.

## The CLI

**macOS / Linux** — `.venv/bin/python -m app.cli …`
**Windows** — `.venv\Scripts\python -m app.cli …`

```bash
# per-day table for a month, to stdout
.venv/bin/python -m app.cli --enterprise ACME --month 2026-07

# broken down by org and model, written to CSV
.venv/bin/python -m app.cli -e ACME -m 2026-07 \
  --group-by organization,model --format csv --out out/ai-credits.csv

# one org only, as JSON
.venv/bin/python -m app.cli -e ACME -m 2026-07 -f organization=acme-eng --format json

# raw report rows, unaggregated
.venv/bin/python -m app.cli -e ACME -m 2026-07 --raw --format csv --out out/raw.csv

# the per-user export for that month
.venv/bin/python -m app.cli -e ACME -m 2026-06 \
  --consolidated --format csv --out out/consolidated.csv

# an explicit date range instead of a month
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-28
```

Everything after the interpreter is identical on Windows; only line continuation differs (backtick
instead of `\`, and `^` in Command Prompt):

```
.venv\Scripts\python -m app.cli -e ACME -m 2026-07 --group-by organization,model --format csv --out out/ai-credits.csv
```

| Flag | Meaning |
| --- | --- |
| `-e, --enterprise` | Enterprise slug (required) |
| `-m, --month` | Billing month `YYYY-MM` (defaults to the current month) |
| `-s, --start` / `--end` | An explicit ISO date range instead of `--month` |
| `--mode` | `auto` (default), `range`, `per-day` |
| `-c, --concurrency` | Max parallel daily exports (default 2) |
| `-g, --group-by` | Comma-separated dimension columns |
| `-f, --filter` | `column=value`, repeatable, case-insensitive substring match |
| `--format` | `table` (default), `csv`, `json` |
| `-o, --out` | Write to a file instead of stdout |
| `--raw` | Emit the raw report rows instead of the rollup |
| `--consolidated` | Emit the per-user licence + AI credit table |
| `--no-seats` | Skip the Copilot licence lookup |
| `--no-resolve-guids` | Leave obfuscated GUID logins unresolved (skip SCIM) |
| `--no-audit-log` | Skip the audit log lookup |
| `--audit-lookback-days` | How far before the month start to search the audit log (default 180) |
| `--copilot-cost-business` / `--copilot-cost-enterprise` | Monthly seat prices |
| `--credits-per-usd` / `--currency` | Conversion rate and currency label |
| `--token` / `--api-url` | Override the token and API base for this run |
| `--no-reuse` / `--no-cache` | Always create a fresh export / ignore the local cache |
| `--send-email` | Ask GitHub to email when the export is ready |
| `-q, --quiet` | Silence progress output |

Progress goes to stderr and data to stdout, so `... --format csv > report.csv` works. Exit codes:
`0` success, `1` API/report failure, `2` bad input, `130` interrupted.

> On **Windows PowerShell 5.1**, `>` writes UTF‑16 files, which Excel mis-reads. Prefer `--out
> report.csv` (always UTF‑8), or use PowerShell 7+.

## HTTP API

The UI is a thin client over these endpoints.

| Method | Route | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Token status, API base, defaults |
| `GET` | `/api/exports?enterprise=…` | List the enterprise's usage report exports |
| `POST` | `/api/jobs` | Start a run |
| `GET` | `/api/jobs` | List jobs in this process |
| `GET` | `/api/jobs/{id}` | Job snapshot |
| `GET` | `/api/jobs/{id}/events` | Server-sent progress events |
| `POST` | `/api/jobs/{id}/cancel` | Cancel a running job |
| `GET` | `/api/jobs/{id}/result` | Aggregated result (`group_by`, `filter_<column>`) |
| `GET` | `/api/jobs/{id}/consolidated` | Per-user table (`filter_<column>`) |
| `GET` | `/api/jobs/{id}/download` | `format=csv\|json`, `raw=true` for unaggregated rows, `view=consolidated` for the per-user table |

```bash
curl -s -X POST localhost:8000/api/jobs -H 'Content-Type: application/json' \
  -d '{"enterprise":"ACME","month":"2026-07"}'
```

`month` is the normal input. `start_date`/`end_date` are still accepted for an arbitrary range, and
the job is labelled with the month its start date falls in.

## Configuration

All optional except the token; see `.env.example`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `GITHUB_TOKEN` | — | Enterprise admin / billing manager token — see [Token](#token) |
| `GITHUB_API_URL` | `https://api.github.com` | API base (change for `ghe.com`) |
| `ENTERPRISE` | — | Pre-fills the slug in the UI |
| `MAX_CONCURRENCY` | `2` | Parallel daily exports |
| `CREATE_MIN_INTERVAL` | `1.0` | Seconds between export creations |
| `REQUEST_MIN_INTERVAL` | `0.15` | Seconds between any two requests |
| `RATE_LIMIT_FLOOR` | `25` | Remaining budget that triggers a pause |
| `POLL_INITIAL_INTERVAL` / `POLL_MAX_INTERVAL` | `3` / `20` | Poll backoff bounds (seconds) |
| `POLL_TIMEOUT` | `900` | Max wait for one export (seconds) |
| `MAX_RETRIES` | `6` | Retry budget per request |
| `HTTP_TIMEOUT` | `60` | Per-request timeout (seconds) |
| `REUSE_EXISTING` | `true` | Reuse matching completed exports |
| `CACHE_ENABLED` | `true` | Cache downloaded rows in `out/cache/` and SCIM lookups in `out/cache/scim/` |
| `FETCH_SEATS` | `true` | Fetch Copilot licence assignments |
| `RESOLVE_GUIDS` | `true` | Resolve removed-user GUIDs through SCIM |
| `FETCH_AUDIT_LOG` | `true` | Read the audit log for suspensions, removals and usernames |
| `AUDIT_LOG_LOOKBACK_DAYS` | `180` | Days before the month start to search; `0` searches all retained history |
| `AUDIT_LOG_MAX_PAGES` | `10` | Pages of 100 events read per audit action |
| `SCIM_CACHE_TTL` | `86400` | Seconds a cached SCIM lookup stays valid; `0` disables it |
| `CREDITS_PER_USD` | `100` | AI credits per unit of currency |
| `CURRENCY` | `USD` | Currency label in the export |
| `COPILOT_COST_BUSINESS` / `COPILOT_COST_ENTERPRISE` | `19` / `39` | Monthly seat prices by `plan_type` |

## How collection works

### Per-day breakdown

| Mode | Behaviour |
| --- | --- |
| `auto` *(default)* | One export for the whole month. If its rows carry a usable per-row date, aggregate locally — a single API round trip. If not (no date column, or every row on one date across a multi-day span), fall back to one export per day. |
| `range` | Always one export; never fan out. |
| `per-day` | Always one export per day. Slowest and most API-heavy, but guarantees day attribution. |

Fallbacks are reported as a warning banner in the UI and on stderr in the CLI.

### Rate limiting

Every request goes through one shared limiter, so a limit hit by any worker slows all of them:

- **Pacing** — a minimum interval between requests, and a longer one between export creations.
  Defaults: `REQUEST_MIN_INTERVAL=0.15s`, `CREATE_MIN_INTERVAL=1.0s`.
- **Bounded concurrency** — at most `MAX_CONCURRENCY` daily exports in flight (default 2).
- **Primary limits** — `x-ratelimit-remaining` is tracked continuously; at `RATE_LIMIT_FLOOR`
  (default 25) everything parks until `x-ratelimit-reset`.
- **Secondary limits** — `403`/`429` honour `retry-after` exactly; without that header, exponential
  backoff with full jitter.
- **Transient failures** — `408/5xx`, timeouts and connection errors retry up to `MAX_RETRIES`.
- **Budget savers** — an already-`completed` export with the same type and range is reused, and
  downloaded rows are cached under `out/cache/`. Both on by default, both disablable per run.

Everything the limiter does is streamed to the UI log and the CLI's stderr.

### Schema detection

The `ai_credit` report's columns are not fully documented and have changed shape before, so nothing
is hard-coded. At runtime the tool infers the date column, the credit/quantity column, the user
column, every summable numeric measure and every categorical dimension — matching known names first,
then inspecting values. The detected schema and raw header list appear under **Detected schema &
exports** in the UI and in `--format json`, so an unexpected schema is visible rather than silently
dropped.

## Layout

```
app/
  config.py         settings, pricing, month and date validation
  ratelimit.py      pacing, primary/secondary limits, backoff
  github_client.py  async HTTP client, retries, artifact downloads
  reports.py        create/reuse/poll/download/parse + disk cache
  scim.py           GUID detection and SCIM identity lookup + cache
  audit.py          audit log events: suspensions, removals, recovered usernames
  seats.py          Copilot licence assignments
  engine.py         range vs per-day orchestration, seats + SCIM + audit enrichment
  aggregate.py      schema detection, filters, per-day rollup
  consolidate.py    per-user join resolved as of the billing month, and CSV
  jobs.py           job store, progress bus, persistence
  main.py           FastAPI routes + SSE
  cli.py            headless entry point
  static/           the UI (no build step, no dependencies)
tests/              pytest suite against a mocked GitHub API
out/                results, cache and job snapshots (gitignored)
```

## Tests

```bash
.venv/bin/python -m pytest          # macOS / Linux
.venv\Scripts\python -m pytest      # Windows
```

The suite runs the whole stack against an `httpx.MockTransport` fake of the usage report, Copilot
seats, enterprise SCIM and audit log APIs. No network access and no token needed. It covers:

- rate limiting — pacing, backoff, `retry-after`, polling, failed exports
- collection — the per-day fallback, gzip/zip/CSV/JSON/JSONL parsing, aggregation
- identity — GUID detection and resolution, seat pagination, username recovery when a SCIM record
  is deleted
- audit log — event parsing, paging, truncation, and point-in-time status (a July suspension must
  leave June `active`)
- interfaces — month handling in the API and CLI, the per-user join and its column order, the HTTP
  API, SSE, and permission-failure degradation

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `403 Forbidden` | Token isn't an enterprise admin / billing manager, or is missing `manage_billing:enterprise`. |
| `404 Not Found` | Wrong enterprise **slug** — use the value from `github.com/enterprises/<slug>`, not the display name. |
| `still processing after 900s` | Large enterprise. Raise `POLL_TIMEOUT`. |
| No rows returned | No AI credit usage that month, or the month predates AI credit billing. |
| "Falling back to per-day exports" | Expected — the export had no usable per-row date. |
| "Copilot seat data unavailable" | The token cannot read the seats endpoint. Grant *GitHub Copilot Business: Read-only*, or set `FETCH_SEATS=false`. |
| "Could not resolve … via SCIM" | SCIM needs a **classic** PAT with `scim:enterprise`. Swap the token or set `RESOLVE_GUIDS=false`. |
| "Enterprise audit log unavailable" | The audit log takes **classic** PATs only, with `read:audit_log`, from an enterprise owner. Swap the token or set `FETCH_AUDIT_LOG=false`. |
| "Audit log history was truncated" | More events than `AUDIT_LOG_MAX_PAGES` × 100. Raise it, or shorten `AUDIT_LOG_LOOKBACK_DAYS`. |
| GUID logins in the export | The SCIM record was deleted *and* the audit log had no matching event, or is unreadable. |
| `user_login` is an email | That is SCIM's `userName`. Enable the audit log for the real handle. |
| `suspended_at` blank for a known suspension | It happened outside `AUDIT_LOG_LOOKBACK_DAYS`, or beyond your audit log retention. |
| A status looks stale for an old month | Same cause — it fell back to SCIM's live state. |
| Licence columns blank for a month | The seat was assigned after that month ended, so it is correctly excluded. |
| Run feels slow | The rate limiter pacing export creation. Raise `MAX_CONCURRENCY`, or keep `REUSE_EXISTING`/`CACHE_ENABLED` on. |

### Windows

| Symptom | Fix |
| --- | --- |
| `py` / `python` is not recognized | Install Python (`winget install Python.Python.3.12`) and reopen the terminal. |
| `python` opens the Microsoft Store | Use `py -3`, or turn off *Settings → Apps → Advanced app settings → App execution aliases → python.exe*. |
| `Activate.ps1 cannot be loaded because running scripts is disabled` | Don't activate — call `.venv\Scripts\python` directly. |
| `[Errno 13] Permission denied` creating `.venv` | The folder is in a synced or protected location (OneDrive, Program Files). Move it under `C:\Users\<you>\`. |
| `[WinError 10013]` / port already in use | Something else holds port 8000. Add `--port 8123`. |
| Browser can't reach the UI from another device | Add `--host 0.0.0.0` and approve the firewall prompt. |
| CSV opens as gibberish in Excel | You redirected with `>` in PowerShell 5.1, which writes UTF‑16. Use `--out file.csv`. |

## Disclaimer

**This is not an official GitHub product, and it is not affiliated with, endorsed by, or supported
by GitHub, Inc. or Microsoft.**

- An independent tool that reads public GitHub REST APIs with a token you supply.
- Provided **as is**, without warranty of any kind, express or implied. No SLA, no support
  commitment; issues and pull requests are best-effort.
- **Not a billing system of record.** Figures derive from usage report exports, a point-in-time
  Copilot seat snapshot, SCIM lookups and audit log history, all of which can lag, change shape, or
  be partially unreadable by your token. Reconcile against your enterprise's billing settings before
  making a financial or personnel decision.
- Licence, seat pricing and AI credit conversion values are **configurable defaults**, not quoted
  prices. Your contract governs.
- Audit log, SCIM and seat data describe **real people**. Exports contain usernames, email
  addresses, activity timestamps and account status — handle, store and share them in line with your
  organisation's privacy and data-protection obligations.
- GitHub's APIs, audit log event names and report schemas can change without notice, which may break
  or silently alter these outputs.
- "GitHub", "GitHub Copilot" and related marks belong to GitHub, Inc.

Use at your own risk.
