'use strict';

const view = document.querySelector('#view');
const error = document.querySelector('#error');

function el(tag, text, parent) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text ?? '—';
  if (parent) parent.append(node);
  return node;
}

function time(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  const date = new Date(value * 1000);
  return Number.isFinite(date.getTime()) ? date.toLocaleString() : '—';
}

const seconds = value => Number.isFinite(value) ? `${Math.floor(value)}s` : '—';
const errorText = ({error_code, error}) => [error_code, error].filter(Boolean).join(' · ');
const items = value => Array.isArray(value) ? value.filter(item => item && typeof item === 'object') : [];
const statusClass = value => ['blocked', 'stale', 'completed', 'published'].includes(value) ? value : '';

function link(parent, text, url, key) {
  let href;
  if (url) {
    try {
      const parsed = new URL(url);
      if (['http:', 'https:'].includes(parsed.protocol) && !parsed.username && !parsed.password) {
        href = parsed.href;
      }
    } catch {}
  }
  const node = el(href ? 'a' : 'span', text, parent);
  if (href) node.href = href;
  else node.tabIndex = -1;  // A focused link can become text on a later poll.
  node.dataset.focus = key;
  return node;
}

function source(parent, run) {
  const {kind, ref, parent: parentRun} = run.source;
  const label = {issue: 'Issue source', brief: 'Manual brief'}[kind] ?? 'Source unknown';
  link(parent, label, ref, `${run.run_key}-source`);
  if (parentRun) el('div', `Parent run · ${parentRun}`, parent);
}

function publication(parent, run) {
  if (run.branch || run.branch_url) {
    const label = run.branch_url ? 'Last confirmed branch' : 'Recorded branch';
    link(el('div', undefined, parent), `${label} · ${run.branch ?? '—'}`, run.branch_url,
      `${run.run_key}-branch`);
  } else {
    el('div', 'Branch unknown', parent);
  }
  link(el('div', undefined, parent), run.draft_url ? 'Last confirmed draft' : 'Draft link unavailable',
    run.draft_url, `${run.run_key}-draft`);
}

function table(parent, columns, rows, key) {
  const box = el('div', undefined, parent);
  box.className = 'scroll';
  box.dataset.scroll = key;
  const t = el('table', undefined, box);
  const h = el('tr', undefined, el('thead', undefined, t));
  columns.forEach(c => el('th', c, h).scope = 'col');
  const b = el('tbody', undefined, t);
  rows.forEach(row => {
    const tr = el('tr', undefined, b);
    row.forEach(value => {
      const td = el('td', undefined, tr);
      if (typeof value === 'function') value(td);
      else td.textContent = value ?? '—';
    });
  });
}

async function json(path) {
  const response = await fetch(path, {cache: 'no-store'});
  if (!response.ok) throw Error(`Dashboard request failed (${response.status})`);
  return response.json();
}

function disclosure(parent, key, title, content) {
  const panel = el('details', undefined, parent);
  panel.dataset.panel = key;
  el('summary', title, panel).dataset.focus = key;
  if (content !== undefined) {
    panelContent(panel, typeof content === 'string' ? content : JSON.stringify(content, null, 2));
  }
  return panel;
}

function panelContent(panel, text) {
  const pre = el('pre', text, panel);
  pre.tabIndex = 0;
  pre.dataset.focus = `${panel.dataset.panel}-content`;
  pre.dataset.scroll = panel.dataset.panel;
  return pre;
}

function metadata(parent, entries) {
  const grid = el('dl', undefined, parent);
  grid.className = 'metadata';
  for (const [label, value] of Object.entries(entries)) {
    const cell = el('div', undefined, grid);
    el('dt', label, cell);
    el('dd', value ?? '—', cell);
  }
}

function archiveNotice(root, run) {
  if (!run.archived) return;
  el('p', `Archived · ${run.archive?.reason ?? 'Historical run; original result retained.'}`, root);
  link(root, 'Resolution / replacement work', run.archive?.resolved_by, `${run.run_key}-resolution`);
}

