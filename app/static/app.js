/* AI Credit Usage UI - no dependencies. */
'use strict';

const $ = (id) => document.getElementById(id);

const state = {
  jobId: null,
  source: null,
  result: null,
  users: null,
  filters: {},
  groupBy: [],
  userStatus: '',
  seatStatus: '',
  accountStatus: '',
  userSearch: '',
  token: '',
  today: '',
  timer: null,
};

// ---------------------------------------------------------------- helpers

const iso = (d) => d.toISOString().slice(0, 10);
const fmt = (n) =>
  n === null || n === undefined || Number.isNaN(n)
    ? '0'
    : Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 });

function setError(msg) {
  const el = $('form-error');
  el.textContent = msg || '';
  el.hidden = !msg;
}

async function api(path, options) {
  const res = await fetch(path, options);
  const text = await res.text();
  let body;
  try { body = text ? JSON.parse(text) : {}; } catch { body = { detail: text }; }
  if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
  return body;
}

// ---------------------------------------------------------------- health

async function loadHealth() {
  const el = $('health');
  try {
    const h = await api('/api/health');
    if (h.enterprise && !$('enterprise').value) $('enterprise').value = h.enterprise;
    if (h.defaults) {
      $('max_concurrency').value = h.defaults.max_concurrency;
      $('reuse_existing').checked = h.defaults.reuse_existing;
      $('cache_enabled').checked = h.defaults.cache_enabled;
      if (h.defaults.include_roster !== undefined) {
        $('include_roster').checked = h.defaults.include_roster;
      }
    }
    state.today = h.today;
    const currentMonth = h.today.slice(0, 7);
    $('month').max = currentMonth;
    if (!$('month').value || $('month').value > currentMonth) {
      $('month').value = currentMonth;
    }
    updateHint();
    if (h.token_configured && h.token && h.token.ok) {
      el.className = 'health ok';
      el.textContent = `token ok - ${h.token.remaining}/${h.token.limit} API calls left - ${h.api_url}`;
    } else if (h.token_configured) {
      el.className = 'health bad';
      const reason = String((h.token && h.token.reason) || 'unknown').split('\n')[0].slice(0, 120);
      el.title = (h.token && h.token.reason) || '';
      el.textContent = `token rejected: ${reason}`;
    } else {
      el.className = 'health bad';
      el.textContent = 'no token - set GITHUB_TOKEN in .env or use the Advanced token field';
    }
  } catch (err) {
    el.className = 'health bad';
    el.textContent = `health check failed: ${err.message}`;
  }
}

// ---------------------------------------------------------------- month

/** The UTC dates covered by the selected month, with the end clamped to today. */
function selectedRange() {
  const value = $('month').value;
  if (!value) return null;
  const [year, month] = value.split('-').map(Number);
  if (!year || !month) return null;
  const start = iso(new Date(Date.UTC(year, month - 1, 1)));
  const lastDay = iso(new Date(Date.UTC(year, month, 0)));
  if (state.today && start > state.today) return null;
  const end = state.today && lastDay > state.today ? state.today : lastDay;
  return { start, end, partial: end < lastDay };
}

function applyPreset(kind) {
  // Built in UTC: a local-midnight Date rolls back a day once serialised for
  // anyone east of UTC, which would silently pick the previous month.
  const today = state.today ? new Date(state.today + 'T00:00:00Z') : new Date();
  const offset = kind === 'last' ? -1 : 0;
  const first = new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth() + offset, 1));
  $('month').value = iso(first).slice(0, 7);
  updateHint();
}

function updateHint() {
  const hint = $('plan-hint');
  const label = $('month-range');
  const range = selectedRange();
  if (!range) {
    label.textContent = '';
    hint.textContent = $('month').value ? 'That month is in the future.' : '';
    return;
  }

  const days = Math.round((Date.parse(range.end) - Date.parse(range.start)) / 86400000) + 1;
  label.textContent =
    `${range.start} to ${range.end} - ${days} day${days === 1 ? '' : 's'}` +
    (range.partial ? ' (month still in progress)' : '');

  const mode = $('mode').value;
  if (mode === 'per-day') {
    const conc = Math.max(1, parseInt($('max_concurrency').value, 10) || 1);
    hint.textContent = `${days} separate exports at concurrency ${conc}. This can take a while.`;
  } else if (mode === 'range') {
    hint.textContent = '1 export, aggregated locally by date column.';
  } else {
    hint.textContent = `1 export first; falls back to ${days} daily exports only if needed.`;
  }
}

