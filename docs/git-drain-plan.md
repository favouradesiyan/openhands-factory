# Local Git timeout recovery (#26)

## Problem

The coordinator runs Git with a 120-second limit. A timeout kills and reaps Git itself, but not
the helpers it started, such as a clean filter configured in the checkout. The factory saved an
ordinary error and no drain marker, so a zero-budget or published-repair delivery could run
another agent, and push, beside a helper that was still writing. Enrolled deliveries had the
same gap after a commit intent was saved. Before that, they stopped with no way to reconcile.

## Reuse survey

| Surveyed | Decision |
| --- | --- |
| Extensions stations and watchdog (see the [writer handoff survey](writer-handoff-plan.md)) | They do not own this coordinator's host Git processes |
| SDK/Agent Server archive ([probe](sdk-169-archive-lifecycle.md)) | No shutdown proof for host Git children |
| Factory lease, checkout lock, fingerprint, `commit_intent`, repair ledgers | Reused unchanged |
| Factory interrupted items, recovery gate, `reconcile-interrupted`, receipts | Extended with one item kind |

New code is one typed exception (`GitTimeout`), one marker in the saved delivery and one context
manager that records timeouts escaping the normal failure path. There is no process manager,
dependency, database schema or configuration change.

## Behavior

- A timeout in the delivery checkout saves `git_timeout` with a run ID, the Git subcommand and the
  time. Arguments and output are not saved. `submit` and `tick` then stop for a drain.
- If an interrupted stage or check already gates the delivery, no Git item is added.
- Another Git timeout replaces the run ID, which voids earlier manifests. The old marker is kept
  under `superseded`.
- The manifest item has exactly `git`, `run_id` and `operation`. A dirty checkout is allowed because
  it may hold a finished author's work; the fingerprint binds it.
- Reconciliation moves the marker into the recovery receipt. The next `submit` checks the
  fingerprint, archives the receipt in `recoveries` and continues. Completed agents are not
  replayed, and budgets do not change. A pending commit intent still needs its exact parent and tree.
- `recoveries` now survives a fresh-evidence restart.
- A timeout in a new clone's own directory adds no marker; a retry uses another directory. A timed-out
  network push runs from a temporary repository and keeps using `publication_intent`. Bundling the
  reviewed branch runs in the checkout, so a timeout there does need a drain.

## Limits

- The drain is an operator attestation. Nothing here finds or stops a helper.
- A coordinator crash, lost lease or failed save during Git can leave no marker.
- Timeouts before the lease is held are not recorded. This includes polling and the first read that
  `submit` makes for a published legacy Autofix delivery. That read can run Git even when a saved
  marker already gates the delivery; it starts no successor agent or push.
- Timeouts during `reconcile-interrupted`, `retry --plan` and `reconcile-review --plan` are not
  recorded. Check for helpers and generate a fresh plan after any of them.
- A Git timeout while a stage or check item is open does not change that item's identity. Check for
  Git helpers too before attesting, and discard a manifest generated before the timeout.
- A timeout caught outside normal failure recording saves the marker but leaves the displayed status
  unchanged until the next `submit` reaches the recovery gate.
- Helpers left by a Git command that succeeded are not detected.
- A prepared replacement checkout that times out during verification can be reused without a drain.
- Timeouts saved by older versions are not converted. Inspect those deliveries before upgrading.
- An enrolled reset that times out after a proven no-contribution attempt can stay blocked.

[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) stays open and unattended
publication stays blocked. Worker shutdown proof, Docker teardown and live handoff acceptance are
outside this change.

## Test scope

`tests/test_git_drain.py` uses real Git and SQLite, fake agents and no credentials. A real clean
filter outlives its timed-out Git parent; injected timeouts cover the remaining state edges. It
does not exercise a live provider, tracker or Docker runtime.