function renderAgents(root, data) {
  el('h2', 'Agents and models', root);
  table(root, ['Profile', 'Kind', 'Provider', 'Configured model', 'Local readiness'],
    data.profiles.map(p => [p.name, p.kind, p.provider, p.model,
      p.ready === true ? 'ready' : `${p.error_code} · ${p.error}`]), 'profiles');
  Object.entries(data.projects).forEach(([name, roles]) => {
    el('h3', name, root);
    table(root, ['Role', 'Primary profile', 'Primary model', 'Fallbacks (in order)'],
      Object.entries(roles).map(([r, a]) => [r, a.profile, a.model,
        items(a.fallbacks).map(f => `${f.profile} / ${f.model ?? 'provider default'}`).join(' → ') || 'None']), `project-${name}`);
  });
  el('p', 'Local readiness checks configuration and login, not remaining quota. Fallbacks handle provider failures; reviewers skip models that contributed to the work. Run details show the model actually used.', root);
}

function reviewProgress(parent, run) {
  const p = run.review_progress;
  if (!p || typeof p !== 'object') return;
  el('p', `Repair reservations: ${p.normal_used}/${p.normal_limit} normal · ` +
    `${p.buffer_used}/${p.buffer_limit} buffer · ${p.format_repairs} format corrections · ` +
    `${p.repeated_findings} repeated findings`, parent);
  const panel = disclosure(parent, `${run.run_key}-review-progress`, 'Review progress and remaining findings');
  el('p', 'Dispositions are reviewer assertions; provider retries are counted separately.', panel);
  if (p.first_pass !== null) el('p', `First pass: ${p.first_pass ? 'yes' : 'no'} · ` +
    `Within three repairs: ${p.within_three ? 'yes' : 'no'}`, panel);
  for (const item of items(p.findings)) {
    const row = el('div', undefined, panel);
    el('p', `${item.stage} · ${item.disposition?.status ?? 'unresolved'} · ${item.finding}`, row);
    if (item.disposition?.evidence) el('p', item.disposition.evidence, row);
  }
}

function renderRuns(root, runs, archived = false) {
  runs = runs.filter(run => Boolean(run.archived) === archived);
  el('h2', `${runs.length} ${archived ? 'archived runs' : 'runs'}`, root);
  if (!runs.length) el('p', archived ? 'No archived runs.' : 'No runs to display. Previous runs remain in Archived runs.', root);
  const list = el('ul', undefined, root);
  list.className = 'runs';
  for (const run of runs) {
    const row = el('li', undefined, list);
    const a = el('a', `${run.project} / ${run.job_id}`, el('h3', undefined, row));
    a.href = `#run=${encodeURIComponent(run.run_key)}`;
    a.dataset.focus = `${run.run_key}-run`;
    const status = run.current_stage ? `${run.status} · ${run.current_stage}` : run.status;
    el('p', status, row).className = statusClass(run.status);
    archiveNotice(row, run);
    reviewProgress(row, run);
    const navigation = el('div', undefined, row);
    navigation.className = 'navigation';
    source(el('div', undefined, navigation), run);
    publication(el('div', undefined, navigation), run);
    metadata(row, {Started: time(run.started_at), 'Last activity': time(run.last_activity),
      Elapsed: seconds(run.elapsed_seconds)});
    if (errorText(run)) el('p', errorText(run), row).className = 'blocked';
  }
}

