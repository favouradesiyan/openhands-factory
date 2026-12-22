# Timed-out check recovery (#26)

## Existing behavior and reuse

Reuse Delivery's existing `reconcile-interrupted` inspection/attestation,
checkout flock, fingerprint, Git head/clean checks, and StateStore recovery
receipt. Do not add a process manager, scheduler, shutdown claim or budget reset.

OpenHands SDK/Agent Server 1.71.1 was inspected at
f3a055dbfb1b66857bf2a2c1bff37ce129989d0a in the existing eight-scenario archive
probe (`docs/sdk-169-archive-lifecycle.md`). Archive success is not an
activation-specific drain guarantee. The extensions watchdog/issue stations do
not own this coordinator's local check subprocesses or persistent recovery state.
Custom code here only closes a gap in the existing coordinator recovery boundary.

A timed-out check is saved as failed+timed_out, but `interrupted_items` only
includes running checks. Enrolled initial delivery refuses retries forever and
its reconciliation explicitly rejects timeouts. Zero-budget/legacy/published
repairs can instead rerun those checks without a drain. Killing the check's
process group does not prove detached child writers stopped.

## Change

Treat any saved timed-out check as interrupted work for every Delivery path.
Normal submit/tick must not rerun it, agents, or publication without explicit
drain evidence. Extend the existing manifest item with `timed_out: true` only
for these checks, binding stale running/timeout manifests separately.

Allow the existing explicit check reconciliation after the operator independently
confirms the coordinator and all check descendants are stopped. Retain the exact
workspace/fingerprint/head/commands/run-id checks and reject dirty work, changed
manifests and active leases. Preserve the original check checkpoint, including
failed status, timeout marker and output, in the recovery receipt. Clear the
active timeout marker only in that transaction; set checks to interrupted so a
new check run is required on resubmission. Do not replay completed agents, reuse
failed checks, clear author identities, or consume/reset repair budgets.
Snapshot checks with an independent deep copy before mutation, omitting their nested
`reconciled` receipt so repeated recovery cannot create recursive history. Update
usage, delivery and troubleshooting documentation with the timeout manifest field,
independent descendant drain requirement and fresh-check/budget behavior.

## Validation

Real SQLite/Git with fake agents and credential-free check subprocesses: initial
repair enabled/zero budget, published repair timeout, repeated restart refusal,
manifest requires explicit drain, stale running-vs-timeout manifest refusal,
dirty/moved checkout, post-reconciliation fingerprint change, new check run
with old failure retained, no agent replay or budget reset, active lease refusal.
A controlled detached writer test verifies no successor is dispatched before
operator drain; terminate and reap every fixture child. Existing interrupted
check and reviewer recovery tests remain passing. Independent plan/code review.

No active runtime or live workspace is changed. Manual jobs, all executor
shutdown proof, concurrent activation exclusion and live Docker acceptance
remain outstanding under #26.
