# Writer handoff guard (#26)

## Problem

An agent turn can fail while its process, or a child of it, is still writing. Enrolled
initial deliveries already refused an in-process retry or fallback in that state. Zero-budget
deliveries, published repairs and feedback verifiers did not: an implementer could write a
partial file, hit a usage limit, and have its alternate run in the same checkout. An ordinary
exception also marked the stage `blocked`, which hid it from the restart gate.

## Reuse survey

| Surveyed | What it provides | Decision |
| --- | --- | --- |
| Extensions `software-factory`, `openhands-automation`, `github-delivery-watchdog` | Scheduling, intake, review and publication | No drain ownership protocol to reuse |
| SDK/Agent Server archive, 1.69.0 and 1.71.1 | Conversation archive and teardown | No durable, activation-bound shutdown evidence; see the [archive probe](sdk-169-archive-lifecycle.md). No dependency upgrade |
| Factory `stage_metadata(contributed=False)` | Durable proof that an attempt contributed nothing | Reused as the only automatic release |
| Factory `interrupted_items`, recovery gate, `reconcile-interrupted` | Restart gate, bound manifest and operator attestation | Reused unchanged |
| Factory leases, checkout lock, fingerprint, contributor ledger, repair receipts | Ownership, change detection, authorship and budgets | Reused unchanged |

The custom code only applies the factory's existing rule to every delivery path. It adds no
process manager, schema, manifest format or shutdown claim.

## Rule

A stage belongs to a delivery if the job has a delivery record, or is a feedback child of one.
When an attempt on such a stage fails:

- Proof of no contribution settles the stage as `pending`. Retry, fallback and reset work as before.
- Otherwise the stage stays `running`. The attempt log and stage events record `uncertain` with
  the original code and error, and the run finishes `blocked`. No retry, fallback or reset follows.

A provider cooldown is still saved. Later `submit`, `tick` and restarted coordinators stop at the
existing recovery gate without a new turn, push or resume attempt. Reconciliation keeps history,
partial author files, contributors and repair budgets.

Three cases are deliberately conservative:

- **Construction failures** are gated because the attempt had already started. No proof is invented
  after a constructor throws. Reconciling an author's attempt records an unknown contributor, so
  independent review can still refuse it.
- **Failures after a turn returns**, such as rejected model evidence or a failed save, are gated.
- **`tick` after reconciliation** keeps its existing policy. It can resume a published repair within
  the saved limit of three. An original ordinary exception, such as `RuntimeError`, needs `submit`.

## Limits

- The drain is an operator attestation. The factory does not observe worker exit; an expired lease,
  free checkout lock or closed connection does not prove it.
- Only failures recorded by this version are protected. Stages an older version marked `blocked`
  are not reopened. Drain workers and inspect blocked deliveries before upgrading. Enrolled
  deliveries already stuck without a checkpoint have no manifest route.
- Children left behind by a turn that returned normally are not detected.
- Manual `smoke` jobs now require [drained recovery](usage.md#recover-a-manual-smoke-job)
  after any uncertain dispatch. Standalone discovery scans retain their existing behavior.

[#26](https://github.com/favouradesiyan/openhands-factory/issues/26) stays open, and unattended
publication stays blocked, until exact worker shutdown can be proven and accepted live.

## Validation

`tests/test_writer_handoff.py` uses real SQLite and Git with fake agents and no credentials. It
covers zero-budget, enrolled, published-repair and feedback-verifier paths across retry, fallback,
reset, resubmit, restart and `tick`; refused and accepted reconciliation; a detached late writer;
construction and post-turn failures; and proven no-contribution controls. It does not exercise a
live provider, a real detached agent process or Docker shutdown.