function renderStage(parent, stage, runKey) {
  const article = el('article', undefined, parent);
  const key = stage.stage_key;
  el('h3', `${stage.stage} · ${stage.status}`, article).className = statusClass(stage.status);
  metadata(article, {
    Role: stage.role, Profile: stage.profile, 'Effective model': stage.model,
    Started: time(stage.started_at), Duration: seconds(stage.duration_seconds),
    Attempts: stage.attempts, 'Cost (USD)': stage.cost,
  });
  if (stage.tokens && typeof stage.tokens === 'object') {
    metadata(article, Object.fromEntries(Object.entries(stage.tokens).map(([name, value]) =>
      [name.replaceAll('_', ' '), value])));
  } else if (stage.tokens) {
    metadata(article, {Tokens: stage.tokens});
  }
  if (errorText(stage)) el('p', errorText(stage), article).className = 'blocked';

  if (stage.attempt_history?.length) {
    el('h4', 'Attempt history', article);
    if (typeof stage.attempt_history === 'string') {
      el('p', stage.attempt_history, article);
    } else {
      const history = el('ol', undefined, article);
      history.className = 'attempts';
      for (const attempt of stage.attempt_history) {
        const row = el('li', undefined, history);
        if (typeof attempt === 'string') {
          row.textContent = attempt;
          continue;
        }
        const heading = el('div', undefined, row);
        heading.className = 'attempt-heading';
        const label = `Attempt ${attempt.attempt ?? '—'}`;
        el('strong', label, heading);
        el('span', attempt.outcome ?? '—', heading);
        el('span', time(attempt.at), heading);
        const evidence = disclosure(row, `${key}-${attempt.attempt_key}`, `${label} evidence`,
          attempt.detail ?? 'Evidence unknown');
        if (attempt.conversation_id) {
          el('p', `Conversation · ${attempt.conversation_id}`, evidence);
        }
      }
    }
  }
  disclosure(article, `${key}-identifiers`, 'Stage identifiers', {
    conversation_id: stage.conversation_id ?? null, evidence_id: stage.evidence_id ?? null,
    input_sha: stage.input_sha ?? null,
  });
  const outputLabel = {preview: 'Stage output (preview)', omitted: 'Stage output (omitted)'};
  disclosure(article, `${key}-output`, outputLabel[stage.output_status] ?? 'Stage output',
    stage.output ?? 'No recorded output.');
  disclosure(article, `${key}-events`, 'Stage events', stage.events ?? []);
  const log = disclosure(article, `${key}-log`, 'Captured log');
  log.dataset.log = `/api/log?id=${encodeURIComponent(runKey)}&stage=${encodeURIComponent(key)}`;
  el('p', undefined, log).setAttribute('role', 'status');
  log.open = stage.status === 'running';
}

function renderRun(root, run) {
  el('h2', `${run.project} / ${run.job_id}`, root);
  archiveNotice(root, run);
  const stages = items(run.stages);
  const summary = el('div', undefined, root);
  summary.className = 'run-summary';
  el('strong', run.status, summary).className = statusClass(run.status);
  const current = run.current_stage ?? stages.find(stage => stage.status === 'pending')?.stage;
  if (current) el('span', `Current stage · ${current}`, summary);
  if (stages.length) {
    const completed = stages.filter(stage => stage.status === 'completed').length;
    el('span', `${completed} / ${stages.length} stages completed`, summary);
  } else {
    el('span', typeof run.stages === 'string' ? run.stages : 'No stages recorded', summary);
  }

  const navigation = el('div', undefined, root);
  navigation.className = 'navigation';
  source(el('div', undefined, navigation), run);
  publication(el('div', undefined, navigation), run);
  metadata(root, {Started: time(run.started_at), 'Last activity': time(run.last_activity),
    Elapsed: seconds(run.elapsed_seconds), Inactive: seconds(run.inactive_seconds)});
  if (errorText(run)) el('p', errorText(run), root).className = 'blocked';
  reviewProgress(root, run);
  if (run.checks) disclosure(root, `${run.run_key}-checks`, 'Checks', run.checks);
  for (const stage of stages) renderStage(root, stage, run.run_key);
}

const tails = new Map();

function paintTail(panel, tail) {
  const status = panel.querySelector('[role="status"]');
  const message = [tail?.message ?? 'Loading captured log…'];
  if (tail?.lastSuccess) message.push(`Last successful load: ${time(tail.lastSuccess)}.`);
  const label = message.filter(Boolean).join(' ');
  if (status.textContent !== label) status.textContent = label;
  if (tail?.text === undefined) return;
  const pre = panel.querySelector('pre') ?? panelContent(panel, tail.text);
  if (pre.textContent !== tail.text) {
    const position = [pre.scrollLeft, pre.scrollTop];
    pre.textContent = tail.text;
    [pre.scrollLeft, pre.scrollTop] = position;
  }
}

