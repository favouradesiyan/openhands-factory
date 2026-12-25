# Architecture

[Documentation index](README.md) · [Security](security.md) · [Contributing](contributing.md)

The factory adds durable role coordination to OpenHands. It reuses upstream agent
execution and provider adapters instead of implementing another agent framework.

```mermaid
flowchart LR
  A[Admitted issue / approved feature child] --> B[Planner]
  B --> C[Independent plan review]
  C --> D[Implementer]
  D --> E[Local checks at saved SHA]
  E --> F[Independent diff review at saved SHA]
  F --> G[Dry-run result or trusted draft publisher]
  C -- rejection + saved feedback --> B
  E -- failure + saved feedback --> D
  F -- rejection + saved feedback --> D
  G --> H[Maintainer review and merge]
```

## Components and reuse

| Component | Responsibility | Reused foundation |
| --- | --- | --- |
| `config.py`, `auth.py` | Validated local policy and credential preflight | Pydantic, SDK ACP provider presets/credential helpers |
| `executors.py`, `api_fallback.py` | Fresh conversation per stage; provider execution and identity evidence | SDK `Agent`, `ACPAgent`, `Conversation`, LLM fallback and tools |
| `coordinator.py` | Role/model selection, independent-review exclusions, attempt history | SDK conversation lifecycle |
| `delivery.py` | Admission, isolated checkout, bounded repair, checks and draft publication | Git, upstream SCM helpers and dependency parsing |
| `state.py`, `lease.py` | SQLite receipts, budgets, lease ownership and restart reconciliation | SQLite transactions and OS checkout locking |
| `feature.py`, `jira.py` | Approved dependency graph and bounded parallel child delivery | Upstream Jira/SCM adapters; existing delivery gates |
| `autofix.py`, `discovery.py` | Independent reproduction, source-bound findings and promotion | Agent Server disposable Docker workspaces |
| `dashboard.py` | Read-only local projection of persisted runs and evidence | HTTP server and existing run state |
| `plugins/oh-factory` | Pinned dry-run scheduling entry point | Agent Canvas/OpenHands Automations |

