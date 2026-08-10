# AI Credit Usage — per-day reports

> [!IMPORTANT]
> **This is not an official GitHub solution.** It is a community project that is not built,
> supported, endorsed, or maintained by GitHub. It is provided as-is, without warranty of any
> kind. Use it at your own risk, and review the code before running it against your enterprise.

Pull **AI credit** usage for a GitHub Enterprise Cloud enterprise over any date range and get a
detailed **per-day** breakdown — in a browser UI with live progress, or from the command line.

Alongside usage it builds a **licence roster**, so every user who held a Copilot licence in the
window is listed — including the ones who consumed nothing, and the ones whose login was rewritten
to a SCIM identifier when their account was removed. See [Licence holders](#licence-holders).

Built on the [usage report export API](https://docs.github.com/en/enterprise-cloud@latest/rest/billing/usage-reports?apiVersion=2026-03-10)
(`report_type: ai_credit`), which is asynchronous: create an export, poll until it's ready,
download the artifact, parse it. This tool handles that whole dance, including rate limits.

```
┌── UI / CLI ──┐   ┌──────── engine ────────┐   ┌──── GitHub ────┐
│ filters      │──▶│ create → poll → download│──▶│ usage reports │
│ live progress│◀──│ parse → detect → rollup │◀──│ signed blobs  │
└──────────────┘   └───────────┬────────────┘   └───────────────┘
                               │ roster ⟕ usage
                   ┌───────────┴────────────┐   ┌──── GitHub ────┐
                   │ licences + identities  │◀──│ seats, licences│
                   └────────────────────────┘   │ audit log      │
                                                └───────────────┘
```

For a full walkthrough of the design — every API used, why, and how the two sides are joined —
see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

---

## Quick start

Requires **Python 3.10+**. Four commands: make a virtualenv, install, add your token, run.

**macOS / Linux**

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env                      # then put your token in GITHUB_TOKEN
.venv/bin/python -m uvicorn app.main:app --port 8000
```

**Windows** — the same steps; works in both PowerShell and Command Prompt.

```
py -3 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
.venv\Scripts\python -m uvicorn app.main:app --port 8000
```

Then open <http://127.0.0.1:8000>, enter the enterprise slug, pick a date range, hit **Run report**.

The first three commands are one-time setup — after that, only the last one is needed to start it.

Useful extras on either OS:

| Want | Add |
| --- | --- |
| A different port | `--port 8123` |
| Reachable from other machines | `--host 0.0.0.0` |
| Auto-restart while editing code | `--reload` |

To share this tool, just share the folder — all it needs is Python 3.10+ and a token.

> **Windows note:** if `py` isn't recognised, install Python with `winget install Python.Python.3.12`
> or from <https://www.python.org/downloads/windows/> (tick **Add python.exe to PATH**), then reopen
> the terminal. Calling `.venv\Scripts\python` directly like this means you never have to activate
> the venv, so PowerShell's script execution policy never gets in the way.

## Token

The token must belong to an **enterprise owner or billing manager**.

| Token type | What to grant |
| --- | --- |
| Classic PAT | `manage_billing:enterprise` scope |
| Fine-grained PAT | Enterprise permission → *Enterprise billing* (read) |

The licence roster reads a few more endpoints. Without these scopes the run still works — usage
is unaffected and the missing source is reported as a warning.

| For | Classic PAT | Fine-grained PAT |
| --- | --- | --- |
| Copilot seats | `manage_billing:copilot` or `read:enterprise` | Enterprise → *Copilot Business* (read) |
| Consumed licences | `read:enterprise` | Enterprise → *Enterprise organization installations* / admin read |
| Audit log (login history, seat grants) | `read:audit_log` | Enterprise → *Audit log* (read) |
| Enterprise teams (licence source) | `read:enterprise` | **Not supported** — these endpoints reject fine-grained tokens |

Note the audit-log scope is **not** implied by `manage_billing:enterprise`. A token that reads
usage fine may still 403 here; the roster degrades to a warning and drops only login-history
resolution.

Supply it via `GITHUB_TOKEN` in `.env` (or the environment), or paste it into **Advanced → Token
override** in the UI. The override is held in memory for the request only — it is never written to
disk and never appears in the log.

Setting it in the environment instead of `.env`:

| Shell | Command |
| --- | --- |
| bash / zsh | `export GITHUB_TOKEN=ghp_xxx` |
| PowerShell (this session) | `$env:GITHUB_TOKEN = 'ghp_xxx'` |
| PowerShell (persist for your user) | `setx GITHUB_TOKEN ghp_xxx` — then reopen the terminal |
| Command Prompt | `set GITHUB_TOKEN=ghp_xxx` |

`GH_TOKEN` is accepted as a fallback, so if you're already signed in with the GitHub CLI
(`gh auth login`) that token is picked up automatically.

For a `ghe.com` tenant, set `GITHUB_API_URL=https://api.SUBDOMAIN.ghe.com`.

## The UI

**Filters** — enterprise slug, the month to report on (with *This month* / *Last month* shortcuts),
collection mode, concurrency, and toggles for reusing existing exports and the local cache.
Reporting is a month at a time because the licence export GitHub offers is capped at 31 days, so
a calendar month is the largest window that still yields an exact historical roster. The current
month is clamped to today. The CLI still takes arbitrary `--start`/`--end` dates.

**Progress** — a live SSE stream drives the progress bar, current phase, a per-day cell grid in
per-day mode, a rate-limit meter (remaining budget, reset countdown, active pauses, retry count)
and a running activity log. **Cancel** stops a run mid-flight.

**Results** — totals, a per-day bar chart, a per-day table, a group-by selector across every
dimension found in the report (organization, repository, user, model, product, cost center, …),
per-column filters, and CSV/JSON downloads of either the rollup or the raw rows.

**Licence holders** — the full roster joined onto usage, with independent *licence*, *usage* and
*account* filters, a search box that also matches SCIM IDs and former logins, an **assigned by**
column naming the organisation or enterprise team the seat was granted through, and its own
CSV/JSON download.

## Licence holders

The `ai_credit` report is a **usage** report: it only emits rows for users who actually consumed
credits. A user who held a licence all month and never opened Copilot is simply absent, so the
report can never answer "who is paying for a seat they don't use". Separately, when an
[EMU](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/understanding-iam-for-enterprises/about-enterprise-managed-users)
account is deprovisioned, its login is replaced by an opaque SCIM identifier, which orphans that
user's rows in every report generated afterwards.

This tool solves both by collecting an entitlement side and joining it to usage.

| Source | What it gives | Why |
| --- | --- | --- |
| `detailed` usage report export | Per-user Copilot **licence** line items, per day | The only source that is both per-user and *retrospective*, so it answers "who held a seat last month" |
| `GET /enterprises/{ent}/copilot/billing/seats` | Live seats: stable numeric user ID, org, plan, seat start, pending cancellation, last activity | Authoritative for *now*, and the anchor for stable identity |
| `GET /enterprises/{ent}/consumed-licenses` | `github_com_saml_name_id`, name, verified emails | The IdP identity survives a login change |
| `GET /enterprises/{ent}/audit-log` | `user.rename` and `external_identity.*` events: `old_login`, `user`, `user_id`, IdP username/NameID | The only *retrospective* identity source — it says what a login **used to be**, so a hashed handle in an old report can be traced back |
| `GET /enterprises/{ent}/teams` + `…/teams/{team}/memberships` | Enterprise team membership, cached locally | Says whether a licence came through an **enterprise team** rather than an organisation |

Every observation is folded into an **identity ledger** in `out/identity/`, keyed by the numeric
GitHub user ID (which never changes) and indexed by every login, SAML NameID, SCIM ID and email
ever seen for that person. A report row whose username is now `aa2bbd3898b8910656bb0eaadd1c25_acme`
is resolved back through the ledger and shown under the real name, flagged `renamed`.

The audit log is what makes that resolution possible. A single `user.rename` event carries both
halves of the change at once:

```jsonc
{
  "action": "user.rename",
  "old_login": "Subhra-10834188_LTIMGHCE",           // the handle the old report embedded
  "user":     "aa2bbd3898b8910656bb0eaadd1c25_LTIMGHCE", // the handle it became
  "user_id":  238008493,                             // immutable anchor
  "external_identity_username": "subhra@example.com" // the IdP identity
}
```

Replaying those events oldest-to-newest reconstructs each person's full login history, so the
ledger can bridge a months-old report row to the person who is still on the seat today.

Two records are treated as the same person when they **agree** on any strong identifier — a
numeric user ID, a SAML NameID or a SCIM ID — even if everything else about them has since been
re-issued. A login never gets a vote, because the ledger holds history: a departed user's record
keeps its handle forever, so a recycled handle is indistinguishable from a re-issued identity.
Where the evidence is genuinely ambiguous the ledger keeps the records apart and the roster warns
you, rather than guessing. That direction is deliberate — a duplicate row is visible and
recoverable, whereas merging two people silently erases one and bills their credits to the other.

Each user then gets three statuses, kept apart because one field could not answer three questions
at once.

**`seat_status`** — what happened to the licence:

| Value | Meaning |
| --- | --- |
| `active` | Held the licence for the window, with nothing scheduled |
| `pending_cancellation` | Still licensed, but the seat is scheduled to stop |
| `revoked` | Licensed during the window, gone since — a cancellation that has already passed, or a person the live seat roster no longer carries |
| `inactive` | In the roster, but the record covers no day of this window |
| `none` | No licence record at all: removed mid-cycle, or the licence source was unavailable |

**`user_status`** — what they did with it:

| Value | Meaning |
| --- | --- |
| `active` | Consumed credits in the window |
| `inactive` | **Consumed nothing** — with a licence, these are the users missing from the raw report |

**`account_status`** — whether the account still exists, read from the audit log's
`external_identity.provision` / `external_identity.deprovision` events:

| Value | Meaning |
| --- | --- |
| `active` | Provisioned in the identity provider, or holding a live Copilot seat with no deprovision on record |
| `deprovisioned` | The person's **account** has gone from the identity provider |
| `unknown` | No evidence either way — including when the audit log could not be read |

Those events only fire when somebody is provisioned or deprovisioned, and the audit log is only
read back as far as `AUDIT_LOOKBACK_DAYS`, so long-standing users generate nothing. Holding a live
Copilot seat fills that gap: the seats API resolved an assignee for them today, so the account
exists. A deprovision event still overrides it.

`unknown` survives for anyone with neither kind of evidence, and for every user when the audit log
could not be read at all. Reading it needs `read:audit_log`, a different scope from the billing
permission the rest of the tool runs on, so with nothing able to contradict it a live seat proves
nothing and defaulting to `active` would be a claim that nobody has left.

It stays `unknown` even when the seat is visibly revoked and the date below says exactly when: a
seat ending is no evidence about whether the *account* survived it. That pairing —
`seat_status: revoked` beside `account_status: unknown` — is the common case, not an anomaly.

A licence that is `seat_status: active` while the account is `account_status: deprovisioned` is the
clearest thing this report can tell you: you are still paying for a seat belonging to somebody who
has gone. It gets its own total and its own warning.

**`user_revoked_date`** says *when* access ended, as a plain date. Two sources answer that, and the
stronger one wins:

| Precedence | Source | Means |
| --- | --- | --- |
| 1 | `external_identity.deprovision` | The **account** went, which took the licence with it |
| 2 | `copilot.cfb_seat_assignment_unassigned` | The **seat** went, while the account stayed |

```csv
…,seat_status,user_status,account_status,user_revoked_date,licensed,…
ana,…,active,active,active,,True,…              ← still here, nothing to date
bo,…,active,inactive,deprovisioned,2026-05-30,True,…
cy,…,revoked,inactive,unknown,2026-06-04,True,…  ← seat taken away, account untouched
```

Most people never generate an `external_identity` event at all — their seat is simply taken away and
their account stays — which is why the second source exists. Without it those users read
`seat_status: revoked` with `account_status: unknown` and a blank date: a licence visibly gone with
nothing to say when.

The seat date is the day the **assignment was removed**, from the unassignment event's `created_at`.
The `copilot.cfb_seat_cancelled` events are deliberately not read: they fire when the billing cycle
closes, so everybody unassigned during one cycle shares that single day, and reading them made the
column mean "end of cycle" for whoever happened to generate one and "day unassigned" for everyone
else. The cost of the one honest source is that a seat cancelled with no unassignment event shows no
date at all.

The seat date only fills in where `seat_status` is `revoked`, and that gate is what keeps it honest.
A seat that was cancelled and later re-granted is back on the live roster, so it reads `active` and
the stale date is dropped — no seat-grant events need reading to contradict it.

`account_status` is **not** talked up by a seat date. A seat ending says nothing about whether the
account still exists, so `cy` above correctly stays `unknown`. The JSON carries
`user_revoked_date_source` (`account_deprovision`, or the audit action that supplied the date) so one
column holding two different facts stays auditable; the CSV keeps the single date column.

Both sources are bounded by `AUDIT_LOOKBACK_DAYS` against a 180-day retention ceiling, and neither is
guessed: an ending older than the lookback, or an audit log that could not be read, leaves the field
blank beside a status that already knows the licence has gone. This is still not the same question as
the licence-end column below, which is about a cancellation the seats API says is *scheduled*.

The seats API reports a pending cancellation as the end of the **current billing cycle** — for
monthly billing, the last day of the month you run the report in. Against a past window that date
belongs to a different month, so the licence-end column marks it: `2026-08-31 (after window)`. A
cancellation that genuinely falls inside the window is shown plainly. The two are different
questions: `seat_status` asks whether the cancellation is still ahead of *today*, the column marks
whether the date falls inside the *reported window*. Neither changes `licensed_days`, which is
always clamped to the window.

### Where the licence came from

A Copilot seat is granted either by an **organisation** or by an **enterprise team**, and the
`assigned_by` column says which — one field, prefixed so the name is never ambiguous:

```csv
…,rows,organizations,assigned_by,plan_type,…
ana,…,acme-eng,org:acme-eng,enterprise,…
bo,…,,ent_team:Payments,enterprise,…
dee,…,,,enterprise,…              ← nothing could say
```

Somebody attributed to several enterprise teams gets each one prefixed
(`ent_team:platform; ent_team:Payments`), so every value in the field parses the same way. The JSON
and the API keep the three underlying fields as well — `license_source` (the name),
`license_source_type` (`organization` or `enterprise_team`) and `license_source_origin` (which piece
of evidence decided it). First match wins:

| Order | Evidence | `license_source_origin` |
| --- | --- | --- |
| 1 | The organisation **billed** for the seat — the Copilot seat's `organization`, or the licence export's organization column | `granting_org` |
| 2 | The local enterprise team list, which the enterprise keeps as its source of truth | `team_list` |
| 3 | The seat's own `assigning_team`, when it names an *enterprise* team | `assigning_team` |
| 4 | A `copilot.cfb_seat_added` audit event's `seat_assignment` payload | `audit_log` |
| — | Nothing could say: the column is left **blank** rather than guessed | *(empty)* |

Only the organisation that granted the seat competes here. The separate `organizations` column keeps
its meaning — every organisation the person belongs to — and would otherwise mask every enterprise
team, since a team-licensed person is usually an organisation member too.

The team list is written to `out/identity/enterprise-teams-<enterprise>.json` and **reused without
calling the API again**, because membership changes far more slowly than usage does and listing it
costs one request per team. Re-read it with `ENTERPRISE_TEAMS_REFRESH=true`,
`--refresh-enterprise-teams`, or the **Re-read the enterprise team list** checkbox; the run warns
whenever it is working from the snapshot, naming the date it was captured.

> These two endpoints need a **classic** PAT with `read:enterprise` and reject fine-grained tokens,
> which is a different credential from the billing permission the rest of the tool runs on. If the
> token cannot read them the run warns and carries on, and team-granted licences fall back to the
> seat payload or the audit log. Turn the whole source off with `ENTERPRISE_TEAMS=false` or
> `--no-enterprise-teams`.

A raw seat snapshot is written to `out/identity/seats-<enterprise>-<date>.json` on every run.
The seats API is a point-in-time view, so these snapshots are what let you reconstruct a roster
for a month you did not have the tool running. If you need to backfill further, the enterprise
audit log carries `copilot.cfb_seat_added`, `copilot.cfb_seat_assignment_created`,
`copilot.cfb_seat_assignment_unassigned` and `copilot.cfb_seat_cancelled` — walk them backwards
from today's roster. The tool reads `copilot.cfb_seat_added` to attribute a licence to an enterprise
team, and `copilot.cfb_seat_assignment_unassigned` to date a licence that has ended, but it does not
reconstruct seat history from them. Enterprise audit retention is **180 days**, so start snapshotting
now.

The roster costs one extra export plus a few paginated reads. Turn it off with
`INCLUDE_ROSTER=false`, the **Include licence holders with no usage** checkbox, or `--no-roster`.
Individual sources degrade independently: if the token cannot read seats, the licence export alone
still produces a roster, and a warning says which source was missing.

## The CLI

Same setup as above, then call the venv's Python directly — no activation needed.

**macOS / Linux** — `.venv/bin/python -m app.cli …`
**Windows** — `.venv\Scripts\python -m app.cli …`

```bash
# per-day table to stdout
.venv/bin/python -m app.cli --enterprise ACME --start 2026-07-01 --end 2026-07-28

# broken down by org and model, written to CSV
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-28 \
  --group-by organization,model --format csv --out out/ai-credits.csv

# one org only, as JSON
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 -f organization=acme-eng --format json

# raw report rows, unaggregated
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --raw --format csv --out out/raw.csv

# every licence holder for July, including the ones who used nothing
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 --users

# just the wasted licences, as CSV for reclaim
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 \
  --users --user-status inactive --format csv --out out/idle-licences.csv

# seats still billed to accounts that have been deprovisioned
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 \
  --users --account-status deprovisioned

# the same, after re-reading enterprise team membership from the API
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 \
  --users --refresh-enterprise-teams

# the same run with every HTTP call recorded in a log file
.venv/bin/python -m app.cli -e ACME -s 2026-07-01 --log-file out/logs/run.log --log-level DEBUG
```

The same commands on Windows — everything after the interpreter is identical; only line
continuation differs (backtick instead of `\`, and Command Prompt uses `^`):

```
.venv\Scripts\python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-28 --group-by organization,model --format csv --out out/ai-credits.csv
```

| Flag | Meaning |
| --- | --- |
| `-e, --enterprise` | Enterprise slug (required) |
| `-s, --start` / `--end` | ISO dates; `--end` defaults to today (UTC) |
| `--mode` | `auto` (default), `range`, `per-day` |
| `-c, --concurrency` | Max parallel daily exports (default 2) |
| `-g, --group-by` | Comma-separated dimension columns |
| `-f, --filter` | `column=value`, repeatable, case-insensitive substring match |
| `--format` | `table` (default), `csv`, `json` |
| `--users` | Per-user licence roster instead of the per-day rollup |
| `--seat-status` | With `--users`: keep only `active`, `pending_cancellation`, `revoked`, `inactive`, `none` (comma-separated) |
| `--user-status` | With `--users`: keep only `active`, `inactive` (comma-separated) |
| `--account-status` | With `--users`: keep only `active`, `deprovisioned`, `unknown` (comma-separated) |
| `--no-roster` | Skip the licence roster entirely (usage-only, one export) |
| `--no-enterprise-teams` | Skip the enterprise team list, leaving team-granted licences unattributed |
| `--refresh-enterprise-teams` | Re-read the enterprise team list from the API instead of the local copy |
| `-o, --out` | Write to a file instead of stdout |
| `--raw` | Emit the raw report rows instead of the rollup |
| `--no-reuse` / `--no-cache` | Always create a fresh export / ignore the local cache |
| `-q, --quiet` | Silence progress output |

Progress goes to stderr and data to stdout, so `... --format csv > report.csv` works. Exit codes:
`0` success, `1` API/report failure, `2` bad input, `130` interrupted.

> On **Windows PowerShell 5.1**, `>` writes UTF‑16 files, which Excel mis-reads. Prefer `--out
> report.csv` (always UTF‑8), or use PowerShell 7+.

## How the per-day breakdown is produced

| Mode | Behaviour |
| --- | --- |
| `auto` *(default)* | One export for the whole range. If its rows carry a usable per-row date, aggregate locally — a single API round trip. If they don't (no date column, or every row lands on one date across a multi-day range), automatically fall back to one export per day. |
| `range` | Always one export; never fan out. |
| `per-day` | Always one export per day. Slowest and most API-heavy, but guarantees day attribution. |

Fallbacks are reported as a warning banner in the UI and on stderr in the CLI, so you always know
which path produced the numbers.

## Rate limiting

Every request goes through one shared limiter, so a limit hit by any worker slows down all of them:

- **Pacing** — a minimum interval between requests, and a longer one between export creations
  (the expensive calls). Defaults: `REQUEST_MIN_INTERVAL=0.15s`, `CREATE_MIN_INTERVAL=1.0s`.
- **Bounded concurrency** — at most `MAX_CONCURRENCY` daily exports in flight (default 2).
- **Primary limits** — `x-ratelimit-remaining` is tracked continuously; when it drops to
  `RATE_LIMIT_FLOOR` (default 25) everything parks until `x-ratelimit-reset`.
- **Secondary limits** — `403`/`429` responses honour `retry-after` exactly; without that header,
  exponential backoff with full jitter is used instead.
- **Transient failures** — `408/5xx`, timeouts and connection errors retry up to `MAX_RETRIES`.
- **Budget savers** — before creating an export the tool looks for an already-`completed` export
  with the same type and range and reuses it, and downloaded rows are cached under `out/cache/`.
  Both are on by default and can be turned off per run.

Everything the limiter does is streamed to the UI log and the CLI's stderr, so waits are never
silent.

## Configuration

All optional except the token; see `.env.example`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `GITHUB_TOKEN` | — | Enterprise admin / billing manager token |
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
| `CACHE_ENABLED` | `true` | Cache downloaded rows in `out/cache/` |
| `INCLUDE_ROSTER` | `true` | Build the licence roster so idle licence holders appear |
| `LICENSE_REPORT` | `true` | Request the `detailed` export and read its Copilot licence rows |
| `SEAT_ROSTER` | `true` | Read the live Copilot seat roster |
| `CONSUMED_LICENSES` | `true` | Read consumed licences for the SAML NameID |
| `AUDIT_LOG` | `true` | Read the enterprise audit log to resolve rewritten logins (needs `read:audit_log`) |
| `AUDIT_LOOKBACK_DAYS` | `180` | How far back to read the audit log; retention caps it at 180 |
| `ENTERPRISE_TEAMS` | `true` | Build the enterprise team list so a team-granted licence can be named (needs a **classic** token with `read:enterprise`) |
| `ENTERPRISE_TEAMS_REFRESH` | `false` | Re-read the team list from the API instead of `out/identity/enterprise-teams-<enterprise>.json` |
| `LEDGER_ENABLED` | `true` | Persist the identity ledger in `out/identity/` |
| `LOG_ENABLED` | `true` | Write the detailed step log to disk |
| `LOG_DIR` | `out/logs` | Where log files go (relative paths resolve from the repo root) |
| `LOG_FILE` | `app.log` | Name of the shared log file inside `LOG_DIR` |
| `LOG_LEVEL` | `INFO` | Lowest level that is logged at all (`DEBUG` adds every HTTP call) |
| `LOG_FILE_LEVEL` | `DEBUG` | Lowest level the file handler keeps |
| `LOG_JOB_FILES` | `true` | Also write one log file per job under `out/logs/jobs/` |
| `LOG_JOB_KEEP` | `50` | How many per-job log files to keep before pruning the oldest (`0` disables pruning) |
| `LOG_CONSOLE` / `LOG_CONSOLE_LEVEL` | `false` / `WARNING` | Mirror the log to stderr |
| `LOG_JSON` | `false` | Emit JSON lines instead of text |
| `LOG_MAX_BYTES` / `LOG_BACKUP_COUNT` | `5000000` / `5` | Rotation size and how many old files to keep |

## Logs

Every step is written to a log file: each HTTP request and response with its status and duration,
each export create/reuse/poll/download/parse, cache hits, rate limit pauses and retries, each
roster source, the aggregation, and the job lifecycle.

```
out/logs/app.log            everything from this process, rotated by size
out/logs/jobs/<job_id>.log  just the steps of one run
```

A line looks like this:

```
2026-07-30 13:30:19.412 INFO    app.reports      job=f6bed808efe2 export parsed | label=2026-07-01 report_id=8986495a rows=1240 columns=9
```

Tokens and pre-signed download signatures are scrubbed before anything is written — including inside
tracebacks, which are rendered late — so a log file is safe to attach to a support thread.

Both files rotate at `LOG_MAX_BYTES`, and the oldest per-job logs are pruned once there are more
than `LOG_JOB_KEEP` of them.

From the UI, **Download full step log** under the activity log gets the file for that run. From the
CLI:

```bash
# default location, plus a one-line pointer on stderr
python -m app.cli -e ACME -s 2026-07-01

# somewhere specific, with every HTTP call
python -m app.cli -e ACME -s 2026-07-01 --log-file ./run.log --log-level DEBUG

# no file at all
python -m app.cli -e ACME -s 2026-07-01 --no-log-file
```

## HTTP API

The UI is a thin client over these endpoints, so you can script against them too.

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
| `GET` | `/api/jobs/{id}/users` | Licence roster joined onto usage (`seat_status=`, `user_status=`, `account_status=`) |
| `GET` | `/api/jobs/{id}/download` | `format=csv\|json`, `raw=true` for unaggregated rows, `view=users` for the roster |
| `GET` | `/api/jobs/{id}/log` | The detailed step log for one run (`lines=N` to tail, `download=true` to save) |
| `GET` | `/api/logs` | List the log files on disk |
| `GET` | `/api/logs/tail?lines=N` | Tail the shared log |

```bash
curl -s -X POST localhost:8000/api/jobs -H 'Content-Type: application/json' \
  -d '{"enterprise":"ACME","start_date":"2026-07-01","end_date":"2026-07-28"}'
```

## Schema detection

The `ai_credit` report's columns are not fully documented and have changed shape before, so nothing
is hard-coded. At runtime the tool infers the date column, the credit/quantity column, the user
column, every summable numeric measure, and every categorical dimension — matching known names
first, then falling back to inspecting the values. The full detected schema and the raw header list
are shown under **Detected schema & exports** in the UI (and in `--format json` output), so an
unexpected schema is visible rather than silently dropped.

## Layout

```
app/
  config.py         settings, date validation
  logging_setup.py  step logging to file, redaction, per-job routing
  ratelimit.py      pacing, primary/secondary limits, backoff
  github_client.py  async HTTP client, retries, artifact downloads
  reports.py        create/reuse/poll/download/parse + disk cache
  roster.py         licence entitlement, the join and the licence source
  identity.py       the identity ledger: one person, however many logins
  audit_log.py      login history and seat grants from the enterprise audit log
  enterprise_teams.py  the local enterprise team list behind "assigned by"
  engine.py         range vs per-day orchestration
  aggregate.py      schema detection, filters, per-day rollup
  jobs.py           job store, progress bus, persistence
  main.py           FastAPI routes + SSE
  cli.py            headless entry point
  static/           the UI (no build step, no dependencies)
tests/              pytest suite against a mocked GitHub API
out/                results, cache, logs and job snapshots (gitignored)
```

## Tests

```bash
.venv/bin/python -m pytest          # macOS / Linux
```

```powershell
.venv\Scripts\python -m pytest         # Windows
```

The suite runs the whole stack against an `httpx.MockTransport` fake of the usage report API —
covering pacing and backoff, `retry-after` handling, polling, failed exports, the per-day fallback,
gzip/zip/CSV/JSON/JSONL parsing, aggregation, the HTTP API, SSE and the CLI. No network access and
no token needed.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `403 Forbidden` | Token isn't an enterprise admin / billing manager, or is missing `manage_billing:enterprise`. |
| `404 Not Found` | Wrong enterprise **slug** — use the value from `github.com/enterprises/<slug>`, not the display name. |
| `still processing after 900s` | Long range on a large enterprise. Raise `POLL_TIMEOUT` or split the range. |
| No rows returned | No AI credit usage in that window, or the range predates AI credit billing. |
| "Falling back to per-day exports" | Expected — the range export had no usable per-row date. |
| Run feels slow | That's the rate limiter pacing export creation. Raise `MAX_CONCURRENCY`, or keep `REUSE_EXISTING`/`CACHE_ENABLED` on for repeat runs. |
| Something failed and the UI message isn't enough | Read `out/logs/jobs/<job_id>.log` (or **Download full step log**) — it has every request, status, duration and retry for that run. |

### Windows specifics

| Symptom | Fix |
| --- | --- |
| `py` / `python` is not recognized | Install Python (`winget install Python.Python.3.12`) and reopen the terminal. |
| `python` opens the Microsoft Store | Use `py -3` instead, or turn off *Settings → Apps → Advanced app settings → App execution aliases → python.exe*. |
| `Activate.ps1 cannot be loaded because running scripts is disabled` | Don't activate — call `.venv\Scripts\python` directly, as shown above. |
| `[Errno 13] Permission denied` creating `.venv` | The folder is in a synced/protected location (OneDrive, Program Files). Move it under `C:\Users\<you>\` and retry. |
| `[WinError 10013]` / port already in use | Something else holds port 8000. Add `--port 8123`. |
| Browser can't reach the UI from another device | Add `--host 0.0.0.0` and approve the Windows Defender firewall prompt. |
| CSV opens as gibberish in Excel | You redirected with `>` in PowerShell 5.1, which writes UTF‑16. Use `--out file.csv` instead. |

---

## Licence

Released under the [MIT License](LICENSE). This project is not affiliated with GitHub.
