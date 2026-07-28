/* AI Credit Usage UI - no dependencies. */
'use strict';

const $ = (id) => document.getElementById(id);

const state = {
  jobId: null,
  source: null,
  result: null,
  consolidated: null,
  filters: {},
  groupBy: [],
  token: '',
  tokenType: null,
  overrideType: null,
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

function setPlaceholder(id, value) {
  if (value !== null && value !== undefined && value !== '') $(id).placeholder = String(value);
}

function numberField(id) {
  const raw = $(id).value.trim();
  if (!raw) return null;
  const value = Number(raw);
  return Number.isFinite(value) ? value : null;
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

const FINE_GRAINED_URL = 'https://github.com/settings/personal-access-tokens/new';

function showTokenBanner(kind, text) {
  const el = $('token-banner');
  if (!text) { el.hidden = true; el.textContent = ''; return; }
  el.hidden = false;
  el.className = `banner ${kind}`;
  el.textContent = text + ' ';
  const link = document.createElement('a');
  link.href = FINE_GRAINED_URL;
  link.target = '_blank';
  link.rel = 'noreferrer';
  link.textContent = 'Create a fine-grained token';
  el.appendChild(link);
}

function tokenLabel(type) {
  if (!type || !type.kind) return '';
  if (type.kind === 'fine_grained') return 'fine-grained token';
  return type.label || type.kind;
}

async function loadHealth() {
  const el = $('health');
  try {
    const h = await api('/api/health');
    if (h.enterprise && !$('enterprise').value) $('enterprise').value = h.enterprise;
    if (h.defaults) {
      $('max_concurrency').value = h.defaults.max_concurrency;
      $('reuse_existing').checked = h.defaults.reuse_existing;
      $('cache_enabled').checked = h.defaults.cache_enabled;
      $('fetch_seats').checked = h.defaults.fetch_seats !== false;
      $('resolve_guids').checked = h.defaults.resolve_guids !== false;
      setPlaceholder('default_aic_user_level', h.defaults.default_aic_user_level);
      setPlaceholder('aic_billing_dollar_assigned', h.defaults.aic_billing_dollar_assigned);
      setPlaceholder('copilot_cost_business', h.defaults.copilot_cost_business);
      setPlaceholder('copilot_cost_enterprise', h.defaults.copilot_cost_enterprise);
      setPlaceholder('credits_per_usd', h.defaults.credits_per_usd);
      setPlaceholder('currency', h.defaults.currency);
    }
    $('end_date').max = h.today;
    $('start_date').max = h.today;

    const type = h.token_type || {};
    state.tokenType = { ...type, allow_unsupported_token: !!h.allow_unsupported_token };
    // A rejected token type is fatal on its own, before any API call.
    if (h.token_configured && type.rejected && !h.allow_unsupported_token) {
      el.className = 'health bad';
      el.title = type.message || '';
      el.textContent = `unsupported token type: ${tokenLabel(type)}`;
      showTokenBanner('bad', type.message || '');
    } else if (h.token_configured && h.token && h.token.ok) {
      el.className = type.supported ? 'health ok' : 'health warn';
      el.textContent =
        `${tokenLabel(type)} ok - ${h.token.remaining}/${h.token.limit} API calls left - ${h.api_url}`;
      el.title = type.message || '';
      showTokenBanner('warn', type.supported ? '' : type.message || '');
    } else if (h.token_configured) {
      el.className = 'health bad';
      const reason = String((h.token && h.token.reason) || 'unknown').split('\n')[0].slice(0, 120);
      el.title = (h.token && h.token.reason) || '';
      el.textContent = `token rejected: ${reason}`;
      showTokenBanner('bad', type.rejected ? type.message || '' : '');
    } else {
      el.className = 'health bad';
      el.textContent = 'no token - set GITHUB_TOKEN in .env or use the Advanced token field';
      showTokenBanner('bad', 'This tool needs a fine-grained token with enterprise billing read access.');
    }
  } catch (err) {
    el.className = 'health bad';
    el.textContent = `health check failed: ${err.message}`;
  }
}

// Classify whatever is in the token override box, locally, as the user types.
async function checkTokenField() {
  const el = $('token-type');
  const value = $('token').value.trim();
  if (!value) {
    el.hidden = true;
    state.overrideType = null;
    return;
  }
  try {
    const info = await api(`/api/token-check?token=${encodeURIComponent(value)}`);
    state.overrideType = info;
    el.hidden = false;
    el.className = 'token-type ' + (info.supported ? 'ok' : info.rejected ? 'bad' : 'warn');
    el.textContent = info.supported
      ? `Looks like a ${info.label} — supported.`
      : info.message || info.label;
  } catch {
    el.hidden = true;
  }
}

// ---------------------------------------------------------------- presets

function applyPreset(kind) {
  const today = new Date();
  let start, end = today;
  if (kind === 'mtd') {
    start = new Date(today.getFullYear(), today.getMonth(), 1);
  } else if (kind === 'lastmonth') {
    start = new Date(today.getFullYear(), today.getMonth() - 1, 1);
    end = new Date(today.getFullYear(), today.getMonth(), 0);
  } else {
    const days = parseInt(kind, 10);
    start = new Date(today.getTime() - (days - 1) * 86400000);
  }
  $('start_date').value = iso(start);
  $('end_date').value = iso(end);
  updateHint();
}

function updateHint() {
  const s = $('start_date').value;
  const e = $('end_date').value || s;
  const hint = $('plan-hint');
  if (!s) { hint.textContent = ''; return; }
  const days = Math.floor((new Date(e) - new Date(s)) / 86400000) + 1;
  if (days <= 0) { hint.textContent = 'End date is before start date.'; return; }
  const mode = $('mode').value;
  if (mode === 'per-day') {
    const conc = Math.max(1, parseInt($('max_concurrency').value, 10) || 1);
    hint.textContent = `${days} day(s) - ${days} separate exports at concurrency ${conc}. This can take a while.`;
  } else if (mode === 'range') {
    hint.textContent = `${days} day(s) - 1 export, aggregated locally by date column.`;
  } else {
    hint.textContent = `${days} day(s) - 1 export first; falls back to ${days} daily exports only if needed.`;
  }
}

// ---------------------------------------------------------------- run job

async function runJob(event) {
  event.preventDefault();
  setError('');
  state.token = $('token').value.trim();

  // Whichever token will actually be used, refuse early if it is the wrong type.
  if (state.token && !state.overrideType) await checkTokenField();
  const effective = state.token ? state.overrideType : state.tokenType;
  if (effective && effective.rejected && !effective.allow_unsupported_token) {
    setError(effective.message || 'This API only accepts fine-grained tokens.');
    $('token').focus();
    return;
  }

  const payload = {
    enterprise: $('enterprise').value.trim(),
    start_date: $('start_date').value,
    end_date: $('end_date').value || null,
    mode: $('mode').value,
    max_concurrency: parseInt($('max_concurrency').value, 10) || 2,
    reuse_existing: $('reuse_existing').checked,
    cache_enabled: $('cache_enabled').checked,
    fetch_seats: $('fetch_seats').checked,
    resolve_guids: $('resolve_guids').checked,
  };
  for (const id of [
    'default_aic_user_level',
    'aic_billing_dollar_assigned',
    'copilot_cost_business',
    'copilot_cost_enterprise',
    'credits_per_usd',
  ]) {
    const value = numberField(id);
    if (value !== null) payload[id] = value;
  }
  const currency = $('currency').value.trim();
  if (currency) payload.currency = currency;
  if (state.token) payload.token = state.token;
  const apiUrl = $('api_url').value.trim();
  if (apiUrl) payload.api_url = apiUrl;

  $('run').disabled = true;
  $('results').hidden = true;
  $('progress-card').hidden = false;
  $('log').innerHTML = '';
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
  loadConsolidated().catch((err) => setError(err.message));
}

const CONSOLIDATED_PREVIEW = 200;

async function loadConsolidated() {
  if (!state.jobId) return;
  const params = viewQuery();
  params.delete('group_by');
  const data = await api(`/api/jobs/${state.jobId}/consolidated?${params.toString()}`);
  state.consolidated = data;
  renderConsolidated(data);
}

function renderConsolidated(data) {
  $('consolidated').hidden = false;

  $('consolidated-warnings').innerHTML = (data.warnings || [])
    .map((w) => `<div class="banner warn">${escapeHtml(w)}</div>`)
    .join('');

  const rows = data.rows || [];
  const consumed = rows.reduce((sum, r) => sum + (Number(r.aic_consumed) || 0), 0);
  $('consolidated-totals').innerHTML = [
    tile(fmt(data.users), 'users'),
    tile(String((data.periods || []).length), 'billing periods'),
    tile(fmt(data.seats_matched), 'with a licence'),
    tile(fmt(data.resolved_guids), 'GUIDs resolved'),
    tile(fmt(consumed), 'credits consumed'),
  ].join('');

  const columns = data.columns || [];
  const numeric = new Set([
    'gh_copilot_license_cost',
    'default_aic_user_level',
    'aic_billing_dollar_assigned',
    'aic_consumed',
    'default_aic_usd',
    'aic_consumed_usd',
    'github_user_id',
  ]);

  $('consolidated-table').tHead.innerHTML =
    `<tr>${columns
      .map((c) => `<th class="${numeric.has(c) ? 'num' : ''}">${escapeHtml(c)}</th>`)
      .join('')}</tr>`;

  const shown = rows.slice(0, CONSOLIDATED_PREVIEW);
  $('consolidated-table').tBodies[0].innerHTML = shown
    .map((row) => {
      const cells = columns.map((c) => {
        const value = row[c];
        const text = value === null || value === undefined ? '' : String(value);
        return `<td class="${numeric.has(c) ? 'num' : ''}">${escapeHtml(text)}</td>`;
      });
      return `<tr>${cells.join('')}</tr>`;
    })
    .join('') || `<tr><td colspan="${columns.length}">No users for this view.</td></tr>`;

  $('consolidated-more').textContent =
    rows.length > shown.length
      ? `Showing the first ${shown.length} of ${rows.length} rows - download the CSV for all of them.`
      : '';

  const qs = viewQuery();
  qs.delete('group_by');
  qs.set('view', 'consolidated');
  const base = `/api/jobs/${state.jobId}/download?${qs.toString()}`;
  $('dl-consolidated-csv').href = `${base}&format=csv`;
  $('dl-consolidated-json').href = `${base}&format=json`;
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
['start_date', 'end_date', 'mode', 'max_concurrency'].forEach((id) =>
  $(id).addEventListener('change', updateHint)
);

let tokenCheckTimer = null;
$('token').addEventListener('input', () => {
  state.overrideType = null;
  clearTimeout(tokenCheckTimer);
  tokenCheckTimer = setTimeout(() => { checkTokenField().catch(() => {}); }, 250);
});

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

window.addEventListener('resize', () => {
  if (state.result) drawChart(state.result.days || []);
});

applyPreset('7');
loadHealth();
updateHint();