// ---------------------------------------------------------------- run job

async function runJob(event) {
  event.preventDefault();
  setError('');
  state.token = $('token').value.trim();

  const range = selectedRange();
  if (!range) {
    setError('Pick a month to report on.');
    return;
  }

  const payload = {
    enterprise: $('enterprise').value.trim(),
    start_date: range.start,
    end_date: range.end,
    mode: $('mode').value,
    max_concurrency: parseInt($('max_concurrency').value, 10) || 2,
    reuse_existing: $('reuse_existing').checked,
    cache_enabled: $('cache_enabled').checked,
    include_roster: $('include_roster').checked,
    refresh_enterprise_teams: $('refresh_enterprise_teams').checked,
  };
  if (state.token) payload.token = state.token;
  const apiUrl = $('api_url').value.trim();
  if (apiUrl) payload.api_url = apiUrl;

  $('run').disabled = true;
  $('results').hidden = true;
  $('users').hidden = true;
  state.users = null;
  $('progress-card').hidden = false;
  $('log').innerHTML = '';
  $('dl-log').hidden = true;
  $('daygrid').hidden = true;
  $('daygrid').innerHTML = '';
  // A new job has its own schema and values, so drop the previous view.
  state.result = null;
  state.groupBy = [];
  state.filters = {};
  $('group_by').dataset.built = '';
  $('filter-fields').dataset.built = '';

  try {
    const job = await api('/api/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    state.jobId = job.id;
    $('cancel').disabled = false;
    render(job);
    subscribe(job.id);
  } catch (err) {
    setError(err.message);
    $('run').disabled = false;
    $('progress-card').hidden = true;
  }
}

function subscribe(jobId) {
  if (state.source) state.source.close();
  const source = new EventSource(`/api/jobs/${jobId}/events`);
  state.source = source;

  source.onmessage = (event) => {
    const data = JSON.parse(event.data);
    if (data.type === 'log') {
      appendLog(data);
    } else if (data.type === 'progress') {
      render(data);
    } else if (data.type === 'done') {
      source.close();
      state.source = null;
      $('run').disabled = false;
      $('cancel').disabled = true;
      stopTimer();
      if (data.status === 'completed') loadResult();
    }
  };
  source.onerror = () => {
    // The stream ends when the job finishes; fall back to a single poll.
    source.close();
    state.source = null;
    $('run').disabled = false;
    $('cancel').disabled = true;
    api(`/api/jobs/${jobId}`).then((job) => {
      render(job);
      if (job.status === 'completed') loadResult();
    }).catch(() => {});
  };

  startTimer();
}

function startTimer() {
  stopTimer();
  const t0 = Date.now();
  state.timer = setInterval(() => {
    $('elapsed').textContent = `${((Date.now() - t0) / 1000).toFixed(0)}s elapsed`;
  }, 1000);
}
function stopTimer() { if (state.timer) { clearInterval(state.timer); state.timer = null; } }

function appendLog(entry) {
  const el = $('log');
  const line = document.createElement('div');
  line.className = entry.level || 'info';
  const time = new Date((entry.t || Date.now() / 1000) * 1000).toLocaleTimeString();
  line.innerHTML = `<time>${time}</time>${escapeHtml(entry.text)}`;
  el.appendChild(line);
  el.scrollTop = el.scrollHeight;
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function render(job) {
  const status = $('job-status');
  status.textContent = job.status;
  status.className = `pill ${job.status}`;
  $('bar-fill').style.width = `${Math.round((job.progress || 0) * 100)}%`;
  $('phase-msg').textContent = job.message || job.phase || '';
  $('counters').textContent = job.total ? `${job.completed}/${job.total} exports` : '';
  if (job.finished_at) $('elapsed').textContent = `${job.elapsed}s elapsed`;

  const rl = job.rate_limit || {};
  $('rl-remaining').textContent =
    rl.remaining === null || rl.remaining === undefined
      ? 'budget unknown'
      : `${rl.remaining}${rl.limit ? '/' + rl.limit : ''} remaining`;
  $('rl-reset').textContent = rl.reset_in ? `resets in ${rl.reset_in}s` : '';
  $('rl-pause').textContent = rl.paused_for ? `paused ${rl.paused_for}s (${rl.pause_reason || ''})` : '';
  $('rl-retries').textContent = rl.retries ? `${rl.retries} retries` : '';

  if (Array.isArray(job.log) && $('log').childElementCount === 0) job.log.forEach(appendLog);

  if (job.id) {
    const link = $('dl-log');
    link.href = `/api/jobs/${job.id}/log?download=true`;
    link.title = job.log_file ? `Written to ${job.log_file}` : '';
    link.hidden = false;
  }

  const days = job.days || {};
  const keys = Object.keys(days).sort();
  if (keys.length) {
    const grid = $('daygrid');
    grid.hidden = false;
    grid.innerHTML = keys
      .map((d) => `<span class="${days[d]}" title="${d}: ${days[d]}"></span>`)
      .join('');
  }

  if (job.status === 'failed' && job.error) setError(job.error);
}

$('cancel').onclick = async () => {
  if (!state.jobId) return;
  await api(`/api/jobs/${state.jobId}/cancel`, { method: 'POST' }).catch(() => {});
};

// ---------------------------------------------------------------- results

function viewQuery() {
  const params = new URLSearchParams();
  if (state.groupBy.length) params.set('group_by', state.groupBy.join(','));
  for (const [key, value] of Object.entries(state.filters)) {
    if (value) params.set(`filter_${key}`, value);
  }
  return params;
}

async function loadResult() {
  if (!state.jobId) return;
  const params = viewQuery();
  const data = await api(`/api/jobs/${state.jobId}/result?${params.toString()}`);
  state.result = data;
  renderResult(data);
  loadUsers().catch((err) => console.warn('licence roster unavailable', err));
}

// ---------------------------------------------------------------- licence roster

async function loadUsers() {
  if (!state.jobId) return;
  const data = await api(`/api/jobs/${state.jobId}/users`);
  state.users = data;
  renderUsers(data);
}

const SEAT_STATUS_LABELS = {
  active: 'Licensed',
  pending_cancellation: 'Pending cancellation',
  revoked: 'Revoked',
  inactive: 'Not licensed this window',
  none: 'No licence',
};

const USER_STATUS_LABELS = {
  active: 'Used credits',
  inactive: 'Zero usage',
};

const ACCOUNT_STATUS_LABELS = {
  active: 'Active',
  deprovisioned: 'Deprovisioned',
  unknown: 'Unknown',
};

const LICENSE_SOURCE_LABELS = {
  organization: 'org',
  enterprise_team: 'ent team',
};

const LICENSE_SOURCE_ORIGIN_LABELS = {
  granting_org: 'the organisation billed for the seat',
  team_list: 'the local enterprise team list',
  assigning_team: "the seat's assigning team",
  audit_log: 'a seat assignment in the audit log',
};

// The name plus what kind of thing it is, because "acme-platform" alone does not say
// whether a licence came through an organisation or an enterprise team. The CSV says the
// same thing as one `assigned_by` field, prefixed `org:` or `ent_team:`.
function assignedBy(user) {
  const name = user.license_source || '';
  if (!name) return '';
  const kind = LICENSE_SOURCE_LABELS[user.license_source_type] || '';
  const origin = LICENSE_SOURCE_ORIGIN_LABELS[user.license_source_origin] || '';
  const pill = kind
    ? ` <span class="pill"${origin ? ` title="From ${escapeHtml(origin)}"` : ''}>${escapeHtml(kind)}</span>`
    : '';
  return `${escapeHtml(name)}${pill}`;
}

function renderUsers(data) {
  const users = data.users || [];
  const roster = data.roster;
  $('users').hidden = !roster && !users.length;

  $('user-warnings').innerHTML = []
    .concat(roster && roster.warnings ? roster.warnings : [])
    .concat(data.warnings || [])
    .map((w) => `<div class="banner">${escapeHtml(w)}</div>`)
    .join('');

  const t = data.totals || {};
  const seat = t.seat_status_counts || {};
  const bySource = t.license_source_counts || {};
  $('user-totals').innerHTML = [
    tile(fmt(t.licensed), 'licences'),
    tile(fmt(t.licensed_inactive), 'zero-usage licences'),
    tile(fmt(t.licensed_active), 'active licences'),
    tile(fmt(t.licensed_deprovisioned), 'licences, account gone'),
    tile(fmt(seat.pending_cancellation), 'pending cancellation'),
    tile(fmt(t.unlicensed_active), 'usage, no licence'),
    tile(fmt(bySource.enterprise_team), 'via enterprise team'),
    tile(fmt(t.identities_resolved), 'identities resolved'),
  ].join('');

  const search = state.userSearch.toLowerCase();
  const visible = users.filter((u) => {
    if (state.seatStatus && u.seat_status !== state.seatStatus) return false;
    if (state.userStatus && u.user_status !== state.userStatus) return false;
    if (state.accountStatus && u.account_status !== state.accountStatus) return false;
    if (!search) return true;
    return [u.display_name, u.login, u.report_login, u.saml_name_id, u.scim_external_id,
      u.license_source, u.assigned_by]
      .concat(u.aliases || [])
      .some((v) => String(v || '').toLowerCase().includes(search));
  });

  const head = [
    'user', 'login', 'seat', 'usage', 'account', 'credits', 'licensed days', 'active days',
    'unlicensed days', 'organisations', 'assigned by', 'plan', 'licence ends', 'last activity',
  ];
  $('user-table').tHead.innerHTML =
    `<tr>${head.map((h, i) => `<th class="${i >= 5 && i <= 8 ? 'num' : ''}">${escapeHtml(h)}</th>`).join('')}</tr>`;

  $('user-table').tBodies[0].innerHTML = visible
    .map((u) => {
      const renamed = u.identity_resolved
        ? ` <span class="pill" title="Reported as ${escapeHtml(u.report_login)}">renamed</span>`
        : '';
      // A cancellation takes effect at the end of a billing month, and the reported one
      // is the end of the month this window is about - not the cycle that happened to be
      // current when the seat roster was read. The raw API date stays in the tooltip.
      const raw = String(u.pending_cancellation_date || '').slice(0, 10);
      const cancels = escapeHtml(String(u.pending_cancellation_cycle_end || raw).slice(0, 10));
      const cancelCell = cancels && raw && raw !== cancels
        ? `<span title="Seats API reported ${escapeHtml(raw)}, the end of the billing cycle current when it was read">${cancels}</span>`
        : cancels;
      return `<tr class="seat-${escapeHtml(u.seat_status)} usage-${escapeHtml(u.user_status)} account-${escapeHtml(u.account_status)}">
        <td>${escapeHtml(u.display_name || '')}${renamed}</td>
        <td>${escapeHtml(u.login || '')}</td>
        <td>${escapeHtml(SEAT_STATUS_LABELS[u.seat_status] || u.seat_status || '')}</td>
        <td>${escapeHtml(USER_STATUS_LABELS[u.user_status] || u.user_status || '')}</td>
        <td>${escapeHtml(ACCOUNT_STATUS_LABELS[u.account_status] || u.account_status || '')}</td>
        <td class="num">${fmt(u.credits)}</td>
        <td class="num">${fmt(u.licensed_days)}</td>
        <td class="num">${fmt(u.active_days)}</td>
        <td class="num">${u.unlicensed_active_days ? fmt(u.unlicensed_active_days) : ''}</td>
        <td>${escapeHtml((u.organizations || []).join(', '))}</td>
        <td>${assignedBy(u)}</td>
        <td>${escapeHtml(u.plan_type || '')}</td>
        <td>${cancelCell}</td>
        <td>${escapeHtml((u.last_activity_at || '').slice(0, 10))}</td>
      </tr>`;
    })
    .join('') || `<tr><td colspan="${head.length}">No users for this view.</td></tr>`;

  $('roster-dump').textContent = JSON.stringify(roster, null, 2);

  const base = `/api/jobs/${state.jobId}/download?view=users`;
  $('dl-users-csv').href = `${base}&format=csv`;
  $('dl-users-json').href = `${base}&format=json`;
}

function renderResult(data) {
  $('results').hidden = false;

  const warn = $('warnings');
  warn.innerHTML = (data.warnings || [])
    .map((w) => `<div class="banner">${escapeHtml(w)}</div>`)
    .join('');

  const t = data.totals || {};
  const creditCol = (data.schema && data.schema.credit_column) || 'credits';
  $('totals').innerHTML = [
    tile(fmt(t.credits), `total ${creditCol}`),
    tile(fmt(t.rows), 'usage rows'),
    tile(fmt(t.unique_users), 'unique users'),
    tile(String((data.days || []).length), 'days with data'),
    tile(data.mode_used || '-', 'mode used'),
  ].join('');

  buildViewControls(data);
  drawChart(data.days || []);
  renderDayTable(data);
  renderGroupTable(data);

  $('schema-dump').textContent = JSON.stringify(
    { schema: data.schema, undated_rows: data.undated_rows, row_count: data.row_count },
    null, 2
  );

  const qs = viewQuery();
  const base = `/api/jobs/${state.jobId}/download?`;
  $('dl-csv').href = `${base}${qs.toString()}&format=csv`;
  $('dl-json').href = `${base}${qs.toString()}&format=json`;
  $('dl-raw').href = `${base}${qs.toString()}&format=csv&raw=true`;
}

function tile(value, label) {
  return `<div class="tile"><b>${escapeHtml(value)}</b><span>${escapeHtml(label)}</span></div>`;
}

function buildViewControls(data) {
  const dims = (data.schema && data.schema.dimensions) || [];
  const select = $('group_by');
  if (select.dataset.built !== dims.join(',')) {
    select.innerHTML = dims
      .map((d) => `<option value="${escapeHtml(d)}">${escapeHtml(d)}</option>`)
      .join('');
    select.dataset.built = dims.join(',');
  }
  for (const option of select.options) option.selected = state.groupBy.includes(option.value);

  const values = data.values || {};
  const wrap = $('filter-fields');
  const signature = dims.map((d) => `${d}:${(values[d] || []).length}`).join(',');
  if (wrap.dataset.built !== signature) {
    wrap.innerHTML = dims
      .map((d) => {
        const options = (values[d] || [])
          .map((v) => `<option value="${escapeHtml(v)}"></option>`)
          .join('');
        return `<label>${escapeHtml(d)}
          <input list="dl-${escapeHtml(d)}" data-filter="${escapeHtml(d)}" placeholder="any" />
          <datalist id="dl-${escapeHtml(d)}">${options}</datalist>
        </label>`;
      })
      .join('');
    wrap.dataset.built = signature;
  }
  wrap.querySelectorAll('input[data-filter]').forEach((input) => {
    input.value = state.filters[input.dataset.filter] || '';
  });
}

function renderDayTable(data) {
  const groupBy = data.group_by || [];
  const measures = ((data.schema || {}).measures || []).filter(
    (m) => m !== (data.schema || {}).credit_column
  );
  const rows = groupBy.length ? data.detail || [] : data.days || [];
  const head = ['date', ...groupBy, 'credits', 'rows', 'unique users', ...measures];

  $('day-table').tHead.innerHTML =
    `<tr>${head.map((h, i) => `<th class="${i >= 1 + groupBy.length ? 'num' : ''}">${escapeHtml(h)}</th>`).join('')}</tr>`;

  $('day-table').tBodies[0].innerHTML = rows
    .map((row) => {
      const key = row.key || {};
      const cells = [
        `<td>${escapeHtml(row.date)}</td>`,
        ...groupBy.map((g) => `<td>${escapeHtml(key[g] || '')}</td>`),
        `<td class="num">${fmt(row.credits)}</td>`,
        `<td class="num">${fmt(row.rows)}</td>`,
        `<td class="num">${fmt(row.unique_users)}</td>`,
        ...measures.map((m) => `<td class="num">${fmt((row.measures || {})[m])}</td>`),
      ];
      return `<tr>${cells.join('')}</tr>`;
    })
    .join('') || `<tr><td colspan="${head.length}">No rows for this view.</td></tr>`;
}

function renderGroupTable(data) {
  const groupBy = data.group_by || [];
  const wrap = $('groups-wrap');
  if (!groupBy.length) { wrap.hidden = true; return; }
  wrap.hidden = false;

  const head = [...groupBy, 'credits', 'rows', 'unique users'];
  $('group-table').tHead.innerHTML =
    `<tr>${head.map((h, i) => `<th class="${i >= groupBy.length ? 'num' : ''}">${escapeHtml(h)}</th>`).join('')}</tr>`;
  $('group-table').tBodies[0].innerHTML = (data.groups || [])
    .map((g) => {
      const cells = [
        ...groupBy.map((k) => `<td>${escapeHtml((g.key || {})[k] || '')}</td>`),
        `<td class="num">${fmt(g.credits)}</td>`,
        `<td class="num">${fmt(g.rows)}</td>`,
        `<td class="num">${fmt(g.unique_users)}</td>`,
      ];
      return `<tr>${cells.join('')}</tr>`;
    })
    .join('');
}

// ---------------------------------------------------------------- chart

function drawChart(days) {
  const canvas = $('chart');
  const ratio = window.devicePixelRatio || 1;
  const width = canvas.clientWidth || 800;
  const height = 220;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const ctx = canvas.getContext('2d');
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, width, height);

  if (!days.length) return;

  const pad = { top: 14, right: 12, bottom: 30, left: 56 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const max = Math.max(...days.map((d) => d.credits), 1);

  ctx.strokeStyle = '#30363d';
  ctx.fillStyle = '#8b949e';
  ctx.font = '10px -apple-system, sans-serif';
  ctx.lineWidth = 1;

  for (let i = 0; i <= 4; i += 1) {
    const y = pad.top + (plotH * i) / 4;
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(pad.left + plotW, y);
    ctx.stroke();
    ctx.textAlign = 'right';
    ctx.fillText(fmt((max * (4 - i)) / 4), pad.left - 8, y + 3);
  }

  const slot = plotW / days.length;
  const barW = Math.max(1, Math.min(28, slot * 0.7));
  ctx.fillStyle = '#2f81f7';
  days.forEach((day, i) => {
    const h = (day.credits / max) * plotH;
    const x = pad.left + slot * i + (slot - barW) / 2;
    ctx.fillRect(x, pad.top + plotH - h, barW, h);
  });

  ctx.fillStyle = '#8b949e';
  ctx.textAlign = 'center';
  const step = Math.max(1, Math.ceil(days.length / 12));
  days.forEach((day, i) => {
    if (i % step) return;
    ctx.fillText(day.date.slice(5), pad.left + slot * i + slot / 2, height - 10);
  });
}

// ---------------------------------------------------------------- wiring

$('job-form').addEventListener('submit', runJob);
$('presets').addEventListener('click', (e) => {
  if (e.target.dataset.preset) applyPreset(e.target.dataset.preset);
});
['month', 'mode', 'max_concurrency'].forEach((id) =>
  $(id).addEventListener('change', updateHint)
);

$('apply-view').onclick = () => {
  state.groupBy = Array.from($('group_by').selectedOptions).map((o) => o.value);
  state.filters = {};
  document.querySelectorAll('#filter-fields input[data-filter]').forEach((input) => {
    if (input.value.trim()) state.filters[input.dataset.filter] = input.value.trim();
  });
  loadResult().catch((err) => setError(err.message));
};

$('reset-view').onclick = () => {
  state.groupBy = [];
  state.filters = {};
  Array.from($('group_by').options).forEach((o) => { o.selected = false; });
  document.querySelectorAll('#filter-fields input[data-filter]').forEach((i) => { i.value = ''; });
  loadResult().catch((err) => setError(err.message));
};

$('seat-status').onchange = (e) => {
  state.seatStatus = e.target.value;
  if (state.users) renderUsers(state.users);
};

$('user-status').onchange = (e) => {
  state.userStatus = e.target.value;
  if (state.users) renderUsers(state.users);
};

$('account-status').onchange = (e) => {
  state.accountStatus = e.target.value;
  if (state.users) renderUsers(state.users);
};

$('user-search').oninput = (e) => {
  state.userSearch = e.target.value.trim();
  if (state.users) renderUsers(state.users);
};

window.addEventListener('resize', () => {
  if (state.result) drawChart(state.result.days || []);
});

applyPreset('this');
loadHealth();
updateHint();
