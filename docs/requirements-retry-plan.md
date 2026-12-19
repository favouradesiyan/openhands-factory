# Explicit requirements recovery (#15)

An ordinary delivery currently blocks when its issue title or body changes. This
slice adds an operator-authorized re-plan for an unpublished, quiescent delivery.
It does not make polling accept arbitrary requirement edits.

## Reuse survey

- OpenHands/extensions `c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8`,
  `skills/github-issue-to-pr/SKILL.md`, provides polling, per-label conversations,
  and cleanup. It does not own this factory's issue snapshots, independent role
  approvals, or persisted repair budget.
- SDK 1.67.0 `Conversation` already handles conversation persistence. Retain the
  existing executors and new-conversation lifecycle; do not add another runner.
- Reuse Delivery admission, capacity lease, checkout lock, issue snapshot,
  workspace fingerprint, and normal submit pipeline. Reuse SQLite's owned
  transaction and the initial-repair evidence/retirement pattern. The only new
  coordination is authorization to supersede one issue snapshot with another.

## Boundary

`retry --project NAME --issue NUMBER --plan` returns a manifest binding the old
and current issue snapshots, destination, workspace fingerprint, owned HEAD,
consumed repair count, saved evidence checkpoint and effective configuration
(including all role fallback profiles). The operator supplies a reason and applies it using
`--manifest FILE`. Recheck the entire manifest under the existing lease and
checkout lock immediately before admission, then continue through normal submit.

Only ordinary, standalone, unpublished deliveries enrolled in initial-repair v2
qualify. Require an existing snapshot and `RequirementsChanged` block, matching
configuration/identity, clean owned work, and remaining persisted repair budget.
Reject active/interrupted workers, unknown contributors, pending drain or checks,
unsettled commit intents, publication intents, remote branches/drafts, feature or
Jira membership, and Autofix provenance. Those cases need their existing recovery
or revision-ownership flow.

Recheck source membership, finding association, job and stage evidence in the
owned exclusive transaction. Admission errors escape before ordinary failure
recording can overwrite the old block or a committed-but-unacknowledged revision.
Atomically retain the old task, snapshot, stage rows, checks and approval in a
requirements receipt, charge one existing repair round, and install the new task
and snapshot. Preserve the checkout, commits, attempt/conversation history,
contributor identities, old review findings and budget limit. Invalidate every
role's cached output/input and all prior checks/approval. Retire active reviewer
model histories while retaining their identities in snapshots; author identities
continue to constrain independent review. Clear only obsolete
dispatch and commit checkpoint fields after validating their settled state.

A crash after this transaction leaves a pending revision for `submit`/`tick` to
resume. Replaying the old manifest cannot charge another round. Every subsequent
plan, implementation and review uses the new requirements, while old findings
still require explicit dispositions. Final publication retains its existing
fresh requirements/lease/identity/exact-commit guards.

## Verification

Credential-free SQLite and real Git fixtures cover successful recovery and fresh
evidence, restart after the admission transaction, stale manifests/requirements/
HEADs, budget exhaustion, busy lease/checkout, unknown or interrupted writers,
remote publication and special-source refusal, and dry-run without SCM writes.
CLI and documentation checks cover the public command. Live provider behavior
and release/runtime activation are separate acceptance work.
