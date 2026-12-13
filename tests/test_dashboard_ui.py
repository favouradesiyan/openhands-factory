"""Execute the static log request lifecycle without adding a browser dependency."""

from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(shutil.which('node') is None, reason='Node is unavailable')
def test_agent_table_labels_primary_and_ordered_fallback_models():
    script = Path(__file__).parents[1] / 'src/oh_factory/static/app.js'
    subprocess.run(['node', '-e', r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8').split("window.addEventListener('hashchange'")[0];
function node(tag) { return {tag, children: [], dataset: {}, append(n) {this.children.push(n);}, addEventListener() {}}; }
const context = vm.createContext({document: {querySelector: () => node('div'), createElement: node}});
vm.runInContext(source, context);
context.root = node('section');
context.data = {profiles: [{name: 'claude', model: 'opus', ready: false,
  error_code: 'ACPAuthRequired', error: 'Login required'}], projects: {demo: {
  implementer: {profile: 'claude', model: 'opus', fallbacks: [
    {profile: 'astra', model: 'gpt-6.3-astra'}, {profile: 'sol', model: 'gpt-6.2-sol'}]},
  reviewer: {profile: 'astra', model: 'gpt-6.3-astra', fallbacks: []}
}}};
vm.runInContext('renderAgents(root, data)', context);
const flatten = n => [n, ...n.children.flatMap(flatten)];
const text = flatten(context.root).map(n => n.textContent);
assert.ok(text.includes('Primary profile'));
assert.ok(text.includes('Fallbacks (in order)'));
assert.ok(text.includes('astra / gpt-6.3-astra → sol / gpt-6.2-sol'));
assert.ok(text.includes('None'));
assert.ok(text.includes('ACPAuthRequired · Login required'));
assert.ok(!text.includes('ready'));
''', str(script)], check=True, timeout=15, capture_output=True, text=True)


@pytest.mark.skipif(shutil.which('node') is None, reason='Node is unavailable')
def test_archived_runs_have_a_separate_view_and_resolution_link():
    script = Path(__file__).parents[1] / 'src/oh_factory/static/app.js'
    subprocess.run(['node', '-e', r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8').split("window.addEventListener('hashchange'")[0];
function node(tag) { return {tag, children: [], dataset: {}, append(n) {this.children.push(n);}, addEventListener() {}}; }
const context = vm.createContext({URL, document: {querySelector: () => node('div'), createElement: node}});
vm.runInContext(source, context);
const current = {run_key: 'current', job_id: 'current', project: 'demo', status: 'blocked', source: {}};
const old = {...current, run_key: 'old', job_id: 'old', archived: true,
  archive: {reason: 'Superseded by reviewed work', resolved_by: 'https://github.com/a/b/pull/36'}};
context.runs = [current, old];
context.root = node('section');
vm.runInContext('renderRuns(root, runs)', context);
const flatten = n => [n, ...n.children.flatMap(flatten)];
assert.equal(flatten(context.root).filter(n => n.tag === 'li').length, 1);
assert.ok(flatten(context.root).some(n => n.href === '#run=current'));
assert.ok(!flatten(context.root).some(n => n.href === '#run=old'));
context.root = node('section');
vm.runInContext('renderRuns(root, runs, true)', context);
assert.equal(flatten(context.root).filter(n => n.tag === 'li').length, 1);
assert.ok(flatten(context.root).some(n => n.href === '#run=old'));
assert.ok(flatten(context.root).some(n => n.href === old.archive.resolved_by));
assert.ok(flatten(context.root).some(n => n.textContent === 'blocked'));
''', str(script)], check=True, timeout=15, capture_output=True, text=True)


