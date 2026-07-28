# AI Credit Usage — per-day reports

Pull **AI credit** usage for a GitHub Enterprise Cloud enterprise over any date range and get a
detailed **per-day** breakdown — in a browser UI with live progress, or from the command line.

Built on the [usage report export API](https://docs.github.com/en/enterprise-cloud@latest/rest/billing/usage-reports?apiVersion=2026-03-10)
(`report_type: ai_credit`), which is asynchronous: create an export, poll until it's ready,
download the artifact, parse it. This tool handles that whole dance, including rate limits.

```
┌── UI / CLI ──┐   ┌──────── engine ────────┐   ┌──── GitHub ────┐
│ filters      │──▶│ create → poll → download│──▶│ usage reports │
│ live progress│◀──│ parse → detect → rollup │◀──│ signed blobs  │
└──────────────┘   └────────────────────────┘   └───────────────┘
```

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

> **You need a fine-grained token** (`github_pat_…`). Classic PATs and `gh auth login` tokens are
> rejected by this API — see [Token](#token).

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

> **This API only accepts fine-grained tokens.** Classic PATs (`ghp_…`) and OAuth tokens
> (`gho_…`, which is what `gh auth login` gives you) are rejected regardless of their scopes —
> `manage_billing:enterprise` will not help. The tool checks the token type locally and refuses
> to start rather than letting you hit a confusing 401/403.

**Create the token**

1. Go to <https://github.com/settings/personal-access-tokens/new>.
2. Set **Resource owner** to your enterprise (not your personal account).
3. Under **Permissions → Enterprise**, grant **Enterprise billing: Read-only**.

The result starts with `github_pat_`. Your account must be an **enterprise owner or billing
manager** — without that, the token is valid but the report endpoints return 404.

**Supply it** via `GITHUB_TOKEN` in `.env` (or the environment), or paste it into **Advanced →
Token override** in the UI. The override is held in memory for the request only — never written to
disk, never logged. `GH_TOKEN` is read as a fallback, but note that a `gh auth login` token is an
OAuth token and will be refused.

Setting it in the environment instead of `.env`:

| Shell | Command |
| --- | --- |
| bash / zsh | `export GITHUB_TOKEN=github_pat_xxx` |
| PowerShell (this session) | `$env:GITHUB_TOKEN = 'github_pat_xxx'` |
| PowerShell (persist for your user) | `setx GITHUB_TOKEN github_pat_xxx` — then reopen the terminal |
| Command Prompt | `set GITHUB_TOKEN=github_pat_xxx` |

### How the token check behaves

Detection is by prefix, before any network call:

| Prefix | Type | Result |
| --- | --- | --- |
| `github_pat_` | Fine-grained PAT | ✅ Accepted |
| `ghp_` | Classic PAT | ❌ Blocked with instructions |
| `gho_` | OAuth token (`gh auth login`) | ❌ Blocked with instructions |
| `ghr_` | GitHub App refresh token | ❌ Blocked with instructions |
| `ghu_` / `ghs_` | GitHub App user / installation token | ⚠️ Warned, allowed to try |
| anything else | Unrecognised | ⚠️ Warned, allowed to try |

Where it's enforced: the UI shows the type in the header badge, live under the token override
field, and in a banner; `POST /api/jobs` and `GET /api/exports` return `400` before any job is
queued; the CLI exits `2`; and `engine.collect()` re-checks as a backstop. `/api/health` reports
the type without spending an API call on a token that cannot work.

If GitHub ever starts accepting other token types, set `ALLOW_UNSUPPORTED_TOKEN=true` (or pass
`--allow-unsupported-token`) to skip the local check and let the API decide.

For a `ghe.com` tenant, set `GITHUB_API_URL=https://api.SUBDOMAIN.ghe.com`.

## The UI

**Filters** — enterprise slug, start/end date (plus last 7/30/90 days, this month, last month
presets), collection mode, concurrency, and toggles for reusing existing exports and the local
cache.

**Progress** — a live SSE stream drives the progress bar, current phase, a per-day cell grid in
per-day mode, a rate-limit meter (remaining budget, reset countdown, active pauses, retry count)
and a running activity log. **Cancel** stops a run mid-flight.

**Results** — totals, a per-day bar chart, a per-day table, a group-by selector across every
dimension found in the report (organization, repository, user, model, product, cost center, …),
per-column filters, and CSV/JSON downloads of either the rollup or the raw rows.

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
| `-o, --out` | Write to a file instead of stdout |
| `--raw` | Emit the raw report rows instead of the rollup |
| `--no-reuse` / `--no-cache` | Always create a fresh export / ignore the local cache |
| `--allow-unsupported-token` | Skip the fine-grained token check and try anyway |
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
| `GITHUB_TOKEN` | — | **Fine-grained** token (`github_pat_…`) for an enterprise admin / billing manager |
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
| `ALLOW_UNSUPPORTED_TOKEN` | `false` | Skip the fine-grained token check |

## HTTP API

The UI is a thin client over these endpoints, so you can script against them too.

| Method | Route | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Token status and type, API base, defaults |
| `GET` | `/api/token-check?token=…` | Classify a token locally (no API call) |
| `GET` | `/api/exports?enterprise=…` | List the enterprise's usage report exports |
| `POST` | `/api/jobs` | Start a run |
| `GET` | `/api/jobs` | List jobs in this process |
| `GET` | `/api/jobs/{id}` | Job snapshot |
| `GET` | `/api/jobs/{id}/events` | Server-sent progress events |
| `POST` | `/api/jobs/{id}/cancel` | Cancel a running job |
| `GET` | `/api/jobs/{id}/result` | Aggregated result (`group_by`, `filter_<column>`) |
| `GET` | `/api/jobs/{id}/download` | `format=csv\|json`, `raw=true` for unaggregated rows |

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
  ratelimit.py      pacing, primary/secondary limits, backoff
  github_client.py  async HTTP client, retries, artifact downloads
  reports.py        create/reuse/poll/download/parse + disk cache
  engine.py         range vs per-day orchestration
  aggregate.py      schema detection, filters, per-day rollup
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
| `only accepts fine-grained tokens` | You're using a classic PAT or a `gh auth login` token. Create a fine-grained one — see [Token](#token). |
| `401 Unauthorized` | Token expired, or it's not fine-grained. |
| `403 Forbidden` | The account isn't an enterprise admin / billing manager, or the token lacks *Enterprise billing* (read). |
| `404 Not Found` | Wrong enterprise **slug** — use the value from `github.com/enterprises/<slug>`, not the display name. A fine-grained token whose **resource owner** isn't this enterprise also gives 404. |
| `still processing after 900s` | Long range on a large enterprise. Raise `POLL_TIMEOUT` or split the range. |
| No rows returned | No AI credit usage in that window, or the range predates AI credit billing. |
| "Falling back to per-day exports" | Expected — the range export had no usable per-row date. |
| Run feels slow | That's the rate limiter pacing export creation. Raise `MAX_CONCURRENCY`, or keep `REUSE_EXISTING`/`CACHE_ENABLED` on for repeat runs. |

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
