# GitHub watchdog evidence handoff (#15)

## Reuse survey

Inspected OpenHands/extensions at c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8:
`skills/github-delivery-watchdog/scripts/worker.py` consumes
`software-factory/tests` and `software-factory/review` success statuses, then
checks PR readiness, CI and base currency. It does not produce those statuses.
Use that watchdog unchanged for merge decisions, never add a second scheduler
or merge engine. The SDK runs role conversations; it does not know the factory's
persisted exact-SHA checks, role independence or repair receipts.

Reuse the pinned GitHub HTTP helper, Delivery's existing publication guards,
owned remote checks, leases, SQLite delivery records, and normal tick/submit
recovery. New code only connects those coordinator-owned records to GitHub's
commit status API.

## Scope and contract

- Opt-in `watchdog_statuses = true` for GitHub projects only; false by default.
  Publication dry-run never writes statuses. No GitLab protocol expansion.
- Publish tests/review success only for a finalized owned delivery after
  `_review_checkpoint`, `_gate` and `_publication_guard` validate exact local,
  checked, reviewed and remote SHA, current issue admission and independence.
  The statuses describe local evidence; CI remains an independent watchdog gate.
- Status contexts are fixed, descriptions contain bounded evidence identifiers
  (digest), no task text, secrets or model output. Reuse pinned transport; validate
  status response context/state/id. Never post to a branch name or arbitrary URL.
- Persist each acknowledged status receipt in existing delivery JSON keyed by
  context, SHA, evidence digest and state. Recheck lease and owned remote before
  each write and before saving. Uncertain POST retries may add the same GitHub
  status again; they cannot create a new PR, replay agent work or approve a new
  SHA. No remote response is used as a substitute for local evidence.
- On an interrupted/failed status write retain delivery/evidence and expose a
  dedicated retryable WatchdogStatusFailed error. Normal tick/submit retries the
  handoff under existing lease/checkout lock before feedback processing.
- Published tick's no-change shortcut must not skip missing/partial handoffs.
  Repaired publication produces a new SHA receipt; old SHA success is not copied.
- Before investigating trusted feedback, make review status pending on the old
  SHA; only restore success when feedback is ignored/obsolete and no unresolved
  receipts remain. Confirmed/exhausted/repairing findings keep approval withdrawn.
  Remote-head movement, dirty work, changed requirements/config checks, unknown
  identities and expired ownership fail closed. Prior success is a historical
  attestation, not a promise that future issue edits or later findings are known.
- Keep drafts as drafts. Human readiness remains separate. Unexpected watchdog
  base updates remain rejected by the existing revision ownership boundary.

## Validation

Credential-free real Git/SQLite tests with fake agents and SCM: success, disabled,
dry-run, partial write/restart/lost reply, no agent replay, lease/head/admission
races, invalid evidence/check changes, same-model review rejection, repaired SHA,
feedback pending/ignored/exhausted, tick reconciliation, GitLab config rejection.
Transport tests check exact path/body, malformed replies, sanitized errors and
no redirects. Connected Delivery, feedback, config and docs tests must pass;
independent plan and code review before PR. No live watchdog activation or claim
of end-to-end merge acceptance in this change.

## Independent plan review refinements

Reconcile a fresh feedback snapshot before every attempt to restore success,
including partial handoff retries. Persist the desired transition before POST;
dedupe only the latest acknowledgement, never historical success. Cover lost
pending acknowledgement followed by ignored feedback and success restoration,
multiple findings and partial-handoff recovery without an intervening success.
WatchdogStatusFailed retries enter existing feedback handling without replaying
roles or publishing the draft again. The initial slice excluded Autofix deliveries. The follow-up
[Autofix handoff plan](autofix-watchdog-plan.md) extends it with saved-base
discovery, repaired-replay gates and pending-only legacy withdrawal.
Document Commit statuses:write and human readiness. No live activation.