@pytest.mark.skipif(shutil.which('node') is None, reason='Node is unavailable')
def test_log_partial_failure_and_return_navigation():
    script = Path(__file__).parents[1] / 'src/oh_factory/static/app.js'
    subprocess.run(['node', '-e', r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8').split("window.addEventListener('hashchange'")[0];
const pending = [];
let active = 0, peak = 0;
const pre = {textContent: '', scrollTop: 0, scrollLeft: 0};
const status = {textContent: ''};
const panel = {open: true, isConnected: true, dataset: {log: '/api/log?id=A&stage=S'},
  querySelector: selector => selector === 'pre' ? pre : status};
const view = {addEventListener() {}, replaceChildren() {}, querySelectorAll: () => [panel]};
const context = vm.createContext({console, URL, location: {hash: '#run=A'},
  document: {querySelector: selector => selector === '#view' ? view : {},
    createElement: () => ({})}, panel,
  fetch: url => {
    if (!url.startsWith('/api/log')) return new Promise(() => {});
    active += 1;
    peak = Math.max(peak, active);
    return new Promise(resolve => pending.push(value => {
      active -= 1;
      resolve({ok: true, json: async () => value});
    }));
  }});
vm.runInContext(source, context);
const run = code => vm.runInContext(code, context);
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  run("route = renderedRoute = location.hash; routeEpoch = 1");
  const first = run('loadTail(panel)');
  pending.shift()({state: 'available', readable_events: 1, events: [{text: 'old safe event'}]});
  await first;
  const partial = run('loadTail(panel)');
  pending.shift()({state: 'decode-error', readable_events: 1,
    reason: 'A captured SDK event could not be decoded. Retrying on refresh.',
    events: [{text: 'new valid sibling event'}]});
  await partial;
  assert.equal(pre.textContent, 'new valid sibling event');
  assert.match(status.textContent, /Retrying on refresh/);
  assert.match(status.textContent, /Last successful load/);

  const broken = run('loadTail(panel)');
  pending.shift()({state: 'read-error', readable_events: 0,
    reason: 'Log files could not be read. Retrying on refresh.', events: []});
  await broken;
  assert.equal(pre.textContent, 'new valid sibling event');

  const delayed = run('loadTail(panel)');
  run("location.hash = '#run=B'; update()");
  run("location.hash = '#run=A'; update(); renderedRoute = location.hash");
  await run('loadTail(panel)');
  assert.equal(pending.length, 1, 'returning to A must reuse its pending ownership');
  pending.shift()({state: 'available', events: [{text: 'stale response from old route'}]});
  await delayed;
  await settle();
  assert.equal(peak, 1, 'same panel requests must never overlap');
  assert.equal(pending.length, 1, 'fresh A request starts after old response settles');
  assert.notEqual(pre.textContent, 'stale response from old route');
  pending.shift()({state: 'available', events: [{text: 'fresh current-route response'}]});
  await settle();
  assert.equal(pre.textContent, 'fresh current-route response');
})().catch(error => {console.error(error); process.exitCode = 1;});
''', str(script)], check=True, timeout=15, capture_output=True, text=True)


@pytest.mark.skipif(shutil.which('node') is None, reason='Node is unavailable')
def test_review_progress_shows_buffer_and_outstanding_finding_safely():
    script = Path(__file__).parents[1] / 'src/oh_factory/static/app.js'
    subprocess.run(['node', '-e', r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8').split("window.addEventListener('hashchange'")[0];
function node(tag) { return {tag, children: [], dataset: {}, append(n) {this.children.push(n);}, addEventListener() {}}; }
const context = vm.createContext({document: {querySelector: () => node('div'), createElement: node}});
vm.runInContext(source, context);
context.root = node('section');
context.run = {run_key: 'fixture', review_progress: {normal_used: 3, normal_limit: 3,
 buffer_used: 1, buffer_limit: 2, format_repairs: 1, repeated_findings: 2, first_pass: null,
 findings: [{stage: 'plan_reviewer', finding: '<script>unsafe()</script>', disposition: {status: 'unresolved'}}]}};
vm.runInContext('reviewProgress(root, run)', context);
const flatten = n => [n, ...n.children.flatMap(flatten)];
const nodes = flatten(context.root);
assert.ok(nodes.some(n => n.textContent?.includes('3/3 normal · 1/2 buffer')));
assert.ok(nodes.some(n => n.textContent?.includes('unresolved · <script>unsafe()</script>')));
assert.ok(nodes.every(n => n.innerHTML === undefined));
assert.ok(!nodes.some(n => n.textContent?.includes('First pass:')));
''', str(script)], check=True, timeout=15, capture_output=True, text=True)
