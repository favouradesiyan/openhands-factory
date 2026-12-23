# Local Git timeout recovery (#26)

## Problem

The coordinator runs Git with a 120-second limit. A timeout kills and reaps Git itself, but not
the helpers it started, such as a clean filter configured in the checkout. The factory saved an
ordinary error and no drain marker, so a zero-budget or published-repair delivery could run
another agent, and push, beside a helper that was still writing. Enrolled deliveries had the
same gap after a commit intent was saved. Before that, they stopped with no way to reconcile.

A coordinator killed while Git runs is worse: it never sees a timeout, and Git itself can survive as
well as its helpers. The checkout lock is released and the lease expires, so a successor could
commit, check, review and push beside the old Git. The second part of this change closes that gap for
the factory's own Git between the author's return and the start of checks.

## Reuse survey

| Surveyed | Decision |
| --- | --- |
| Extensions stations and watchdog (see the [writer handoff survey](writer-handoff-plan.md)) | They do not own this coordinator's host Git processes |
| SDK/Agent Server archive ([probe](sdk-169-archive-lifecycle.md)) | No shutdown proof for host Git children |
| SDK 1.73.1 at `4193e0421bc7cc2de24375888e46ff2985fbf751` (source survey by the root maintainer session for #26, not a probe run) | Host Git is still outside the archive boundary, so an upgrade would not replace the marker |
| Factory lease, checkout lock, fingerprint, `commit_intent`, repair ledgers | Reused unchanged |
| Factory interrupted items, recovery gate, `reconcile-interrupted`, receipts | Extended with one item kind |

New code is one typed exception (`GitTimeout`), one marker in the saved delivery, one context
manager that records timeouts escaping the normal failure path, one that saves the marker before
post-author Git, and one field in the existing `checkout_install` receipt. Only the coordinator knows
which directory it was about to install, or that it is about to run Git. There is no process manager,
dependency, database schema, manifest format or configuration change.

## Behavior

- A timeout in the delivery checkout saves `git_timeout` with a run ID, the Git subcommand and the
  time. Arguments and output are not saved. `submit` and `tick` then stop for a drain.
- Post-author Git covers the diff policy, staging, commit and diff steps between the author's return
  and the start of checks. Before any of it runs, the factory saves `git_timeout` with a new run ID,
  the operation `post-author` and `pending: true`. If that save fails, no Git runs.
- The pending marker is cleared once Git has returned: on success, on an ordinary Git or factory
  refusal, and on output that is not valid UTF-8. It stays after a coordinator crash, Ctrl-C, a lost
  lease, a failed clearing save or any other unexpected error. Recovery is the same as for a timeout.
- A timeout inside that step replaces its own pending marker with the exact subcommand, so there is
  one item to reconcile. A later timeout keeps an earlier crashed marker under `superseded`.
- If an interrupted stage or check already gates the delivery, no Git item is added.
- Another Git timeout replaces the run ID, which voids earlier manifests. The old marker is kept
  under `superseded`.
- The manifest item has exactly `git`, `run_id` and `operation`. A dirty checkout is allowed because
  it may hold a finished author's work; the fingerprint binds it.
- Reconciliation moves the marker into the recovery receipt. The next `submit` checks the
  fingerprint, archives the receipt in `recoveries` and continues. Completed agents are not
  replayed, and budgets do not change. A pending commit intent still needs its exact parent and tree.
- `recoveries` now survives a fresh-evidence restart.
- A timeout in a new clone's own directory adds no `git_timeout`; a retry uses another directory. A timed-out
  network push runs from a temporary repository and keeps using `publication_intent`. Bundling the
  reviewed branch runs in the checkout, so a timeout there does need a drain.
- A prepared checkout is a finished clone that is not installed yet. Before Git verifies it, the
  factory saves `unverified` in its `checkout_install` receipt, and clears it only once Git has
  returned. After a timeout, crash, lost lease or failed save, the next attempt leaves that
  directory alone and clones into a new one. No drain is needed, and budgets do not change.
- If the old checkout was already parked beside the abandoned directory, it is first moved back and
  verified. If something else occupies its place, delivery stops with `CheckoutRecoveryRequired`
  and moves nothing.
- If replacing an `unverified` checkout is refused, for example by `GitFailed`, `SourceMismatch` or
  `CheckoutRecoveryRequired`, the delivery saves that code in place of the earlier error. The marker
  stays until a new clone's receipt replaces it. For an ordinary delivery `tick` then stops retrying:
  fix the cause and run `submit`. An Autofix delivery can still qualify for a source refresh, so
  `tick` may keep retrying it. Refusals that start from an unmarked receipt are still raised, not saved.
- A timeout in the old checkout or the installed replacement still saves `git_timeout` and needs a drain.

## Limits

- The drain is an operator attestation. Nothing here finds or stops a helper.
- Only post-author Git saves its marker in advance. A coordinator crash, lost lease or failed save
  during other Git in the delivery checkout can still leave no marker. This includes the baseline
  reset and clean, checks on the installed checkout, later reads and bundling for a push.
- An enrolled delivery that fails or dies after the author's completion is saved, but before a commit
  intent is saved, can stay blocked with no item to reconcile unless a pending marker survived. This
  includes a failed opening save and returned refusals such as `GitFailed` or `PathNotAllowed`.
- A crash after Git finished but before the marker was cleared asks for a drain that was not needed.
- Git killed by a signal returns an ordinary failure, `GitFailed`, which clears the marker although
  its helpers may survive.
- After an unexpected error in post-author Git, the saved code is that error's own. The next `submit`
  reports `WorkspaceDrainRequired`; `tick` may skip the delivery because it is already blocked.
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
- Abandoning a clone or prepared checkout isolates only writes that stay inside that directory. It is a sibling
  of the delivery checkout, so a helper that writes to a sibling path, an absolute path or a shared
  store outside it is not contained.
- Abandoned directories are neither removed nor listed in `previous_checkouts`. Repeated timeouts
  under `tick`, and refused clones that an Autofix delivery retries, use more disk space each time.
- Receipts saved by older versions have no `unverified` marker, and older versions ignore it. Inspect
  blocked installations before upgrading or downgrading.
- Timeouts saved by older versions are not converted. Inspect those deliveries before upgrading.
- An enrolled reset that times out after a proven no-contribution attempt can stay blocked.

[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) stays open and unattended
publication stays blocked. Worker shutdown proof, Docker teardown and live handoff acceptance are
outside this change.

## Test scope

`tests/test_git_drain.py` uses real Git and SQLite, fake agents and no credentials. A real clean
filter outlives its timed-out Git parent; injected timeouts cover the remaining state edges.
`tests/test_post_author_drain.py` kills a real forked coordinator with SIGKILL while its Git and
filter keep running, for zero-budget, published-repair and enrolled deliveries. Injected save, lease
and interrupt failures cover the marker's other transitions. Neither file exercises a live provider,
tracker or Docker runtime.
The successful retries in the failed-opening-save and returned-Git-failure tests cover zero-budget
deliveries; enrolled deliveries retain the pre-intent limitation above.
