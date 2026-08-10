# How it works

This tool answers two different questions about GitHub Copilot in an enterprise, from two
different families of API, and joins the answers together:

| Question | Source family | Nature |
| --- | --- | --- |
| **Who consumed AI credits, and how many?** | Usage report exports | Metered — only emits rows for activity that happened |
| **Who held a Copilot licence?** | Entitlement APIs + licence line items | Roster — exists whether or not the person did anything |
| **Where did that licence come from?** | The billed organisation, or the enterprise team list | Provenance — which is where a reclaim conversation has to go |

Asking only the first question is the mistake this tool exists to correct. The `ai_credit` usage
report has no row for a user who held a licence all month and never opened Copilot, so on its own
it can never tell you which licences are being wasted. Everything below is in service of getting a
trustworthy left side for that join, and of keeping a person identifiable across renames and
deprovisioning.

---

## Contents

1. [Module map](#module-map)
2. [Part 1 — the usage side](#part-1--the-usage-side)
3. [Part 2 — the entitlement side](#part-2--the-entitlement-side)
4. [Part 3 — identity resolution](#part-3--identity-resolution)
5. [Part 4 — consolidation](#part-4--consolidation)
6. [Outputs](#outputs)
7. [Logging](#logging)
8. [On-disk state](#on-disk-state)
9. [Failure modes](#failure-modes)
10. [Limits and deliberate tradeoffs](#limits-and-deliberate-tradeoffs)
11. [Token permissions](#token-permissions)

---

## Module map

```
app/
  config.py        Settings (env + per-request overrides), date validation, paths
  logging_setup.py Step logging to file: redaction, per-job routing, timing
  ratelimit.py     Shared pacing, primary + secondary rate limit handling, backoff
  github_client.py Async HTTP with retries; artifact download
  reports.py       The usage report export dance: create -> poll -> download -> parse
  roster.py        Licence roster from four sources, plus where each licence came from
  audit_log.py     Enterprise audit-log reader: rename, external-identity and seat-grant events
  identity.py      The identity ledger: who is who, across renames and SCIM IDs
  enterprise_teams.py  The local enterprise team list: who sits in which enterprise team
  aggregate.py     Schema detection, per-day rollup, and the roster-usage join
  engine.py        Orchestration: collection strategy + roster pass
  jobs.py          In-memory job runner, SSE event bus, disk persistence
  main.py          FastAPI routes + static UI
  cli.py           Headless equivalent
  static/          Dependency-free browser UI
```

The dependency direction is one-way: `main`/`cli` → `jobs` → `engine` → {`reports`, `roster`} →
{`github_client`, `identity`, `audit_log`, `enterprise_teams`} → `ratelimit`/`config`. `aggregate`
is a leaf that everything reads from and nothing in it reaches back out — which is why `roster.py`
imports from `aggregate.py` and never the reverse. `logging_setup` sits below everything and
imports only `config`.

```mermaid
flowchart TD
    UI[UI / CLI] --> JOBS[jobs.py]
    JOBS --> ENG[engine.collect]
    ENG --> REP[reports.fetch_export<br/>ai_credit]
    ENG --> ROS[roster.build_roster]
    ROS --> REP2[reports.fetch_export<br/>detailed]
    ROS --> SEATS[copilot/billing/seats]
    ROS --> LIC[consumed-licenses]
    ROS --> AUD[audit-log]
    ROS --> TEAMS[enterprise teams<br/>local list]
    REP2 --> LED[(identity ledger)]
    SEATS --> LED
    LIC --> LED
    AUD --> LED
    LED --> RST[Roster: SeatRecord per person]
    TEAMS --> SRC[licence source:<br/>org or enterprise team]
    SEATS --> SRC
    AUD --> SRC
    SRC --> RST
    REP --> JOIN[aggregate.user_report]
    RST --> JOIN
    JOIN --> OUT[seat_status x user_status x account_status]
```

---

## Part 1 — the usage side

### The export API is asynchronous

Usage data is not a plain `GET`. You ask GitHub to build an export, poll until it is ready, then
download a pre-signed artifact. All three calls live in `reports.py`.

```
POST /enterprises/{enterprise}/settings/billing/reports
     {"report_type": "ai_credit", "start_date": "2026-07-01",
      "end_date": "2026-07-31", "send_email": false}
  → 202 {"id": "...", "status": "processing", "download_urls": []}

GET  /enterprises/{enterprise}/settings/billing/reports/{id}          ← poll
  → 200 {"status": "completed", "download_urls": ["https://..."]}

GET  /enterprises/{enterprise}/settings/billing/reports               ← list, for reuse
  → 200 {"usage_report_exports": [...]}
```

All requests carry `Accept: application/vnd.github+json` and
`X-GitHub-Api-Version: 2026-03-10` (`config.API_VERSION`).

`report_type` accepts four values. This tool uses two of them:

| Type | Used for | Contains |
| --- | --- | --- |
| `ai_credit` | The usage side | Per-user, per-day, per-model AI credit consumption |
| `detailed` | The entitlement side | All billable line items including Copilot **licence** charges, with `username` |
| `summarized` | not used | Same as detailed without `username` / `workflow_path` |
| `premium_request` | not used | — |

### Polling

`wait_for_export` polls with exponential backoff — `POLL_INITIAL_INTERVAL` (3s) growing by 1.5×
up to `POLL_MAX_INTERVAL` (20s), giving up after `POLL_TIMEOUT` (900s). A `status` of `failed`
raises immediately rather than waiting out the timeout.

### Downloading

`download_urls` are pre-signed blob URLs. Some object stores **reject** a request carrying an
`Authorization` header, so `GitHubClient.download` tries anonymously first and only retries with
credentials on a 401/403.

### Parsing

The artifact format is not guaranteed, so `parse_payloads` sniffs rather than assumes:

- **Container** — gzip (`\x1f\x8b`), zip (`PK\x03\x04`, each member parsed separately), or raw.
- **Body** — a JSON array, a JSON object (unwrapped by looking for `usageItems`, `usage_items`,
  `items`, `data`, `rows`, `records`, `usage`), JSON Lines, or CSV.

Keys are stripped of whitespace and BOM. The ordered union of headers across every file is kept
alongside the rows, so nothing is silently dropped when a new column appears.

### Schema detection

Column names in this report have changed before, so `aggregate.detect_schema` discovers them at
runtime rather than hard-coding. Names are normalised (lowercased, non-alphanumerics stripped)
before comparison, so `Unit Type`, `unit_type` and `unitType` are the same thing.

| Role | How it is found |
| --- | --- |
| **date** | A candidate name (`date`, `usage_date`, `day`, `timestamp`, …) that actually parses as a date in the sample; otherwise the first column where every sampled value parses as a date |
| **credit** | The best-named numeric column (`ai_credits`, `credits`, `quantity`, `net_amount`, …), else the first summable numeric column |
| **measures** | Every fully-numeric column, minus a deny-list of things that are meaningless to sum (`unit_price`, `rate`, `multiplier`, `id`) |
| **dimensions** | Non-numeric columns with low cardinality, or a known dimension name; known names are listed first so the UI offers useful group-by options |
| **user** | The best-named dimension (`username`, `user`, `login`, `actor`, `email`) |

Dates are parsed leniently: ISO, ISO datetime with `Z`, `MM/DD/YYYY`, `DD/MM/YYYY`, `YYYY/MM/DD`,
`DD-Mon-YYYY`, `Mon DD, YYYY`, `YYYYMMDD`, and 10/13-digit epochs. Numbers tolerate currency
symbols, thousands separators and accounting-style `(123)` negatives.

### Collection strategy

`engine.collect` supports three modes, because the export does not always carry a usable per-row
date:

| Mode | Behaviour |
| --- | --- |
| `auto` *(default)* | One export for the range. Aggregate locally if the rows carry a usable date; otherwise fall back to one export per day |
| `range` | Always one export, never fan out |
| `per-day` | Always one export per day |

`_needs_per_day` triggers the fallback when there is no date column at all, or when every row
collapses onto a single date across a multi-day range. In per-day mode each day's rows are tagged
with `__date` so they attribute correctly even with no date column, and failures are collected
per-day rather than aborting the run.

### Rate limiting

One `RateLimiter` is shared by every request in a job, so a 403 seen by one worker parks all of
them. It handles three separate concerns:

- **Pacing** — a minimum interval between any two requests (`REQUEST_MIN_INTERVAL`, 0.15s) and a
  longer one between export creations (`CREATE_MIN_INTERVAL`, 1.0s), plus a concurrency semaphore.
- **Primary limits** — reads `x-ratelimit-remaining` / `x-ratelimit-reset` from every response and
  proactively parks all callers until the reset when remaining drops to `RATE_LIMIT_FLOOR` (25).
- **Secondary limits** — honours `retry-after` on 403/429, and treats a 403 whose body mentions a
  rate limit as one. Everything else in `{408, 429, 500, 502, 503, 504}` gets jittered exponential
  backoff up to `MAX_RETRIES`.

Every pause and retry is emitted as an event, which is what drives the live rate-limit meter.

### Caching

Parsed rows are cached on disk under a key of
`sha256(api_url | enterprise | report_type | start | end)`. **`report_type` is part of the key** —
without it a `detailed` export would be served from an `ai_credit` cache entry for the same window.
Separately, `REUSE_EXISTING` will adopt an already-completed export on GitHub's side that matches
the same type and exact range, avoiding a rebuild entirely.

---

## Part 2 — the entitlement side

`roster.build_roster` consults four sources in order, then a fifth that says where each licence came
from. Each one is independently switchable and independently failure-tolerant.

### 1. The `detailed` export — historical licence rows

This is the only source that is both **per-user** and **retrospective**, so it is the only one that
can answer "who held a seat *last* month". It is fetched through the same
`reports.fetch_export` machinery, just with `report_type="detailed"`.

Rows look like:

```
date, product, sku, quantity, unit_type, gross_amount, discount_amount,
net_amount, username, organization, repository, cost_center_name, workflow_path
```

Both Copilot licences and Copilot AI-credit consumption appear here under `product: copilot`, so
they have to be told apart. `is_copilot_license_row` applies a deny-list before an allow-list, so a
usage row can never be miscounted as a seat and inflate the roster:

```python
if "copilot" not in blob:                              return False   # product+sku+unit_type
if any(h in sku or h in unit for h in _USAGE_HINTS):   return False   # credit, premiumrequest, token…
return any(h in blob for h in _LICENCE_HINTS) or sku.startswith("copilot")
                                                                      # seat, licen, subscription, usermonth
```

From the matching rows it derives, per user: the set of distinct `date` values, the summed
`net_amount` (→ `license_cost`), and the billed `organization`. Because a seat shared
across organisations is billed once, the `organization` column here is also how you find out *which*
org was charged for a given user.

The day *set* is what is carried on the record (`SeatRecord.licensed_day_set`), not a count.
`licensed_days` is derived from it only once the roster has settled. This matters because one person
routinely arrives as two records — the licence export knows a login, the seat roster knows the
numeric ID — and reconciliation has to **union** their licensed days. Collapsing to a count early
and combining with `max()` made two disjoint licensed periods compete instead of add up, which is
how `active_days` came to exceed `licensed_days`.

**31-day cap.** GitHub limits the detailed report to 31 days. Longer ranges skip this source with an
explicit warning rather than failing, and fall back to the live seat roster. This is why the UI
selects one calendar month at a time.

### 2. Copilot seats — the live roster and the stable ID

```
GET /enterprises/{enterprise}/copilot/billing/seats?per_page=100&page=N
  → {"total_seats": 512,
     "seats": [{
       "assignee": {"login": "ana", "id": 12345, "node_id": "U_…"},
       "organization": {"login": "acme-eng"},
       "assigning_team": {...},
       "plan_type": "enterprise",
       "created_at": "2026-06-15T00:00:00Z",
       "pending_cancellation_date": null,
       "last_activity_at": "2026-07-28T10:12:00Z",
       "last_activity_editor": "vscode"}]}
```

Authoritative for *now*, and the source of `assignee.id` — the immutable numeric user ID that the
whole identity ledger hangs off. It also supplies plan, seat start date, pending cancellation and
last activity.

Because it is a *right now* view, it is filtered against the report window before it is allowed to
confer entitlement. A seat assigned after the window closed, or cancelled before it opened, held no
licence during the window and is not counted as a licence holder for it — otherwise reporting a past
month through today's roster would count every seat assigned since, inflating the licence count by
every joiner in between. Those seats are still fed to the identity ledger, because the identity is
useful even when the entitlement is not, and the run raises a warning naming how many were skipped.

For anyone the licence export did not cover, `licensed_days` is computed from the seat window
intersected with the report window:

```python
first = max(window_start, seat_created_at or window_start)
last  = min(window_end,   pending_cancellation_date or window_end)
days  = max(0, (last - first).days + 1)
```

**Pending cancellation is a billing-cycle boundary, not a window event.** A seat marked for
cancellation reports the end of the *current* billing cycle — for monthly billing, the last day of
the month the report is run in. So a report for a past month would otherwise print `2026-08-31`
against July and read as a licence that ended inside it. The date is stored as a plain date (the API
returns a timestamp) and carried in one column, `pending_cancellation_date`; the per-user report adds
`pending_cancellation_after_window` when it falls beyond `window_end`, and the users CSV and the
browser table render that as `2026-08-31 (after window)`. The arithmetic above is unaffected — the
`min` already clamped it — so this changes what is *reported*, never what is counted. JSON consumers
keep the plain ISO date plus the boolean.

Every run also writes a raw snapshot to `out/identity/seats-<slug>-<date>.json`. The seats API is a
point-in-time view with no history, so these snapshots are what make past months reconstructable
later.

### 3. Consumed licences — the IdP identity

```
GET /enterprises/{enterprise}/consumed-licenses?per_page=100&page=N
  → {"total_seats_consumed": 480, "total_seats_purchased": 500,
     "users": [{
       "github_com_login": "ana",
       "github_com_name": "Ana Diaz",
       "github_com_saml_name_id": "ana@acme.com",          ← survives a login change
       "github_com_verified_domain_emails": ["ana@acme.com"],
       "github_com_member_roles": ["acme-eng:Member"],     ← org parsed off the prefix
       "license_type": "..."}]}
```

Used purely for identity enrichment. `github_com_saml_name_id` is the IdP identity, which persists
across a GitHub login rename and is therefore a bridge back to a person whose handle has changed.

### 4. Audit log — the login-history bridge

```
GET /enterprises/{enterprise}/audit-log
      ?phrase=action:user.rename created:>=2026-02-01&per_page=100
  → [{
       "@timestamp": 1782205486736,
       "action": "user.rename",
       "old_login": "Subhra-10834188_LTIMGHCE",             ← the handle old reports embedded
       "user":     "aa2bbd3898b8910656bb0eaadd1c25_LTIMGHCE", ← the handle it became
       "user_id":  238008493,                               ← immutable anchor
       "external_identity_nameid": null,
       "external_identity_username": "subhra@example.com"}]
```

Four actions are pulled, each as its own query: `user.rename`, `external_identity.provision`,
`external_identity.deprovision` and `external_identity.update`. Events are sorted oldest-first
before being fed to the ledger, so "latest observation wins" holds for name and active state — and
for `deprovisioned_at`, the day a deprovision happened, read off the same `@timestamp`.

Three properties of this endpoint shape the implementation:

- **`created:` is mandatory in practice.** Without it the API silently returns only the last
  three months, against a 180-day retention ceiling. `AUDIT_LOOKBACK_DAYS` (default and maximum
  180) is rendered into every phrase.
- **Pagination is cursor-based**, via a `Link: <…&after=…>; rel="next"` header rather than
  `page=N`, so `_paginate` cannot be reused. `httpx.Response.links` parses it and
  `GitHubClient.url()` passes the absolute cursor URL through unchanged.
- **The scope is different.** `read:audit_log` is not implied by `manage_billing:enterprise`,
  so a token that works everywhere else may 403 here. Each action is fetched independently and
  a failure downgrades to a warning; the roster is still produced without login history.

This is the source that makes a deprovisioned or renamed user traceable. Unlike the seats and
SCIM views, which describe who exists *now*, a rename event records what a login **used to be** —
which is precisely what a months-old usage report needs.

### 5. Enterprise teams — where the licence came from

The four sources above answer *whether* somebody held a licence. A fifth answers *where it came
from*, because a Copilot seat is granted either by an organisation or by an **enterprise team**, and
"assigned by" is a reclaim question: you cancel a seat wherever it was granted.

```
GET /enterprises/{enterprise}/teams                        → [{id, name, slug: "ent:platform", …}]
GET /enterprises/{enterprise}/teams/{slug}/memberships      → [{login, id, …}]
```

`enterprise_teams.py` folds the two into one map keyed by numeric user ID *and* by lowercased login,
persists it at `out/identity/enterprise-teams-<enterprise>.json`, and **reads it back on subsequent
runs without calling the API again**. Membership changes far more slowly than usage does and listing
it costs one request per team, so cache-first is the right default; `ENTERPRISE_TEAMS_REFRESH` /
`--refresh-enterprise-teams` forces a re-read, and every run that works from the snapshot warns and
names the date it was captured, so nobody reads a month-old membership as today's.

Two constraints shape it:

- **A different credential again.** These endpoints need a *classic* PAT with `read:enterprise` and
  reject fine-grained tokens outright. A refusal degrades to a warning; team-granted licences then
  fall back to the seat payload or the audit log.
- **Team membership does not mint identities.** Members are matched to existing roster records by
  user ID, then by login and its ledger aliases, but they are never fed to the ledger as
  observations. Membership is evidence about *entitlement*, not a new sighting of a person, and
  observing every member of every team would fill the ledger with people who hold no licence.

`copilot.cfb_seat_added` is the last resort, read through the same audit-log machinery. Its
`seat_assignment` payload is not contractual — it arrives nested, JSON-encoded, or flattened — so
`team_from_seat_event` walks whatever it is given and keeps only what is unambiguously an
*enterprise* team: the `ent:` slug prefix GitHub gives every enterprise team, or an explicit
enterprise type marker beside the name. Anything else returns `""`. The query is skipped entirely
unless at least one record is still unattributed after the cheaper sources, because it is a full
paginated audit read.

### The order of precedence

`_settle_license_source` runs once, after reconciliation, and takes the first match:

| Order | Evidence | `license_source_origin` |
| --- | --- | --- |
| 1 | The organisation billed for the seat: `seat.organization.login`, or the licence export's `organization` column | `granting_org` |
| 2 | The local enterprise team list | `team_list` |
| 3 | `seat.assigning_team`, when it is an enterprise team | `assigning_team` |
| 4 | `copilot.cfb_seat_added` | `audit_log` |
| — | Nothing qualified → blank | *(empty)* |

Only the **granting** organisation competes. `SeatRecord.organizations` — every organisation the
person belongs to, partly built from consumed-licences member roles — deliberately does not feed
this: a team-licensed person is usually an organisation member too, so using membership here would
mask every enterprise team in the enterprise. That is why `license_org` is a separate field
populated by exactly two sources.

An organisation team appearing as `assigning_team` is ignored rather than reported, because rung 1
already answers for it and outranks it anyway.

Nothing is invented at the bottom of the ladder. A person no source can place is left blank, because
a wrong attribution sends a reclaim conversation to the wrong team, which is worse than an admitted
gap. The audit log's 180-day retention makes this a real case: a seat granted a year ago through a
team that has since been deleted has no surviving evidence anywhere.

### Pagination guard

`_paginate` walks `page=1,2,3…` until a short page, capped at `MAX_PAGES` (200) × `PER_PAGE` (100)
= 20,000 records, so a pathological response cannot loop forever.

---

## Part 3 — identity resolution

### Why a login is not a key

Three separate things break login-based joins:

1. **Renames** — a user changes their handle; old reports keep the old one.
2. **Deprovisioning** — an EMU account's login is replaced by an opaque SCIM identifier, orphaning
   every row generated afterwards.
3. **Recycling** — a released handle is reassigned to a new joiner, so the same string means two
   different people at different times.

The stable identifiers are the numeric GitHub user ID, the SAML NameID and the SCIM ID. The ledger
(`identity.py`) is keyed on those and persists to `out/identity/ledger-<slug>.json`.

### The record

```python
Identity(user_id, login, name, saml_name_id, scim_id, scim_external_id,
         emails, aliases, organizations, active, deprovisioned_at, sources,
         first_seen, last_seen)
```

`aliases` accumulates every login ever seen for that person, which is what makes a historical
report row resolvable years later.

`deprovisioned_at` qualifies `active` rather than standing alone: it holds the day a
`external_identity.deprovision` event fired, as a UTC `YYYY-MM-DD`, and a later provision clears
it. It is what the per-user report's `user_revoked_date` column carries.

`Identity.key` is the first present of `id:{user_id}` → `saml:` → `scim:{externalId}` →
`scimid:` → `login:`. It can **upgrade** when a stronger identifier is learned later, so records get
re-keyed as evidence arrives.

### Lookup is tiered

`resolve()` consults an alias index built in four tiers, weakest first, where a later tier displaces
an earlier one:

```
email  <  former login (aliases)  <  current login  <  strong identifier
```

That ordering is what stops a departed user's stale alias out-ranking the current holder of a
recycled handle — otherwise a new joiner's credits get billed to whoever had the handle before them.

`resolve()` also has a forgiving fallback that matches an email local part (`dee@acme.com` → `dee`),
which is useful for a human searching the UI. Merging deliberately passes `strict=True` to skip it,
because a guess is fine for a lookup and unacceptable for fusing two records.

### The merge rule

`_conflicts` decides whether two records are different people:

```python
if both carry user_id:  return user_ids differ        # immutable, decisive both ways
for field in (saml_name_id, scim_external_id, scim_id):
    if both present and equal:  return False          # agreement wins outright
    if both present:            disagreements += 1
return disagreements > 0
```

**Agreement beats disagreement**, because identifiers get re-issued but are never held by two people
at once. A user whose SAML NameID changed in a domain migration still matches on their SCIM ID.

**A login gets no vote at all.** It is tempting to treat a shared *current* login as proof of
sameness — GitHub only lets one account hold a handle at a time — but this ledger holds *history*,
and a departed user's record keeps its login claim forever. A recycled handle is therefore
indistinguishable from a re-issued identity, so the login is not admitted as evidence.

This buys an invariant that `_insert` relies on: **two records can only collide on a key by agreeing
on the field that key is built from, and agreement never conflicts** — so a key collision always
means "same person" and is safe to absorb rather than overwrite. There is an exhaustive test over
every combination of the strong fields asserting no key-equal pair conflicts.

`observe()` collects *all* records an observation links to and merges them into one survivor, since
a single observation can be the bridge between records minted separately when neither was yet
linkable. It drops any candidate that conflicts with an already-accepted one, because a weak match
on two mutually-contradicting records proves nothing.

### Performance

`observe()` has a fast path that only touches the index incrementally, taken when nothing was
removed, no key moved and no login was freed. Rebuilds are reserved for those three rare cases.
Without it every observation rescanned the store, which made a roster pass quadratic. A full
matching pass over a 50,000-identity ledger takes ~0.4s.

---

## Part 4 — consolidation

`aggregate.user_report` performs the join. It is a **LEFT JOIN from the roster onto usage**, which
is the whole point: the roster decides who appears, usage only decides what their number is.

**Step 1 — bucket usage by resolved identity.** For each usage row, the username is resolved through
the ledger *before* being used as a key:

```python
identity = ledger.resolve(raw_login)
key = identity.key if identity else f"login:{raw_login.lower()}"
```

That single line is what reconnects `7f3c9d2a-…` to a real person. Credits, row counts, distinct
active days and every detected measure accumulate per key.

**Step 2 — emit one entry per roster seat**, attaching its usage bucket if there is one, then emit
any usage bucket with no matching seat.

**Step 3 — classify, on three axes rather than one.** A single `status` field used to answer three
different questions at once, so it could not express the combination that matters most: a licence
that is scheduled to stop, held by someone consuming nothing. The three are now derived
independently.

`seat_status` — **what happened to the licence:**

| Value | Meaning | Rule |
| --- | --- | --- |
| `active` | Held for the window, nothing scheduled | Licensed, no cancellation date, and either on the live seat roster or the seat roster was never read |
| `pending_cancellation` | Held, but scheduled to stop | Licensed, with a `pending_cancellation_date` still in the future |
| `revoked` | Licensed then, gone now | A cancellation date that has already passed, **or** a person the live seat roster no longer carries |
| `inactive` | A roster record covering no day of the window | In `roster.seats` but `licensed_days == 0` |
| `none` | No licence record at all | Usage with nothing on the entitlement side |

`revoked` is deliberately *not* inferred from a licence-export day set that stops early: a partial
export would be indistinguishable from a real revocation. A licence that lapsed mid-window shows up
instead as `unlicensed_active_days`, wherever the person kept spending after it.

`pending_cancellation` and `pending_cancellation_after_window` measure the same date against two
different axes and are not interchangeable. `seat_status` asks whether the cancellation is still
ahead of *today* — the question "is this seat still going to stop"; the reported column asks whether
it falls inside the *reported window* — the question "does this date belong to the month I am
reading". A July report run in August routinely shows both: `pending_cancellation`, dated
`2026-08-31 (after window)`.

The "not on the live seat roster" half of `revoked` needs `roster.sources` as well as the record —
absence is only evidence when the seats API was actually read. When it was not, the entry stays
`active` rather than claiming a revocation nobody checked.

`user_status` — **what the person did in the window:**

| Value | Meaning |
| --- | --- |
| `active` | Consumed credits |
| `inactive` | Consumed nothing — with a licence, this is the reclaim list |

`account_status` — **whether the account still exists**, from `identity.active`, which the audit
log sets from `external_identity.provision` / `external_identity.deprovision`:

| Value | Meaning |
| --- | --- |
| `active` | Provisioned in the IdP, **or** holding a live Copilot seat with no deprovision on record |
| `deprovisioned` | The person has left, or their access was removed |
| `unknown` | No evidence either way, including when the audit log could not be read |

Those events only fire at provision and deprovision time, and the audit log is only read back as
far as `AUDIT_LOOKBACK_DAYS`, so everybody who joined before that generates nothing at all. Holding
a live seat is the standing evidence that fills the gap: the seats API resolved an assignee for them
today, so the account exists. A positive deprovision event still wins over it — that pairing, a live
seat billed to an account that has gone, is the whole reason the column is here.

`unknown` remains for anyone with neither kind of evidence, and for *every* user when the audit log
could not be read at all. Reading it needs `read:audit_log`, a different scope from the billing
permission the rest of the tool runs on, and it degrades to a warning when refused. With nothing
able to contradict it, a live seat proves nothing, and a silent `active` there would turn a missing
scope into a claim that nobody has left.

`account_status: deprovisioned` alongside `seat_status: active` is the sharpest finding the tool can
produce — a live, billed seat belonging to an account that no longer exists — so it gets its own
total and its own warning.

`user_revoked_date` dates that finding, and one column carries two facts that answer the same
practical question — "when did this stop?" — from opposite ends:

| Precedence | Evidence | What ended |
| --- | --- | --- |
| 1 | `external_identity.deprovision` → `identity.deprovisioned_at` | the **account**, which took the licence with it |
| 2 | `copilot.cfb_seat_assignment_unassigned` → `SeatRecord.seat_revoked_at` | the **seat**, while the account stayed |

The account deprovision wins whenever it has a usable date. It already carries the moment it happened
in `@timestamp` (epoch milliseconds; `created_at` is accepted too), and `identity.from_audit_event`
records it on the ledger as a plain UTC `YYYY-MM-DD` — the time of day is dropped because what a
reader wants from the column is a day. It is kept in lockstep with `identity.active`: set only by a
deprovision, cleared by a later re-provision, because events replay oldest-first and an account that
came back is not in a removed state.

It is also **rare**. Most people never generate an `external_identity` event at all: their seat is
taken away and the account stays, so the report could see the licence was gone and never say when.
`roster._resolve_seat_revocations` closes that gap from the one Copilot removal action that dates the
removal itself, `cfb_seat_assignment_unassigned`, onto `SeatRecord.seat_revoked_at`.

The `cfb_seat_cancelled` and `cfb_seat_cancelled_by_staff` actions are **not** read. They fire when
the billing cycle closes rather than when the seat was taken away, so they date the cycle: everybody
unassigned within one cycle shares a single day. Reading all three and letting the latest win made
one column mean "the day the cycle closed" for whoever happened to generate a cancellation and "the
day the assignment was removed" for everyone else. One action is what makes it mean one thing.

The date comes from the event's `created_at`, tried ahead of `@timestamp`
(`identity.SEAT_REMOVAL_DATE_FIELDS`). Both normally carry the same instant, so the order only
decides the disagreeing case, and it decides it in favour of the field an administrator sees on the
event. `AuditPull.events` is sorted on `@timestamp`, so where one person has several unassignments
the later day is settled by comparing days rather than by taking the tail of that list.

Three deliberate constraints keep the fallback from over-claiming:

* **It is gated on `seat_status == revoked`**, not on the account status. That is also what does the
  clearing: a seat cancelled and later re-granted is back on the live roster, reads `active`, and its
  stale date is dropped — so the four seat-*grant* actions never have to be pulled to contradict a
  removal.
* **`account_status` is untouched.** A seat ending is no evidence about whether the account exists, so
  a filled date sitting beside `unknown` is correct, not a contradiction.
* **Nothing is inferred.** Both sources are bounded by `AUDIT_LOOKBACK_DAYS`, so an ending older than
  the lookback leaves the field blank beside a status that already knows the licence has gone. A seat
  cancelled with no unassignment event is blank for the same reason. It is still not derived from
  `pending_cancellation_date`, which is what the seats API says is *scheduled* rather than what the
  audit log says *happened*.

`user_revoked_date_source` names which evidence won (`account_deprovision`, or the audit action
itself). It is JSON-only: the CSV keeps one date column, because a reader who wants the distinction
wants the audit trail behind it too.

The removal action costs a paginated read, so it is skipped unless a seat could actually read as
revoked — the live seat roster was read, or some record carries a pending cancellation. Failure
degrades to a warning like every other roster source. `identity.py` is deliberately not involved: a
seat ending is not an identity fact, and keeping seat lifecycle out of the persisted, HR-adjacent
ledger is what preserves the `active` / `deprovisioned_at` lockstep above.

"Held a licence" means *during the reported window*, not *today*: a roster record only counts as
licensed if it covers at least one day of the window (`licensed_days > 0`), and a record that
covers none of it and consumed nothing in it is not a row in a report about that window at all.

`active_days` is clamped to the same window as `licensed_days`, so a usage row the export returns
just outside the requested range cannot lift one above the other; those rows are counted in
`out_of_window_rows` and reported as a warning. What remains — a licensed user active on days their
licence does not cover — is real, not arithmetic, and is reported per user as
`unlicensed_active_days` (a licence removed mid-window, or usage that needed no seat).

Each entry carries identity provenance alongside the numbers — `report_login` (what the export
actually said), `identity_resolved` (whether that differed from the canonical login), `aliases`,
`saml_name_id`, `scim_external_id` — so a row shown under a different name than the report used can
be audited rather than taken on faith. It carries licence provenance too: `license_source`,
`license_source_type` and `license_source_origin`, settled by
[the order of precedence](#the-order-of-precedence), plus `assigned_by` — the first two folded into
one prefixed field (`org:acme-eng`, `ent_team:Payments`) because a spreadsheet column holding bare
names cannot say which kind of thing it is naming. That is the only form the CSV carries; the JSON
keeps all four.

Totals include `licensed`, `licensed_active`, `licensed_inactive`, `unlicensed_active`,
`licensed_deprovisioned` and `identities_resolved`, plus a full breakdown per axis in
`seat_status_counts`, `user_status_counts`, `account_status_counts` and `license_source_counts`.

### Reconciliation

Because ledger merges can happen *after* seat records were created, `Roster.reconcile()` runs at the
end of the roster pass: it re-resolves every seat record through the ledger, collapses records that
now map to one person (**union** of licensed days, sum of `license_cost`, union of orgs and sources)
and re-keys the store. Without it, a person seen first in the licence export without a numeric ID and
again in the seat roster with one would appear twice.

The licence source is settled *after* reconciliation, for the same reason: it has to see one whole
record per person, with the user ID and the login the ledger finally settled on, or a renamed person
would be looked up in the team list under a handle they no longer wear.

Finally, any handle claimed by more than one identity is surfaced as a roster warning — the visible
symptom of the one ambiguity the ledger refuses to guess at.

---

## Outputs

### HTTP

| Method | Route | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Token status, API base, defaults |
| `GET` | `/api/exports?enterprise=…` | List the enterprise's exports |
| `POST` | `/api/jobs` | Start a run |
| `GET` | `/api/jobs/{id}` | Snapshot: status, phase, progress, warnings, roster summary |
| `GET` | `/api/jobs/{id}/events` | SSE progress stream |
| `POST` | `/api/jobs/{id}/cancel` | Cancel mid-flight |
| `GET` | `/api/jobs/{id}/result` | Per-day rollup (`group_by`, `filter_<column>`) |
| `GET` | `/api/jobs/{id}/users` | **Licence roster joined onto usage** (`seat_status=`, `user_status=`, `account_status=`) |
| `GET` | `/api/jobs/{id}/download` | `format=csv\|json`, `raw=true`, `view=users` |

### CLI

```bash
# every licence holder for July, including those who used nothing
python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 --users

# just the wasted licences, as CSV
python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 \
  --users --user-status inactive --format csv --out out/idle.csv

# seats still billed to accounts that have gone
python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 \
  --users --account-status deprovisioned

# after re-reading enterprise team membership rather than trusting the local copy
python -m app.cli -e ACME -s 2026-07-01 --end 2026-07-31 \
  --users --refresh-enterprise-teams
```

Progress goes to stderr and data to stdout. Exit codes: `0` success, `1` API/report failure,
`2` bad input, `130` interrupted.

### UI

A dependency-free page: month picker, live SSE progress with a rate-limit meter, per-day chart and
table with group-by, and a **Licence holders** tab with independent licence, usage and account
filters, an **assigned by** column naming the organisation or enterprise team behind each seat, and
a search box that also matches SCIM IDs, former logins and the licence source.

---

## Logging

`logging_setup.py` gives every module a `StepLogger` — a thin wrapper over `logging.Logger` that
takes structured fields and renders them as `key=value`, plus a `timed()` context manager that logs
a step's start, finish and elapsed milliseconds:

```python
log = get_logger(__name__)

with log.timed("fetch_export", label=label, range=f"{start}..{end}") as done:
    ...
    done["rows"] = len(rows)          # merged into the finish record
```

Three design points are worth stating, because each of them was a bug waiting to happen:

**Filters live on handlers, not on the logger.** A filter attached to the `app` logger is not
applied to records that merely *propagate* up from `app.engine`; only handler filters see every
record. Both the context filter (which stamps the job id) and the redaction filter are therefore
attached per handler.

**The message is positional-only.** Event payloads carry keys like `message` and `date`, and
`log.debug("event", **payload)` would otherwise collide with the method's own parameter. Declaring
`def debug(self, message: str, /, **fields)` makes any field name safe.

**Job routing rides on `contextvars`.** `job_logging(job_id)` binds the id for the duration of a
run; `asyncio.create_task` and `asyncio.gather` copy the current context, so every coroutine in the
per-day fan-out inherits it without the id being threaded through `engine` → `reports` →
`github_client`. A `JobFileRouter` handler reads the stamped id off each record and writes it to
that job's file.

Redaction is not optional: token shapes (`ghp_…`, `github_pat_…`), `Authorization` headers and the
signature parameters on pre-signed artifact URLs are replaced with `***` before a record reaches any
handler — and again in `formatException`, because a traceback is rendered *after* every filter has
run and an exception message routinely carries the URL that failed. The UI promises the pasted token
is "never written to disk or logged", and this is what keeps that true.

```mermaid
flowchart LR
    MOD[app.engine / app.reports / ...] --> LOGGER[logging.Logger 'app']
    LOGGER --> FH[RotatingFileHandler<br/>out/logs/app.log]
    LOGGER --> ROUTER[JobFileRouter]
    LOGGER -.LOG_CONSOLE.-> CON[stderr]
    ROUTER --> JF[out/logs/jobs/id.log]
    CTX[(contextvar<br/>current job)] --> ROUTER
```

---

## On-disk state

| Path | Contents | Notes |
| --- | --- | --- |
| `out/cache/<hash>.json` | Parsed export rows | Keyed including `report_type` |
| `out/jobs/<id>.json` | Job snapshot, rows, serialised roster | Lets a finished job survive a restart |
| `out/identity/ledger-<slug>.json` | The identity ledger | Grows over time; self-heals duplicates on load |
| `out/identity/seats-<slug>-<date>.json` | Raw seat snapshot per run | Makes past months reconstructable |
| `out/identity/enterprise-teams-<slug>.json` | The local enterprise team list | Read back on later runs instead of re-querying; refresh explicitly |
| `out/logs/app.log` | Every step from this process | Rotated at `LOG_MAX_BYTES`, `LOG_BACKUP_COUNT` kept |
| `out/logs/jobs/<job_id>.log` | Every step of one run | Rotated too; the oldest are pruned past `LOG_JOB_KEEP` |

`out/` is gitignored. **The ledger contains personal data** — names, emails, SAML NameIDs — and so
does the enterprise team list, which is a roster of who works with whom. Treat both with the same
care as any HR-adjacent export.

---

## Failure modes

The roster degrades one source at a time rather than all-or-nothing:

| Failure | Behaviour |
| --- | --- |
| Detailed export unavailable / forbidden | Warning; live seat roster supplies entitlement |
| Range longer than 31 days | Warning naming the cap; licence export skipped |
| Seats API forbidden | Warning; licence export alone still produces a roster |
| Consumed licences forbidden | Warning; identity enrichment is thinner |
| Audit log forbidden (`read:audit_log` missing) | Warning; login history is dropped, roster still built |
| Some audit actions readable, others not | The readable ones are applied; a warning names the gap |
| Enterprise teams forbidden (classic `read:enterprise` missing) | Warning; the licence source falls back to the seat's own team, then the audit log, then blank |
| Enterprise team list served from the local snapshot | Warning naming its capture date, so stale membership is never read as today's |
| No roster at all | Warning explaining that zero-usage holders cannot be listed |
| A day fails in per-day mode | That day is recorded as failed; the rest of the run continues |

Every one of these appears in the job's warnings and activity log, so a partial roster is never
silently presented as a complete one. The full detail — which request failed, with what status,
after how many retries — is in `out/logs/jobs/<job_id>.log`.

---

## Limits and deliberate tradeoffs

**Historical rosters need snapshots.** The seats API has no history. The detailed export covers past
months but only 31 days at a time. For months where neither is available, the enterprise audit log
carries `copilot.cfb_seat_added`, `copilot.cfb_seat_assignment_created`,
`copilot.cfb_seat_assignment_unassigned` and `copilot.cfb_seat_cancelled`, which can be walked
backwards from today's roster. `cfb_seat_added` is pulled to attribute a licence to an enterprise
team, and `cfb_seat_assignment_unassigned` to date a licence that has ended, but seat *history* is
deliberately not reconstructed from them: a date and an attribution are point facts, whereas replaying
a seat's whole life would silently compete with the licence export that entitlement is actually
measured from. Audit retention is 180 days either way, which is the argument for letting the seat
snapshots accumulate now.

**Identity resolution has a 180-day horizon.** A login rewritten more than 180 days ago has no
surviving audit event, so a very old usage report can still contain an unresolvable handle. The
persisted ledger is the mitigation: once a rename has been observed it is remembered permanently,
so running the tool regularly is what keeps the far past readable.

**One irreducible ambiguity.** Same handle, different SAML NameID, nothing else in common is either
one person whose identity was re-issued or a handle that was released and reassigned. Nothing in the
data distinguishes them. The ledger keeps them apart and warns, because a duplicate row is visible
and recoverable whereas fusing two people silently erases one and misattributes their credits.
Expect occasional "handle claimed by more than one identity" warnings around domain migrations.

**SKU naming is the assumption to check first.** `is_copilot_license_row` is heuristic. If a roster
comes back empty while the detailed export clearly returned rows, that function is the one place to
adjust — and the warning it emits says exactly that.

**Billing cycle vs calendar month.** Seats removed mid-cycle are still billed to the end of the
cycle, so a licence can legitimately appear for someone who no longer has access.

---

## Token permissions

The usage side needs enterprise billing access; the roster reads more. Missing scopes degrade
individual sources rather than failing the run.

| For | Classic PAT | Fine-grained PAT |
| --- | --- | --- |
| Usage + licence exports | `manage_billing:enterprise` | Enterprise → *Enterprise billing* (read) |
| Copilot seats | `manage_billing:copilot` or `read:enterprise` | Enterprise → *Copilot Business* (read) |
| Consumed licences | `read:enterprise` | Enterprise admin read |
| Audit log (login history, seat grants) | `read:audit_log` | Enterprise → *Audit log* (read) |
| Enterprise teams (licence source) | `read:enterprise` | **Unsupported** — the endpoints reject fine-grained tokens |

The token must belong to an enterprise owner or billing manager.