async function loadTail(panel) {
  if (!panel.open || !panel.isConnected) return;
  const key = panel.dataset.log;
  const target = location.hash;
  const epoch = routeEpoch;
  if (renderedRoute !== target) return;
  const tail = tails.get(key) ?? {};
  if (tail.pending) return;
  tail.pending = true;
  tails.set(key, tail);
  try {
    const log = await json(key);
    if (epoch !== routeEpoch || tails.get(key) !== tail) return;
    const text = log.events.map(event => event.text).join('\n');
    tail.message = log.reason ?? (text ? '' : 'No captured SDK events yet.');
    if (log.truncated && log.state !== 'omitted') tail.message += ' Some log content was omitted.';
    if (log.state === 'available' || log.state === 'omitted' || log.readable_events > 0) {
      tail.text = text;
      tail.lastSuccess = Date.now() / 1000;
    } else if (!tail.lastSuccess) {
      tail.text = text || undefined;
    }
  } catch {
    if (epoch === routeEpoch) tail.message = 'Log disconnected. Retrying on refresh.';
  } finally {
    tail.pending = false;
    if (epoch !== routeEpoch) {
      tails.delete(key);
      for (const current of view.querySelectorAll('details[data-log][open]')) {
        if (current.dataset.log === key) loadTail(current);
      }
    }
  }
  if (epoch !== routeEpoch || target !== location.hash || tails.get(key) !== tail) return;
  for (const current of view.querySelectorAll('details[data-log]')) {
    if (current.dataset.log === key) paintTail(current, tail);
  }
}

view.addEventListener('toggle', event => {
  if (event.target.dataset.log) loadTail(event.target);
}, true);

function keyed(root, name) {
  return new Map([...root.querySelectorAll(`[data-${name}]`)].map(node => [node.dataset[name], node]));
}

let renderedRoute;
function show(root, route) {
  const sameRoute = route === renderedRoute;
  const focus = sameRoute && view.contains(document.activeElement)
    ? document.activeElement.dataset.focus : null;
  const position = [window.scrollX, window.scrollY];
  const previousPanels = sameRoute ? keyed(view, 'panel') : new Map();
  const previousScroll = new Map();
  if (sameRoute) {
    for (const [key, node] of keyed(view, 'scroll')) {
      previousScroll.set(key, [node.scrollLeft, node.scrollTop]);
    }
  }
  for (const [key, panel] of keyed(root, 'panel')) {
    const previous = previousPanels.get(key);
    if (previous) panel.open = previous.open;
    if (panel.dataset.log) paintTail(panel, tails.get(panel.dataset.log));
  }

  if (!sameRoute || !root.isEqualNode(view.firstChild)) {
    view.replaceChildren(root);
    if (focus) keyed(root, 'focus').get(focus)?.focus({preventScroll: true});
    for (const [key, node] of keyed(root, 'scroll')) {
      const previous = previousScroll.get(key);
      if (previous) {
        [node.scrollLeft, node.scrollTop] = previous;
      }
    }
    if (sameRoute) window.scrollTo(...position);
  }
  renderedRoute = route;
  view.querySelectorAll('details[data-log][open]').forEach(loadTail);
  error.textContent = '';
}

let route;
let request;
let routeEpoch = 0;
async function update() {
  if (route !== location.hash) {
    route = location.hash;
    routeEpoch += 1;
    request = undefined;
    for (const [key, tail] of tails) {
      if (!tail.pending) tails.delete(key);
    }
    if (route !== renderedRoute) {
      view.replaceChildren();
      renderedRoute = undefined;
    }
    error.textContent = '';
  }
  if (request) return;
  const current = request = {};
  const target = route;
  const root = el('section');
  try {
    if (target === '#agents') {
      const data = await json('/api/agents');
      renderAgents(root, data);
    } else if (target.startsWith('#run=')) {
      const query = `id=${encodeURIComponent(decodeURIComponent(target.slice(5)))}`;
      renderRun(root, await json(`/api/run?${query}`));
    } else {
      renderRuns(root, await json('/api/runs'), target === '#history');
    }
    if (current === request && target === location.hash) show(root, target);
  } catch (failure) {
    if (current === request && target === location.hash) {
      error.textContent = failure.message;
      view.querySelectorAll('details[data-log][open]').forEach(loadTail);
    }
  } finally {
    if (current === request) request = undefined;
  }
}

window.addEventListener('hashchange', update);
update();
setInterval(update, 3000);
