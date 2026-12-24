# Feedback coordination: implementation and reuse boundary

The approved issue #6 plan was checked against the stacked checkout at `68965cb`
(including `67405a3` and the subsequent feature-admission/MR-preparation fix),
OpenHands/extensions `c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8`, and installed
SDK/tools 1.67.0 before coding. No review changes were requested.

| Surveyed component | Reuse and boundary |
| --- | --- |
| [github-delivery-watchdog](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/github-delivery-watchdog/scripts/worker.py) | Extract its unchanged read-only `ci_passed` gate, injecting the pinned upstream GitHub JSON transport. This retains exact-head verification, pagination accounting, latest workflow selection and separate push/PR triggers. No merge/update-branch actions are imported. |
| [github-pr-reviewer](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/github-pr-reviewer/scripts/worker.py) | Extract unchanged run ordering, latest-by-group and classification helpers. Use watchdog's workflow/event/branch group when selecting workflow repair candidates; group checks by name and numeric app ID. Validate complete inventories before the watchdog and selector consume them. Draft review requests remain an external station concern. |
| [github-stale-ci-pr-closer](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/github-stale-ci-pr-closer) | Keep warning/closure policies external; it excludes drafts and supplies no repair pipeline. No duplicate close/warning automation. |
| [qa-changes](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/qa-changes) | Keep its interactive QA methodology external. Continue executing configured credential-free checks through Delivery at the exact replacement SHA. No second test runner or QA station. |
| [learn-from-code-review](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/learn-from-code-review) | Historical review learning is external. It intentionally filters bots and does not implement current-head repair admission. |
| SDK Agent/ACPAgent/Conversation and automation metadata | Existing executors already use fresh SDK conversations with persisted evidence. SDK automation helpers supply observability, not cross-process SCM repair receipts, a restart-safe budget or per-role cross-model approval. No new executor, server, Canvas or automation installer. |
| Existing Delivery/SCM/FeatureFactory/Lease | Reuse both providers' trusted publication transport, owned draft checks, requirements snapshots, feature approval/dependencies, capacity, heartbeat, checkout lock, role assignments, strict verdicts and exact-SHA checks/review. |

New custom code is limited to the missing coordination:

- Normalize provider-read findings with immutable event identity, native commit
  correlation and actor metadata. PR-Agent identity requires a configured name/ID
  pair plus provider-reported bot identity. CI uses native check-app/workflow or
  same-project pipeline/job records. Unbound prose claiming a SHA is insufficient.
- Poll published deliveries through the existing submit/tick and feature workers.
  Feature scheduling rotates after the last dispatched child, persisted before
  dispatch, so recurring published polls cannot starve siblings across restarts.
  Persist a receipt before independent verification; verifier conversations use
  the existing diff reviewer role and must differ from the original implementer.
  Recheck provider truth, head, requirements and admission after verification.
- Atomically consume the confirmed receipt, append an attempt and reset implementation
  and diff review under the owned lease. Preserve plan approval and historical role
  evidence. Persist the maximum when first admitting feedback; configuration changes
  and restarts cannot replenish it. Exhaustion retains the confirmed blocker.
- Commit a same-branch descendant, invalidate old checks, and require new configured
  checks and independent exact-SHA approval. Persist old/new publication intent
  before the guarded push; reconcile a completed push without spending again.
- Keep dry-run publication read-only for published feedback: record previews with
  no verification turns, role resets, budget consumption or remote writes.

Validation uses fake transports/executors and disposable local Git checkouts. It
covers provider identity, native head correlation, duplicate and stale observations,
reruns, independent verification and approval, lease/capacity/admission, role/check
failures, crash boundaries, dry-run and restart-persisted repair exhaustion.

## Review correction: CI diagnostics

The verifier cannot contact SCM, so selected CI failures must include diagnostic
evidence before receipt admission. Retain the pinned watchdog/reviewer selection
and existing SDK conversations; neither supplies diagnostics to this coordinator's
credential-free verifier. Reuse the pinned GitHub JSON transport for check annotations and failed-job
inventories from the selected workflow attempt, the isolated
[job-log reader](security.md#github-job-log-downloads) for raw GitHub job logs,
and the hardened extensions
GitLab transport for the verified job's
[trace](https://docs.gitlab.com/api/jobs/#retrieve-a-log-file-for-a-job).
Plain-text output remains bounded. Keep at most 16,384 characters
per diagnostic (log tails), at most ten failed workflow jobs and the first 100
check annotations; label truncation and redact the publisher token. Diagnostic
read failures block polling before a receipt is created, allowing a later retry.
No SCM access is added to agents and no repair pipeline or executor is duplicated.

JSON GET reuse completes only the transport-read slice of #15. Write transport,
role skills, watchdog lifecycle and revision ownership remain follow-up work.
Verification is credential-free; live GitHub acceptance is a later maintainer step.