Start with the [OpenHands SDK](https://docs.openhands.dev/sdk),
[SDK repository](https://github.com/OpenHands/software-agent-sdk) and
[extensions skills](https://github.com/OpenHands/extensions/tree/main/skills) for
upstream setup and APIs. [Interop](interop.md) identifies station responsibilities;
[vendored notices](../src/oh_factory/_vendor/README.md) record pinned reused code.

## Model and review evidence

An API profile constructs an SDK `Agent`; an ACP profile runs a native provider
adapter through `ACPAgent`. Each role has an ordered same-kind fallback chain.
Reviewers exclude every retained author contributor, including partial attempts.
A fresh profile name or new conversation does not make the same model independent.

Local ACP selection is checked against the raw server `session/set_config_option`
response before each turn. Unknown, conflicting or changed identity fails closed.
API reviewers validate model identity from responses. Requested settings, effective
identity and contributing attempts are distinct state. Legacy unknown provenance
cannot become approved merely by rerunning a different model.

Isolated discovery serializes the SDK's stock `ACPAgent` for Agent Server.
Sending a message queues it with `run=False`. Immediately before triggering
`run()`, the worker marks possible contribution. From then on even a failed
trigger retains unknown authorship unless the completed response proves identity.
SDK 1.67.0 exports no equivalent of the local adapter checks.

## State, leases and repair

SQLite stores runs/stages, conversations/evidence IDs, attempts, contributor
history, provider cooldowns, delivery source and checkout receipts, repair claims,
feature graphs and findings. Keep the DB, checkouts and conversation artifacts
under one persistent operator-owned boundary. A dashboard read does not migrate or
repair a delivery. Do not move or edit an active DB independently of its workspaces.

Delivery obtains an owned renewable lease and checkout lock. Sensitive transitions
recheck ownership. Initial repair reservations are atomically claimed and bounded
by saved policy, not by today's config. Full chronological review/check feedback
is supplied to subsequent author and reviewer turns. Oversize history blocks rather
than silently dropping instructions. Three normal repair rounds plus two buffer
rounds is a cap, not a guarantee that an invalid task will become correct.

An expired lease is not proof that an agent process stopped. Uncertain writers or
checks require `WorkspaceDrainRequired`; replacing them safely is the remaining
[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) runtime gate.
Provider fallback handles availability only when the attempt's contribution and
handoff state permit it. Every delivery-governed stage, including a feedback child,
follows one rule: proof of no contribution settles the stage as `pending`; without it the
stage stays `running`, with an `uncertain` attempt, until operator reconciliation. The
checkout lock excludes live coordinators only and is never evidence of worker exit.
A local Git timeout, or a signal that kills Git, in the delivery checkout saves a `git_timeout`
marker under the lease, which closes the same gate until reconciliation. It settles once the resumed
coordinator verifies the fingerprint, before the factory's own commit changes the checkout.
Outside the marked windows below, that marker is saved only after Git died. If the save fails or is
not confirmed, nothing guarantees the gate: the operator must
[stop and drain](troubleshooting.md#database-error-after-git-was-killed) before any retry.
For Git between the author's return and the start of checks, and for the stage-baseline Git that
`partial_work = "reset"` runs, the marker is saved before Git runs and cleared after it returns, so a
killed coordinator leaves the gate closed. Clearing it after the author's work also settles an
enrolled author's saved dispatch, so an ordinary refusal can resume. A planner or reviewer leaves nothing
to commit, so its completion transaction removes its own dispatch, matched by stage and earlier attempt.
A failed enrolled stage settles its dispatch in the transaction that blocks the stage. Every write that
records the failure first requires the dispatch captured before the invocation; if it changed, the stage,
attempts and delivery stay as they are and `StateReconciliationError` stops the run.
Any other saved dispatch stays and still refuses.

An unpublished ordinary delivery enrolled in initial repairs also saves a pending `source-check`
before checking the branch, HEAD and clean tree for each incomplete stage. Dispatch waits for
the clearing save. The caller must match durable state apart from the timestamp and boolean
auth recovery after `SCMAuthRequired`. A conflict or uncertain opening stops before Git. Opening,
clearing and failure recording use the whole-record comparison and failed-clear rule described below for
the publication gate. Both inspections stamp their marker, and a timeout that replaces it keeps the stamp:
reconciling an inspection never settles a finished author's dispatch.
This excludes Autofix and any publication history, including retained rows without a URL.
Finished-commit resume, repair admission and retry inspection still lack this protection. A local
drain cannot confirm remote writes.

Every publication gate saves a pending `delivery-gate` marker before its first Git command and clears it
before returning: at final approval, before the publication intent, before each push, draft write and
watchdog status, at feedback entry and after the feedback verifier. The working record must equal the
saved one first, so callers save their own changes before the gate. The marker never spans a provider
write. The opening save, the clearing save and the recording of a gate failure each compare the whole
saved delivery, apart from its timestamp, inside their owned transaction. A change made by another
connection after the precheck, while Git runs or before the failure is recorded is therefore kept, and the
gate stops before the provider write. After a failed clear, the coordinator checks ownership and reads the
delivery again. Only a marker that is still saved permits failure recording; anything else raises
`StateReconciliationError` and writes nothing more.

The same comparison covers the post-author marker and commit saves, the approval, publication intent and
settlement saves, watchdog receipts, and feedback saves and refusals. When a settlement, watchdog receipt or
verifier save has an unknown outcome, the failure may replace only the record that was read back. Provider
refusals during publication, feedback and watchdog handoff, and repaired-commit replay receipts, use the same
comparison. Other check execution and recovery paths remain separately scoped.

A settled draft has a valid recorded number, a completed exact-commit review, passing checks and no
active repair or publication intent. This is derived from saved evidence, not stored. Whatever error or
reconciliation changed its displayed status, it resumes through feedback and watchdog handoff and is not
published again. Published Autofix keeps its saved base here even if its draft URL is missing, and an
enrolled draft skips the initial repair command policy; the URL is
restored only from the exact recorded, owned draft. The feedback verifier's evidence ID and model are
saved before the gate that follows it. A resume reuses that result or refuses, and never runs a
replacement.

When failure recording is uncertain, `StateReconciliationError` carries a sanitized diagnostic
through lease cleanup and stops polling. Cleanup also preserves an explicit `LeaseLost`.
Even if a later dispatch fails, the scheduler collects submitted workers before releasing their
reservations. A `KeyboardInterrupt` or `SystemExit` stored by a worker is that child's failure and
does not skip its siblings; an interrupt of the scheduler itself still propagates.
The scheduler saves completed sibling results with the feature block under its lease.
If ownership changes or that write fails, the stop is unconfirmed.
Operators must [inspect the saved state](troubleshooting.md#database-error-after-git-was-killed)
before retrying.

Before a reset, the coordinator saves retry or fallback history, any cooldown and the enrolled
attempt's no-contribution proof together. If the reset fails between attempts, the lease owner
can remove the matching initial dispatch in the transaction that blocks the stage and run.
Delivery reloads the result before recording the Git error.
An uncertain checkpoint, marker opening, block or reload stops further failure writes.
[Historical recovery](git-drain-plan.md#limits) requires the current pending baseline marker.

With a saved `checkout_install` receipt, the coordinator also marks Git verification at the
canonical path after restoring the original, before moving the original aside and after installing
the replacement (including a first delivery). Each `checkout-install` marker ends before any
rename or final receipt removal. An interruption of the marked check itself is gated. A helper left by an earlier unmarked check is not detected.
Other Git in the delivery
checkout has no advance marker; see the [limits](git-drain-plan.md#limits).
A prepared checkout that is not installed yet holds no agent work, so it needs no drain. Its
receipt is marked `unverified` before Git runs there; if Git never returns or is killed by a
signal, the next attempt abandons that directory and clones again. This isolates only writes confined to that directory.
A separate transaction checks the owning lease
(including a parent scan lease), saves the cooldown and records a `circuit`
attempt and event before a delivery stops for drain. Ordinary fallback
records its reason and circuit together. Neither path grants a repair round.

## Supervised manual execution

Manual admission holds the database's file lock, then the job lease. Short owned
SQLite transactions open a workspace-bound operation with each attempt and settle
it with durable completion. A failed turn can retain its original blocked diagnostic
while the operation still prevents dispatch. Contribution evidence governs author
identity only. A drained [manual recovery](usage.md#recover-a-manual-smoke-job)
archives the inspected checkpoint and reserves its fingerprint. The replacement
attempt consumes that receipt atomically. Receipts are exclusive, except between jobs
with persisted legacy-bind provenance on the exact same directory identity. Each still
checks its own fingerprint, and an open operation blocks them all. A job ID has one durable
owner: new manual jobs cannot use delivery's `PROJECT:issue-N` IDs, and delivery, holding the
job lease, refuses an ID with an existing manual job before touching runs or checkouts. Successful returns still permit supervised
progress without confirming runtime shutdown.

## Publication and restart reconciliation

The gate binds admission/requirements, checkout source, checked SHA, check commands,
independent review and current clean HEAD. The publisher uses a trusted temporary
Git repository and scoped credentials rather than agent-controlled Git settings.
It reconciles a reserved branch, exact remote SHA and owned draft marker after an
interrupted push/create. It never force-adopts an unexpected remote head or ready PR.
After first publication, every push and metadata write is bound to the recorded draft
number, and settlement is saved before the active intent is dropped from working state.
GitLab additionally binds instance and numeric project identity, verified checkout
receipts and project-token write authority.

Restart reconciliation preserves history and repair counters. Completed work is
reused only when its input evidence is still valid. Failed state adoption raises
`StateReconciliationError`; outer handlers must not overwrite a successor owner's
state. Published-draft feedback uses its own persisted budget and current-head
provider evidence. Merges remain a maintainer/upstream delivery responsibility.

The detailed contracts are in [delivery](delivery.md), [features](features.md),
[feedback](feedback-plan.md) and [fallback integration](fallback-sdk-prerequisites.md).

Delivery evidence mutations validate current lease ownership in the same SQLite write
transaction as the mutation. The supplied token must govern the target: feedback children
use their issue parent's lease, autofix stages use their project's scan lease, and feature
and mirror writes use their feature scheduler lease. Feedback children are recognized by the
complete issue ID and finding digest; embedded markers in project names confer no ownership.
Reconciliation validates every item's governing lease before settlement. Mirror tokens also
bind to the feature.
An unowned initialization or operator write is refused while that governing lease is live.
Initial repair admission retains its stronger exclusive transaction and final ownership check.

Lease expiry or release does not establish worker shutdown. An interrupted delivery stage
or check is blocked until explicit operator reconciliation. The receipt preserves attempts,
conversations, findings and contributor identity. Its workspace fingerprint remains active
until the reconciled work starts a new attempt/check run, completes, or its feedback receipt
is durably retired as obsolete. A changed fingerprint blocks resumption; restoring it allows
resumption using the same drain receipt. The separate #26 runtime safety gate and #46
executor lifecycle investigation remain required; this durable-state fence does not close them.

Retained completed reviews that contain no usable decision have a separate operator-only
`reconcile-review` path. Its exact-state transaction stores the original reviewer row,
baseline and attempt-history reference, then marks only that reviewer pending. The existing
fingerprint fence applies on resume. Repair reservations, author provenance and review progress
are unchanged. The retired output, and the plan approval behind a diff review, must match the digest and
finish event saved at completion. See the [reuse and recovery plan](review-recovery-plan.md) and
[operator procedure](usage.md#recover-a-retained-unusable-review).
