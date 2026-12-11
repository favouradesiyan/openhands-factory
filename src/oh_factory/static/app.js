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

function renderRuns(root, runs) {
  el('h2', `${runs.length} runs`, root);
  const list = el('ul', undefined, root);
  list.className = 'runs';
  for (const run of runs) {
    const row = el('li', undefined, list);
    const a = el('a', `${run.project} / ${run.job_id}`, el('h3', undefined, row));
    a.href = `#run=${encodeURIComponent(run.run_key)}`;
    a.dataset.focus = `${run.run_key}-run`;
    const status = run.current_stage ? `${run.status} · ${run.current_stage}` : run.status;
    el('p', status, row).className = statusClass(run.status);
    const navigation = el('div', undefined, row);
    navigation.className = 'navigation';
    source(el('div', undefined, navigation), run);
    publication(el('div', undefined, navigation), run);
    metadata(row, {Started: time(run.started_at), 'Last activity': time(run.last_activity),
      Elapsed: seconds(run.elapsed_seconds)});
    if (errorText(run)) el('p', errorText(run), row).className = 'blocked';
  }
}

function renderStage(parent, stage, query) {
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
  disclosure(article, `${key}-output`, 'Stage output', stage.output ?? 'No recorded output.');
  disclosure(article, `${key}-events`, 'Stage events', stage.events ?? []);
  const log = disclosure(article, `${key}-log`, 'Log tail (last 200 SDK events)');
  log.dataset.log = `/api/log?${query}&stage=${encodeURIComponent(key)}`;
  log.open = stage.status === 'running';
}

function renderRun(root, run, query) {
  el('h2', `${run.project} / ${run.job_id}`, root);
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
  if (run.checks) disclosure(root, `${run.run_key}-checks`, 'Checks', run.checks);
  for (const stage of stages) renderStage(root, stage, query);
}

const pendingTails = new WeakSet();
async function loadTail(panel) {
  if (!panel.open || pendingTails.has(panel)) return;
  pendingTails.add(panel);
  let text;
  try {
    const log = await json(panel.dataset.log);
    text = log.available ? log.events.map(event => event.text).join('\n') :
      'No captured events available.';
    if (log.truncated) text = `Some log content was omitted.\n${text}`;
  } catch (failure) {
    text = failure.message;
  } finally {
    pendingTails.delete(panel);
  }
  if (!panel.isConnected || renderedRoute !== location.hash || !panel.open) return;
  const pre = panel.querySelector('pre') ?? panelContent(panel, text);
  if (pre.textContent !== text) {
    const top = pre.scrollTop;
    pre.textContent = text;
    pre.scrollTop = top;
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
    if (!previous) continue;
    panel.open = previous.open;
    if (panel.dataset.log && previous.querySelector('pre')) {
      panel.append(previous.querySelector('pre').cloneNode(true));
    }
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
async function update() {
  if (route !== location.hash) {
    route = location.hash;
    request = undefined;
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
      el('h2', 'Agents and models', root);
      table(root, ['Profile', 'Kind', 'Provider', 'Configured model', 'Readiness'],
        data.profiles.map(p => [p.name, p.kind, p.provider, p.model,
          p.ready ? 'ready' : `${p.error_code} · ${p.error}`]), 'profiles');
      Object.entries(data.projects).forEach(([name, roles]) => {
        el('h3', name, root);
        table(root, ['Role', 'Profile', 'Configured model'],
          Object.entries(roles).map(([r, a]) => [r, a.profile, a.model]), `project-${name}`);
      });
    } else if (target.startsWith('#run=')) {
      const query = `id=${encodeURIComponent(decodeURIComponent(target.slice(5)))}`;
      renderRun(root, await json(`/api/run?${query}`), query);
    } else {
      renderRuns(root, await json('/api/runs'));
    }
    if (current === request && target === location.hash) show(root, target);
  } catch (failure) {
    if (current === request && target === location.hash) error.textContent = failure.message;
  } finally {
    if (current === request) request = undefined;
  }
}

window.addEventListener('hashchange', update);
update();
setInterval(update, 3000);
