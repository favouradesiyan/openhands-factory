# Troubleshooting

## A provider error was saved as a completed review

Use the [operator review recovery procedure](usage.md#recover-a-retained-unusable-review)
only after inspecting the exact conversation and confirming worker exit and no usable
review findings. `reconcile-review --plan` is read-only; applying its manifest marks only
that reviewer pending. Existing repair receipts and their limit are unchanged.

`ReviewRecoveryUnavailable` means this is outside the narrow supported initial-delivery
case, or the review contains a decision/progress marker or already consumed evidence.
Keep those findings and use normal repair or separate source/ownership reconciliation.
It also means that the completion proof is missing or differs from the saved text: restore a
trusted backup or use the [older checkpoint guidance](delivery.md#older-review-checkpoints).
`ReviewRecoveryConflict` means the manifest, input, configuration, prerequisites or
attestation is invalid or changed; inspect the current state and request a fresh plan.
When a completed stage cannot be reused, `StateReconciliationError` retains the original refusal
code and message while preserving its output and evidence. Resolve that diagnostic; do not reset
the completed stage merely to obtain another answer.
`WorkspaceDrainRequired`, `LeaseActive` and `HeadMismatch` retain their existing meanings:
do not remove history, overwrite files, or reset the budget to bypass them. A fresh rejection
after recovery can still produce `InitialRepairBudgetExhausted`.

[Documentation index](README.md) · [Usage](usage.md) · [Security](security.md)

Start with `oh-factory status -c CONFIG --job-id ID` and the dashboard's last
review/check evidence. Distinguish an unavailable provider from rejected work and
from unsafe ownership. More retries cannot repair missing credentials, an unknown
model identity, changed requirements or a still-running old writer.

## First checks

1. Run `validate`; fix the exact field/path it reports. `ConfigError` means missing
   config, invalid TOML/schema, unknown project or another invalid CLI input.
2. Run `doctor --project NAME`. It checks local credential presence and saved
   cooldowns, not live model access or publisher scopes. `ready` is not a successful
   inference call. A `Blocked` cooldown line shows when the saved circuit expires.
3. Read the stage's final output, full chronological feedback and attempt history.
   A `ReviewRejected` is not a provider outage. `ReviewFormat` means the protocol
   verdict is malformed, not necessarily that the proposed code is wrong.
4. Inspect checkout/lease/process ownership before retrying. Keep DB and workspace
   together. Never delete state to obtain a new budget or manually mark a failed
   review approved.

### Dashboard and historical runs

`Failed to fetch` in the log pane can mean the local server stopped, the request
failed or artifacts are unavailable. Check the CLI server process and loopback URL,
then the run's persisted state. A bounded/redacted output preview is intentional;
full evidence remains in operator-controlled artifacts. An empty events list does
not establish that nothing happened.

When a replacement PR resolved an old run, archive the historical card explicitly:

```sh
oh-factory archive-run -c CONFIG --job-id ID \
  --resolved-by https://github.com/OWNER/REPO/pull/NUMBER \
  --reason 'Superseded by reviewed work'
```

`--state-db PATH` optionally selects the existing DB. This is an operator annotation,
not cancellation, resume or approval. It retains original errors, stages, attempts
and execution state and opens the existing database without normal state migrations.
Active runs, live leases and running stages cannot be archived. The dashboard hides
archived cards by default; open `http://127.0.0.1:8080/#history` to see them with the
resolution link. Original direct run links still work. New activity/lease makes a
run visible again. Do not archive unresolved work merely to clear the screen.

## Readiness and provider failures

A finished review containing provider-routing text can come from an adapter
that incorrectly finalized a failed turn as successful. Repeating that review
can spend the format-repair budget without producing a review. Codex ACP 2.16.2
fixes the producer-side ACP v1 terminal-error path; the factory SDK's default
adapter pin remains 2.2.2. Use the credential-free
[released adapter contract](provider-failure-contract-plan.md) before considering
an upgrade. Do not classify quoted task text as a provider error or clear saved
repair receipts. The full remote error/identity path and worker-drain prerequisite
remain separate from this local verification.

| Code | Meaning and recovery |
| --- | --- |
| `ApiKeyMissing` | Named model-key variable is absent. Load it securely into the actual coordinator environment, then retry. |
| `ACPAuthRequired` | Native login is absent/expired. Sign in as the runner's OS user, or select approved key auth. |
| `ApiAuthRequired` | Endpoint rejected credentials. Check the named key, endpoint and account permissions. |
| `AuthConflict` | Native login would override requested key mode. Separate provider homes/login from the key-auth runner; do not erase a personal login blindly. |
| `ACPSpawnError` | Adapter command could not launch. Install approved CLI/Node tools and fix trusted argv/PATH/permissions. |
| `ACPStartupTimeout` | Adapter startup exceeded its bound. Inspect installation, transport and startup logs; retry only after ownership is safe. |
| `ACPTimeout` | Prompt timed out. A delivery stops with `WorkspaceDrainRequired`; drain the worker before another writer starts. |
| `UsageLimit` | Provider allowance exhausted; a cooldown is saved. Eligible fallback candidates are tried when the failed turn proved it contributed nothing. A delivery without that proof stops with `WorkspaceDrainRequired`. |
| `ProviderUnavailable` | Recognized transient provider/transport failure. Bounded retry/fallback handles it under the same no-contribution rule; inspect service availability if all candidates fail. |
| `ProfileUnavailable` | Saved circuit is still cooling down. Wait for expiry; do not reset counters manually. |
| `NoUsableProfile` | Every candidate failed readiness, availability or independence. Read each attempt reason and configure a usable independent candidate. |
| `FallbackConflict` | API chain repeats a model/endpoint pair. Use distinct valid profiles rather than aliases to the same execution target. |
| `ModelIdentityMissing` | Server/history lacks independently verified model provenance. Update/verify the adapter protocol and reconcile old evidence; a requested model string is insufficient. |
| `ModelMismatch` | Server/response identity differs or changed. Use its exact supported selector and obtain fresh evidence; do not accept an alias silently. |
| `ModelConflict` | Reviewer overlaps retained author contributors or verification lacks independence. Add a genuinely distinct verified model or safely reconcile discarded work. |

A `circuit` attempt records availability even when no fallback ran. Check
the active expiry in `status` and resolve any drain independently. A transient
outage with retries remaining can require drain without opening a circuit.
If initial delivery stops during backoff, resubmit the same issue. The remaining
wait resumes when the pending attempt has a matching checkpoint proving that
no writer contributed during that dispatch. Follow the drain guidance if the
checkpoint is missing or stale. A proven no-contribution fallback saves the same checkpoint
atomically with its circuit and attempt record, so interruption before the next profile starts
can resume without consuming a repair reservation.

For isolated `Blocked`, `ConversationRunError` or `IsolationUnavailable`,
check the disposable server and provider availability before retrying the scan.
SDK 1.67.0 can flatten quota and runtime failures into the same event. No
automatic provider retry follows ambiguous evidence. For `ModelConflict`
with isolated ACP, switch to distinct response-backed API roles and obtain
fresh evidence. Existing unknown contributors still prevent approval.

Native cooldown is persisted, so restarting does not immediately reuse a known
exhausted primary. After expiry the primary is eligible again. Retry, fallback and
`partial_work = "reset"` cannot continue any delivery (zero-budget, enrolled, published
repair or feedback verification) when an attempted agent's contribution/drain status
is uncertain; that is `WorkspaceDrainRequired`, not another provider retry.

## Review, checks and workspace ownership

| Code | Meaning and recovery |
| --- | --- |
| `ReviewRejected` | Reviewer found unresolved defects. Read and address the actual feedback; new eligible deliveries carry it through bounded repairs. |
| `ReviewFormat` | Final verdict is missing, duplicated or malformed. Require one final `VERDICT: APPROVE` or `VERDICT: REJECT` and, after rejection, the prompted `REVIEW_PROGRESS` report with every receipt disposition; the repair loop retries only the reviewer within the same cap. |
| `ReviewLimit` | Historical runner exhausted its review rounds. Inspect preserved feedback and subsequent replacement work; current policy does not silently reset legacy runs. |
| `CheckFailed` | A configured local check or the repaired-commit Autofix replay failed. Inspect `checks.results` and `checks.autofix_replay`; fix the implementation against the recorded expected output. Keep untrusted reproducer execution inside the disposable workspace. |
| `InitialRepairBudgetExhausted` | Five shared initial reservations are consumed. Diagnose recurring defects/scope or orchestration; do not increase beyond the three-plus-two cap or reset state. |
| `RepairBudgetExhausted` | Persisted published-draft repair budget is consumed. Review the confirmed finding and explicitly plan recovery; config changes do not replenish it. |
| `InitialRepairConflict` | Saved policy, input or repair claim disagrees with current state. Preserve evidence and reconcile the exact conflicting receipt. |
| `PromptRedactionLimit` | A role or feedback-verifier prompt exceeded the redaction bound and was not sent. Saved checks and evidence stay unchanged. `tick` does not resume it; repeating `submit` blocks again. Use the replacement recovery below. |
| `InitialRepairHistoryTooLarge` | Complete initial-repair history or any prompt on that path (including check output, preserved recovery findings and continuation instructions) exceeds the redaction/prompt bound. Preserve evidence and use the replacement recovery below. |
| `InitialRepairNoProgress` | An implementation repair left the commit that failed checks unchanged. Stop intake and inspect the failing check or implementation. Resubmitting the unchanged checkout reports the same code without running an agent or the checks again. Do not edit the checkout to get past this stop. Deliveries stopped by an older version can report `WorkspaceDrainRequired` instead, with nothing to reconcile; preserve their checkout and history. Preserve all receipts and the remaining budget; do not rerun flaky checks until they pass. Diff-review rejections separately permit explicit evidence-backed reversal of identical content. |
| `WorkspaceDrainRequired` | A prior writer, check or local Git command may still run. Stop intake, identify/drain it and reconcile ownership before replacement; #26 is the remaining automatic handoff gate. |
| `CapacityUnavailable` | Global/project/feature worker capacity is occupied. Wait for admitted work to finish; increasing concurrency does not resolve dependencies or ownership. |
| `LeaseActive` | Another worker still owns the job. Wait or inspect that worker; do not steal its lease. |
| `JobOwnershipConflict` | A manual job already uses this issue's `PROJECT:issue-N` ID. Delivery changed nothing. Inspect it with `status`, then finish or retire it through [manual recovery](usage.md#recover-a-manual-smoke-job) with the same ID. Completion or retirement does not hand the ID to delivery: remove the ready label from this issue and deliver the task from a new one. `tick` still tries other issues and reports this code only when nothing else progressed. A feature child waits with this code while its siblings continue; it cannot proceed under this issue number. Never delete the manual record to free the ID. |
| `LeaseLost` | This worker no longer owns its lease. Stop its activity and inspect the current owner before resuming. |
| `DirtyWorkspace` | Required clean/reset baseline is not safe. Preserve local work and reconcile it; never clean/reset unknown changes to bypass the gate. After a commit was checked or reviewed, files that appeared later are left unstaged: move them aside, then run `submit`. |
| `HeadMismatch` | Checkout branch/HEAD, checked input or expected source moved, or the base branch disappeared. Inspect ownership and obtain new checks/review for approved changes. Older ordinary-issue runs stopped with `base changed before initial repair admission` can resume with the same `submit` after upgrading; retain their checkout, database and repair history. Remote base advancement alone no longer blocks these repairs. |
| `CheckoutRecoveryRequired` | Interrupted checkout installation has incomplete/unsafe receipts. Preserve both locations and verify source/destination before recovery. After a timeout in a prepared checkout, it can also mean that something occupies the delivery path while the old checkout is still parked in `*-previous`; move the unexpected directory aside, then retry `submit`. |
| `CheckoutSourceUnverified` | GitLab checkout lacks matching numeric destination/base receipt. Reconcile using historical ownership evidence, not today's namespace occupant. |
| `StateReconciliationError` | Owned state adoption failed. Do not write a replacement terminal status. Inspect DB lock/owner and preserved receipts, then retry safe adoption. If a signal or timeout may also have stopped Git, first follow [database error after Git was killed](#database-error-after-git-was-killed). After a publication settlement, make the database readable and run `submit`; the stored intent or settled record decides what remains. |
| `GitFailed` | Git operation failed. Read command diagnostics, repository state and credential-free environment; retain unknown work. If it stopped the commit of finished author work, fix the cause and run `submit`; the author is not replayed. A negative exit such as `exit -9` means a signal killed Git, and its helpers may still be running. In the delivery checkout this saves a drain item, and `submit` reports `WorkspaceDrainRequired`: follow the [Git steps](#local-git-timeouts). An ordinary exit code, including 128 or 137, creates no item. Some cases still create no item and do not block a retry: Git in another directory, Git run before the lease was held or by a `--plan` command, records saved by older versions, and a [failed marker save](#database-error-after-git-was-killed). So after any negative exit, stop intake and `tick`, then stop helpers using the delivery checkout, prepared or abandoned `*-checkout-*` directories and `*-previous` before any retry. Do not use `unverified` to decide whether a retry is safe: it can survive restoration while a helper is running in the original delivery checkout. Abandoning a prepared directory does not prove that workers elsewhere stopped. Authenticated Git accepts HTTPS without redirects: after a GitHub rename/transfer, update `repo` to its current name. Global/system Git config is ignored; see [environment compatibility](security.md#credentials-and-environment) for repository-local settings and remaining ignore/attribute-file limits. |
| `GitTimeout` | A local Git command exceeded 120 seconds. Git was killed, but its filters or other helpers may still be writing. If the delivery then reports `WorkspaceDrainRequired`, follow the [Git timeout steps](#local-git-timeouts). If the command ended in a database error instead, follow [these steps](#database-error-after-git-was-killed). A timed-out new clone or prepared checkout needs no drain: retry `submit`, which clones into a new directory. Leave the abandoned `*-checkout-*` directory alone until its helpers exit. Only writes inside that directory are isolated; if a helper can write to sibling, absolute or shared paths, stop it before retrying. If the replacement is refused, `status` shows the new code: fix that cause, then run `submit`; `tick` does not resume an ordinary delivery. `tick` may keep retrying an Autofix delivery that still qualifies for a source refresh, and each new clone uses more disk space, so stop intake while you fix it. |
| `EmptyDiff` | Implementation made no deliverable code change. Check task/checkout and ask the implementation to satisfy its acceptance criteria. |
| `EmptyRepair` | Confirmed repair produced no diff. Revisit the finding and implementation before consuming more work. |
| `PersistentStateRequired` | Operation needs durable SQLite state. Configure a persistent DB and associated workspace, not an ephemeral/in-memory store. |

## Admission and publication

| Code | Meaning and recovery |
| --- | --- |
| `SCMConfigInvalid` | Tracker configuration is unsupported/invalid. Correct repo, API root and token-variable mapping. |
| `SCMAuthRequired` | Publisher credentials missing/rejected; GitHub 401 or non-rate-limit 403 responses. Restore scoped access in the coordinator, not agent environments. |
| `SCMFailed` | Tracker/API request failed. GitHub reads and draft PR writes include rate limits (retry later), timeouts, malformed HTTP/JSON or issue/review/check/workflow records, the 100-page bound, incomplete, changing or conflicting check-run/job inventories, and refused redirects. Check connectivity and retry transient failures; investigate persistent malformed responses without exposing tokens. Draft writes refuse all redirects; after an uncertain write, the next publication attempt first looks up the existing branch draft. |
| `IneligibleIssue` | Issue is closed, lacks the exact ready label or otherwise fails admission. Re-establish explicit admission only if the work is still intended. |
| `RequirementsChanged` | Issue/spec changed after intake. For an eligible unpublished standalone delivery, use `retry --plan`, review the updated issue, fill in the manifest reason, then apply with `retry --manifest`. This consumes one remaining initial repair round and rebuilds all approvals/checks. See [requirements recovery](delivery.md#re-plan-changed-requirements). |
| `RequirementsRetryUnavailable` | Explicit retry does not cover this source/lifecycle: legacy or missing snapshot, feature/Jira, Autofix, published work or remote publication state. Preserve evidence and use the appropriate source/ownership recovery. Do not remove associations or publication intents to qualify. |
| `RequirementsRetryConflict` | The manifest, issue, saved state, roles or configuration changed, or the reason is missing. Inspect again before authorizing. After an already committed retry, use ordinary `submit` to resume; do not recreate the old revision or reset its budget. |
| `SourceMismatch` | Saved source/project binding differs or legacy identity is missing, including a Feature parent or unmaterialized child. Preserve the graph and mirror receipts; reimport does not backfill them. Use trusted historical numeric evidence; never infer ownership from a reused path. It is also reported when a GitLab project's `web_url` is missing or does not match its current namespace and the configured HTTPS instance prefix; correct the instance's external URL or the configured API root, restart the factory, then retry. |
| `UnsafeCloneURL` | Clone URL has credentials, wrong origin or unsupported transport. Fix repository/instance configuration before checkout. |
| `GitLabPublicationUnverified` | Token cannot prove scoped write authority to the bound project. Use a verified active project token with required scopes/role and readable introspection. This also applies to MR description updates that need no push. |
| `WatchdogStatusFailed` | An opt-in GitHub status POST was rejected, malformed or lost its reply. Evidence and per-context pending intent remain saved. Check network/token Commit statuses write permission, keep the PR draft, pause an external watchdog during recovery, then run normal `submit`/`tick`. Successful evidence is reused; repeated uncertain replies may append duplicate status records on the same SHA. |
| `PublicationBlocked` | Publication/ownership state is unsafe (including protected maintainer decisions). Read the specific reason; do not force-push or bypass draft gates. `lacks its settled draft or review evidence` means a reconciled, published delivery lost its draft number, reviewed commit, checks or completed review: restore that evidence from your records. No agent runs and nothing is written until then. A saved commit requires its completed implementer checkpoint before role dispatch. Restore that row and its matching attempt and finish event from trusted records. A missing or mismatched completion output digest also refuses publication; follow the [older review checkpoint guidance](delivery.md#older-review-checkpoints), without synthesizing proof from the current row. |
| `DraftMismatch` | Existing draft differs in number, source, base, branch or state, is missing or ambiguous, links to a different PR/MR, or an update reply did not confirm it. The saved draft number may also be missing or invalid. No other draft is created or adopted; follow [recorded draft refusals](#recorded-draft-refusals). |
| `MRNotReady` | GitLab has not populated the exact MR head yet. Later ticks reread; do not create a duplicate MR. |
| `PRBodyTooLarge` | Required ownership/evidence metadata cannot fit the description bound. Reduce approved source size or fix formatting without dropping required metadata. |
| `FeedbackConflict` | Stored feedback receipt/repair state conflicts. Preserve both evidence and current head, then reconcile the conflicting receipt. If admission found a changed verifier or prior review, no round was spent: restore the matching stage, attempt and finish event, then run `submit`. Compare the active repair with its ledger entry, including the original check commands and results. Restore matching records from a trusted backup without spending another round. If the message says that the saved repair limit is not a nonnegative integer, restore the original value; no round was spent. If the completed verifier's evidence is missing or changed, restore its stage, current completed attempt, saved receipt verdict and completion-event contributor records; the factory does not run a replacement verifier. |
| `TrackerWritesDisabled` | Requested creation/promotion needs explicit tracker-write policy. Keep dry-run or deliberately enable the relevant policy for an approved sandbox. |

Unattended publication through the Automation wrapper currently exits **3** before
CLI execution. Fixing credentials does not remove the #26/live-pilot gate. Wrapper
exit **2** can indicate a blocked CLI delivery; inspect the returned evidence.
CLI status/validate/doctor have their own exit meanings; do not treat every nonzero
result as a code defect or automatically restart all jobs.

### GitHub job-log failures

A failed log read blocks feedback polling before a receipt is created, so a later poll can
retry. Messages never include response text or URLs.
[The job-log boundary](security.md#github-job-log-downloads) lists allowed hosts and settings.

| Message | Code | Recovery |
| --- | --- | --- |
| `HTTP 401` | `SCMAuthRequired` | Replace the publisher token. |
| `HTTP 403` | `SCMAuthRequired` | Grant the token Actions read access. |
| `rate limited` | `SCMFailed` | Retry later. |
| `log is unavailable` | `SCMFailed` | Check in GitHub that the log still exists; rerun the job if it expired. |
| `link was denied or expired` | `SCMFailed` | Retry; each attempt gets a new link. |
| `redirect refused` | `SCMFailed` | GitHub used an unapproved host or a malformed redirect. Check for a Factory update. |
| `connection failed` | `SCMFailed` | Check DNS, firewall, `HTTPS_PROXY` format and `SSL_CERT_FILE`. |
| `incomplete or unsupported` | `SCMFailed` | Retry. If it persists, GitHub may have changed how it sends logs or errors; report it. |
| `exceeded 120 seconds` | `SCMFailed` | Check connection speed and retry. |
| `reader failed` | `SCMFailed` | Reinstall Factory in its own environment and check that the token is one line of at most 8 KiB. |

### GitLab job-trace failures

A failed trace read blocks feedback polling before a receipt is created, so a later poll can
retry. Messages never include response text. See
[the job-trace boundary](security.md#gitlab-job-traces) for what is accepted.

| Message | Code | Recovery |
| --- | --- | --- |
| `GitLab access denied` | `SCMAuthRequired` | Check the publisher token's expiry, `api` scope and project role. |
| `GitLab request failed` | `SCMFailed` | Retry. If it persists, check connectivity, then any proxy between Factory and GitLab: it must not truncate or compress traces, or rewrite their headers or chunk framing. |
| `GitLab HTTP <status>` | `SCMFailed` | For `404`, check that the job and its trace still exist. Retry server errors later. |

### Recorded draft refusals

`DraftMismatch` or `HeadMismatch` during republication means the recorded draft could
not be confirmed. The saved number, publication intent, pushed head and repair budget
are kept. Compare `draft_number` in the delivery record with the PR/MR on the provider:

- **Ready or closed:** if the factory should continue, return that same PR/MR to an open
  draft, then run `submit`.
- **Duplicate or replacement:** decide which one is owned. The lookup includes closed
  PRs/MRs, so closing a duplicate on the reserved branch does not remove the ambiguity.
  If the recorded draft cannot be the only match, stop and reconcile manually.
- **Moved head:** inspect the unexpected commits. The factory does not adopt them.
- **Missing or invalid saved number:** there is no automatic repair. Keep the database
  and establish ownership from historical evidence; do not copy a number from whichever
  draft currently uses the branch.
- **Link to a different PR/MR:** compare the provider's link with `draft_number` and the
  bound repository or project. If a GitLab project was renamed during publication,
  `submit` refreshes its address and continues. Otherwise correct the instance's external
  URL, or a GitHub `repo` that no longer names the repository.
- **Unconfirmed update reply:** run `submit`. It repeats the same update on the recorded
  draft and checks the returned body. A malformed reply, including a blank draft link, a
  null or absent GitLab head SHA, or conflicting GitLab draft flags, is reported as
  `SCMFailed` and keeps the same saved link and intent.

Once the exact draft is available, `submit` finishes without rerunning completed roles,
pushing the same SHA again or charging another repair. Do not delete the intent or
create a new draft to get past the refusal.

## Features, dependencies and Jira

| Code | Meaning and recovery |
| --- | --- |
| `InvalidSpec` | Manifest shape or task references are invalid. Correct the [feature spec](features.md) and re-import the intended identity. |
| `FeatureConflict` | Saved feature/membership differs from incoming content. Compare saved spec and intended ownership before reconciliation. |
| `FeatureUnregistered` | Issue claims membership not registered in local state. Import/reconcile the approved feature first. |
| `FeatureReconciliationRequired` | Legacy/failed feature state cannot prove membership or destination. Reconcile historical identity before admitting children. |
| `ApprovalRequired` | Parent approval is absent. Obtain the configured human approval/label. |
| `ApprovalPolicyChanged` | Saved approval contract differs from configuration. Reconcile it explicitly; changing config is not approval. |
| `DependencyPending` | An ordinary GitHub prerequisite must be closed as completed. Registered feature members and GitLab dependencies require the owned change merged into its configured base. Finish the prerequisite; ordinary GitHub dependency blocks are rechecked on later polls. |
| `DependencyUnavailable` | The GitHub prerequisite could not be read or its issue identity/type could not be verified. Check the reference, repository access and connectivity; later polls retry ordinary GitHub dependency blocks. |
| `DependencyCycle` | Graph has a cycle. Correct dependencies in the approved source. |
| `AmbiguousDependency` | Dependency cannot be uniquely mapped. Use an explicit configured repository/task reference. |
| `RepoMappingMissing` | No configured repository route matches the work. Add the approved mapping. |
| `RepoMappingAmbiguous` | Multiple routes/aliases match. Make mappings unique, including numeric GitLab aliases. |
| `ReviewEvidenceMissing` | Saved dependency/delivery cannot prove exact reviewed head. Recover historical evidence or obtain fresh review; closure alone is insufficient. |
| `MirrorCreateRejected` | Tracker rejected child mirror creation. Fix the actual request/permissions before retry. |
| `PromotionCreateUncertain` | An Autofix issue POST may have succeeded. Keep its reservation; use `finding-promote` to reconcile its exact saved marker/title/body. Only independently confirmed never-sent requests can use `finding-reconcile-promotion --token ... --confirmed-unsent INCIDENT_REFERENCE`; see [delivery recovery](delivery.md#uncertain-issue-creation). Legacy tokenless intents with no exact match and edited marked issues remain reserved: this version has no supported manual association/recovery command for them; record evidence for follow-up tooling rather than editing the database. |
| `MirrorCreateUncertain` | Creation may have succeeded before response loss. Inspect tracker receipts and use the documented explicit mirror reconciliation; do not blindly create again. |
| `InvalidJiraKey` | Issue key format invalid. Use a real Jira key such as `PAY-123`. |
| `JiraAuthRequired` | Dedicated Jira identity/token is unavailable or invalid. Restore approved reader access. |
| `JiraSiteDisabled` | Intake site not enabled/accepted. Complete live acceptance and enable intentionally. |
| `HierarchyIncomplete` | Jira hierarchy/revision cannot be proven complete. Restore read visibility or wait for a consistent snapshot. |
| `DestinationUnsupported` | Historical Jira intake rejected GitLab destinations. New imports support verified numeric GitLab mappings. Preserve any saved block and reconcile its source/route before retrying; upgrading does not erase existing blocks. |
| `UnsupportedWorkItems` | GitLab instance lacks required Work Item hierarchy schema. Use supported import/spec flow or upgrade the instance. |
| `WorkItemNotFound` | Namespace/IID is absent or inaccessible. Check both namespace-local identity and token visibility. |
| `WorkItemQueryFailed` | Work Item GraphQL read failed. Inspect schema/access/query diagnostics before retrying. |

## Autofix discovery and verification

| Code | Meaning and recovery |
| --- | --- |
| `DiscoveryDisabled` | Project has not opted into discovery. Configure allowed paths and independent hunter/verifier before enabling. |
| `DiscoveryBudget` | Candidate, verification, interval or outstanding budget reached. Inspect the relevant scan ledger; finish outstanding work or wait rather than resetting counters. |
| `DiscoveryDeadline` | Discovery or repaired-commit replay exceeded its overall deadline. Inspect partial evidence and narrow the scan/runtime workload. For repaired replay, retry the same issue/SHA after restoring the disposable runtime; this interruption does not consume a repair round. |
| `IsolationUnavailable` | Docker/Agent Server or expected isolation contract is unavailable. Restore compatible disposable runtime; do not replay untrusted reproducers on the host. |
| `PathNotAllowed` | Finding/change escapes approved relative paths. Correct the candidate or deliberately review policy scope. If it stopped finished author work, preserve and remove the out-of-scope change, then run `submit`; the author is not replayed. |
| `InvalidFinding` | Hunter output or source-bound reproducer is invalid. Inspect its contract and evidence; no promotion until valid. |
| `InvalidVerification` | Verifier/replay output failed validation. Inspect the recorded verifier result and runtime error. |
| `NotReproduced` | Independent replay disagreed with claimed behavior. Keep the finding rejected; correct/reproduce it before promotion. |
| `ProbeTimeout` | Reproducer exceeded its execution bound. Investigate the disposable runtime and reproducer; never infer correctness from timeout. For repaired-commit replay, retry the same issue/SHA: host checks remain intact and this interruption does not consume a repair round. |
| `VerificationInterrupted` | Saved verification stopped mid-attempt. Preserve counted work and use the bounded recovery path. |
| `RepairedVerificationRequired` | Publication lacks a successful replay bound to the repaired commit and current discovery evidence. Retry `submit` to backfill the receipt when discovery evidence is complete; otherwise reacquire that evidence first. Do not reset budgets or edit receipts. |
| `VerificationRequired` | Linked finding needs fresh independent evidence for its source. Reverify the exact source (the saved base for an owned published draft) before delivery/promotion. An existing Autofix watchdog approval is withdrawn to pending while evidence is incomplete; keep the PR draft and pause external merging until discovery, repaired replay and review reconcile. |
| `StaleVerification` | Proof no longer matches source/claim/receipt. Obtain new bound evidence rather than attaching an old proof. |
| `FindingConflict` | Finding/scan/promotion identity conflicts. Compare saved source, harness and tracker ownership before reconciliation. |
| `FindingUnregistered` | Requested finding is absent from this project's store. Use the correct finding/project/DB; do not fabricate a receipt. |
| `PolicyChanged` | Saved allowed paths/policy differs from current configuration. Review the change and reconcile outstanding evidence explicitly. |

## SDK and unexpected errors

`ConversationRunError` may contain an upstream SDK error code. The runner also
preserves provider JSON-RPC numeric codes (for example `-32603`), SDK event codes,
the `Run` prefix (`Run<Status>`) for non-finished conversations and exception class names such as
`TimeoutError`, `ConnectionError`, `EOFError`, `OSError` or `RuntimeError`. Their
possible names are not a closed factory enum. Read the nested error and stage
log; classify it as availability, task failure or uncertain writer ownership before
retrying. Unknown errors must not be converted into an approval or unbounded retry.
When `tick` cannot pick up any visible ready issue because of repository access,
transport, dependency lookup, or Git failures, it reports the first affected issue
and exits with status 2. Check that error before assuming the queue is empty.
Other eligible issues can still make progress in the same poll; label revocations
and work claimed by another worker remain ordinary skips.

The tests inventory named factory block codes; upstream codes remain documented
through this handling rule and the pinned SDK.

Any executor failure can leave a delivery stage waiting for a drain, not only Ctrl-C or a
timeout. The first `submit` may report the original code, such as `RuntimeError` or
`ModelConflict`; the next reports `WorkspaceDrainRequired`. The stage
stays `running` with an `uncertain` attempt that retains the original code and error, visible
in the dashboard's attempt history. This is expected in these cases:

- The turn started and failed without proof that it contributed nothing.
- The turn returned, but its model evidence was rejected or its result could not be saved.
- The executor failed during construction. The attempt had started, so the factory does not
  assume that nothing ran. Reconciling an author's attempt also records an unknown contributor,
  so a later independent review can stop with `ModelIdentityMissing`.

Failures before an attempt starts, and failures the executor reports as non-contributing
(such as a login refusal before the first prompt), need no drain. After a reconciliation,
`submit` resumes the job. `tick` can also resume a published repair, spending one of its three
saved resume attempts. It skips a repair whose review, verifier or command evidence is incomplete
or changed, without spending one; `submit` reports `FeedbackConflict` if the verifier is the cause.
`tick` also skips the repair if the original failure was an ordinary exception such as
`RuntimeError`; that case needs an explicit `submit`.

For manual `WorkspaceDrainRequired`, inspect the original stage diagnostic and
follow [manual recovery](usage.md#recover-a-manual-smoke-job). A blocked or running
stage can have a surviving writer, even after an auth error. `LeaseActive` means
another coordinator holds the lock or lease. Wait and independently verify drain.
For a missing or replaced root restore its original canonical path, device and inode,
or use drained retirement. For stale evidence generate a fresh plan after inspection. Historical jobs sharing one
directory need a fresh plan whenever another job changed its files.
Never remove the lock, database, retained files or attempt history to bypass refusal.

For delivery `WorkspaceDrainRequired` on interrupted stages/checks (including timed-out checks), confirm the coordinator and all
executor children exited, retain their logs/findings, generate a `reconcile-interrupted --plan`
manifest, add explicit worker-drain evidence and the findings choice for every stage, apply
with `--manifest`, then submit the same job without editing its checkout. See
[usage](usage.md). Reviewer/enrolled checkout changes must first be reconciled manually;
partial writer files and unknown author evidence are retained. Fingerprint mismatch after a
receipt requires restoring that fingerprint; the original drain receipt remains usable.
Keep `timed_out: true` on a timed-out check's manifest item. Terminating a process group
may leave detached descendants alive; independently drain them before recording evidence.
This recovery is available for initial deliveries, zero-budget/legacy jobs and published
PR repairs. It retains the failed check output in a recovery receipt, preserves the repair
budget and completed agent stages, and requires a fresh check run. Repeated submission
without that evidence remains blocked; increasing retry limits cannot establish shutdown.
An unsupported directory or submodule also raises `WorkspaceDrainRequired`: reconciliation
cannot fingerprint its contents safely. Preserve the checkout and history for manual
reconciliation; do not delete nested work or reset state to bypass the refusal.
`HeadMismatch` during reconciliation means the saved workspace or branch differs; restore
that owned workspace and branch before obtaining a plan. A check whose checkout moved must
also retain its saved checked SHA: preserve the moved head, restore the checked SHA, then
generate and apply a new manifest. Reconciliation refuses the
moved checkout before changing check state. Inline `findings` or unknown item fields are
invalid; use `findings_file` or `no_findings: true`. Repeated recoveries carry all findings
for the same input SHA since the last completed attempt into the next prompt in order; the
combined findings count toward the complete prompt budget.
Pending commit intents are deliberately refused for stage and check items. A Git item accepts one,
because the resumed delivery still verifies the intended parent and tree.

This gate protects stages that fail while running this version. Upgrading does not reopen
stages that an older version already marked `blocked`: a zero-budget or published-repair stage
can start a successor without a drain request. Before upgrading, stop intake, drain every
worker and inspect blocked deliveries. An enrolled delivery already blocked without a
no-contribution checkpoint has no manifest route; preserve its checkout and history.

`LeaseLost` means an owned mutation's lease expired, moved, or does not govern its target
(or a mirror token belongs to another feature); stop the former coordinator.
`LeaseActive` means an unowned write/reconciliation collided with a live owner; wait for the
owner to exit and retain affirmative worker-drain evidence before recovery.
`ConfigError` from reconciliation means the manifest, findings choice, or recorded identities
changed; generate a fresh plan after inspecting state. `InitialRepairHistoryTooLarge` also
covers oversized recovery findings or redaction-budget exhaustion: keep the original log and
provide a smaller findings file. An omission refuses reconciliation without settling the attempt.
Dashboard `stale` with `lease_missing` is evidence of missing ownership, never worker exit.

### Local Git timeouts

These steps also cover a coordinator that died during a publication gate, an enrolled source check,
post-author Git, stage-baseline Git or receipt-backed checkout verification. They also apply when a signal killed Git anywhere in the
delivery checkout; the item then names the Git subcommand, or the marked window that contained it.

1. Stop intake. Find and stop every Git process and helper using the checkout, including clean or
   smudge filters, diff drivers and fsmonitor hooks. Killing Git does not stop them.
2. Preserve any late output outside the checkout. Remove a stale `.git/index.lock` only after all
   of those processes have exited.
3. Fix or disable the hanging filter in the checkout. The plan itself runs Git and would hang again.
4. Generate a `reconcile-interrupted --plan`, attest the drain and apply it. Leave the item's `git`,
   `run_id` and `operation` unchanged; it takes no findings field.
5. Run `submit`. Do not rely on `tick` to resume it. Do not edit the checkout after planning.

A `source-check` item means the coordinator was checking the checkout before an incomplete
ordinary enrolled stage, or could not confirm the clear. Wait for the owner to exit and its lease
to expire. Follow the steps above, restore the expected branch and clean owned HEAD before
planning, and preserve the exact run ID. A timeout may instead name a subcommand such as
`status`. This item cannot release a historical baseline dispatch. If the check returned an
ordinary refusal and the clear was confirmed, fix the refusal before resubmitting. If the refusal also says
`clearing its drain marker failed`, drain the item first, then fix the refusal.

Draining a `source-check` or `delivery-gate` item, or the timeout that replaced it, never releases a finished
author's dispatch. If `submit` still reports `WorkspaceDrainRequired` with no item left, the author's
commit was never confirmed and no command recovers it. Preserve the checkout and history; do not edit the database.

A `delivery-gate` item means the coordinator was checking the reviewed commit before approval,
publication, a watchdog status or a feedback decision, or could not confirm the clear. Follow the same
steps, then run `submit`. If the gate reported a refusal and also says `clearing its drain marker failed`,
drain the item first, then fix the refusal.

`StateReconciliationError` from a gate or source check means the saved record could not be confirmed:

- `cannot confirm delivery-gate marker` or `cannot confirm source-check marker`: none of that Git ran. The
  marker may still have been saved.
- `the saved delivery does not confirm the marker`: the clear may have been saved, so a missing marker is
  possible. The message keeps the original code. Nothing else was written, so the refusal is not in saved state.
- `cannot confirm the drain marker after CODE`: Git was killed outside the normal failure path and its marker
  was not confirmed. Follow [these steps](#database-error-after-git-was-killed) even if no item is saved.
- `saved delivery differs from the delivery gate input` or `saved delivery differs from the source check input`: no inspection Git ran. Keep the newer record.
- `saved checks differ from the reviewed checks`: no gate Git ran and nothing was published by that gate. Inspect
  the newer check results before running `submit`.
- `saved delivery changed after it was read`: something else saved the delivery after the precheck,
  while that Git ran, or during a feedback read, watchdog status or publication step. The newer record was kept.
  Find that writer first. After a push, draft write or status write, also inspect the remote.
- `saved delivery changed before stage baseline`: no baseline Git ran and the agent was not started. Only the
  coordinator's own retry proof may differ there. Inspect the newer record and its dispatch.
- `cannot reconcile obsolete feedback receipt`: the receipt and its verifier close together, so either both
  were settled or neither was. Restore database access, then run `submit`.
- `cannot confirm feedback receipt save`: the save may have committed; no replacement failure record was written.
  Restore database access and read the saved delivery, then run `submit`. Preserve its repair limit and completed verifier.
- `saved delivery changed before repair admission`: no round was spent and no stage was reset. Inspect the newer
  record, then run `submit`; it reuses the verifier result.
- `Cannot confirm failure recording for CODE`: the refusal was not saved, because the record changed or
  the save failed. The message keeps the original code. Fix that cause after inspecting the newer record.
  The same rule covers provider refusals during feedback, watchdog and publication, post-author Git timeouts and
  repaired-commit replays: the outcome is recorded only over the record read before that step.
- A changed baseline dispatch stops the reset. Preserve the checkout and inspect the dispatch and retry
  history before recovery. Never replace the dispatch with an earlier copy.
- `saved dispatch changed during its invocation`, `cannot confirm failed stage block` or `cannot reload the
  delivery after`: an enrolled stage failed, but its settlement was refused or is uncertain. Partial work is
  kept. Confirm that the agent has exited, inspect the stage, its attempts and the saved dispatch, then
  follow `reconcile-interrupted` if the stage is still running.
- If initial review progress or a completed feedback verifier cannot be reloaded, inspect the saved
  review or parent receipt before retrying. A lost acknowledgement can leave the transaction committed.
- `cannot reconcile repair admission`: the repair may have been admitted. `submit` continues whichever
  record was saved, without running the verifier again.

In each case restore database access and read the saved delivery. Drain a pending item if there is one,
then run `submit`.

A source check that reports a conflicting saved delivery ran no checkout Git. Inspect ownership,
saved review inputs and the recovery record. Do not overwrite a newer record with an older copy.
After restoring access, reload the delivery and drain any pending item before `submit`.

A `checkout-install` item means Git was verifying the restored original, the original before
moving it aside or the installed checkout at the saved path. A timeout names the exact command
instead. **Do not move the checkout, clear the receipt or delete `*-checkout-*` or `*-previous`
directories.** Keep the saved branch and path. Restore them if the checkout moved, became a
symlink or changed branches. Restore any content changed since attestation before resubmitting.
Submodules or nested directories that prevent fingerprinting have no supported recovery route.
An interruption of the marked check itself is gated. A helper left by an earlier unmarked check is not detected.

Always run `submit` after reconciliation.

| Delivery | What resumes it |
|---|---|
| Ordinary delivery after coordinator death, with no recorded interruption | Explicit `submit` only. The blocked record has no error code and `tick` skips it. |
| Ordinary delivery with an earlier recorded interruption | `submit` or `tick` |
| Autofix with a saved installation receipt | `submit` or `tick` |

If `main` advanced, intake can report `StaleVerification` before the gate. Refresh the finding
through discovery. After reconciliation, zero-budget Autofix can finish installing the old receipt
and restart on the new base. Enrolled Autofix has no supported route to completion after that
refresh. Preserve its checkout and history if `InitialRepairConflict` and `StaleVerification`
alternate. Repeated submissions cannot resolve the fixed initial repair source.

Follow the same steps when the item's operation is `post-author`: the coordinator stopped while it was
staging, committing or diffing the author's work, or could not save that this Git had finished. Git
itself may still be running, not only its helpers. If the coordinator was killed, `submit` does nothing
until its lease expires. The first error shown can be the original one, such as `OSError`; the next
`submit` reports `WorkspaceDrainRequired`. A commit that already finished is kept and reused.
If clearing `post-author` returns `StateReconciliationError`, restore database access and inspect the
durable marker. Drain only a saved item. A committed clear stays cleared even if its reply was lost.

The operation `stage-baseline` means that Git was capturing or restoring the baseline for
`partial_work = "reset"`; a timeout shows the exact subcommand, such as `reset` or `clean`. The tree
can be partly restored. Preserve late output outside the checkout before planning, because the next
reset can delete untracked files. For an enrolled delivery, also restore a clean tree at its owned
HEAD; otherwise the next `submit` stops with `DirtyWorkspace`. If no agent has run in that stage yet,
the next `submit` may not reset the tree again, so inspect it yourself. The used retry and any
cooldown were saved before the reset and still apply.

After a returned reset refusal with no Git item, correct the cause and run `submit`. If a database
operation failed, restore database access and inspect the saved state first. An opening save may
have committed even though Git never started. Drain any current item as above and keep the
attested fingerprint unchanged through resubmission.

For an older advanced blocked dispatch, only the sole current pending `stage-baseline` item and
matching retry evidence allow reconciliation to release it. Every retry in the current repair and
initial revision must have a finite, nonnegative `not_before`, even if a later attempt recorded
a fallback. Subtracting 30 seconds must reduce any remaining delay. If either check fails,
reconciliation archives the attested Git item and keeps the
dispatch blocked. Draining a replacement `reset`,
`clean` or `status` item can leave `WorkspaceDrainRequired` with no further item. Archived markers,
markerless blocks, missing retry checkpoints and a missing finished-author marker have no such
recovery route. Preserve the checkout and history and do not edit the database to release them.

If a recovery or retry command itself times out or its Git is killed, check for helpers again and
generate a fresh plan; those interruptions are not always recorded. The
[plan](git-drain-plan.md#limits) lists other gaps.

#### Database error after Git was killed

Outside the marked windows, the drain marker is saved only after Git died. If that first save fails or
is not confirmed, the factory cannot guarantee that the next `submit` or `tick` is refused. When the
marker was not stored, a retry can start an agent, push or move the checkout beside a live helper.

Use these steps when `submit`, `tick`, `reconcile-review --manifest` or `retry --manifest` ends in a
database error, `StateReconciliationError` or `LeaseLost`, and a signal or timeout may have stopped Git.
If the cause is unclear, assume Git may have been killed.

“Cannot confirm failure recording” preserves the code and message for a task refusal,
killed Git or failed marker clear. Unexpected errors and recorder failures are identified
by exception class to keep private details out of the CLI and feature state. Keep that diagnostic.
The saved delivery may contain only a pending marker, a refusal with a still-running run, or
neither after a committed clear. A lost acknowledgement can also leave a completed write.
Errors outside the delivery failure recorder can still show only a database failure.

A saved feature stop blocks subsequent ticks even if another dispatch or lease cleanup failed.
Inspect both the feature and child records. If the scheduler could not confirm the feature stop, pause scheduling externally
before any further tick. Preserve the records for maintainer reconciliation. Re-importing the
same feature does not clear the block.

Autofix source checks, finished-commit resume, repair admission and retry inspection remain exposed, as
does Git that runs outside the publication gate, such as push bundling. Remote writes require separate publication reconciliation.
Unattended retries remain unsafe.

1. Stop intake and `tick`. Do not retry.
2. Stop every Git process and helper using the checkout. Preserve late output outside it.
3. Restore database access and read the saved state. Do not edit the database.
4. If `reconcile-interrupted --plan` lists a Git item, attest the drain, apply the manifest and run
   `submit`.
5. If its `items` list is empty, there is nothing to attest and applying it is refused. This is **not**
   proof that a retry is safe. Record your drain evidence outside the factory and inspect the checkout.
   Then run `submit`, or generate a new plan if a recovery or retry command failed.

An attestation made before this interruption does not cover it, even if the factory still accepts it.

## Retained raw evidence

`status` identifies stages, conversations and evidence IDs; it does **not** print raw
stage output or check output. An `[output omitted: ... full output is retained in
local evidence]` draft notice means the redaction budget was exhausted. Inspect the
operator-owned SQLite database selected by `--state-db`, or `state_db` in CONFIG
(default `.oh-factory/state.db`), read-only. For example, using the job identified by
`status`:

```sh
sqlite3 -readonly PATH_TO_STATE_DB \
  "SELECT stage, evidence_id, model, fallback_reason, output FROM stages WHERE job_id = 'demo:issue-3' ORDER BY seq;"
sqlite3 -readonly PATH_TO_STATE_DB \
  "SELECT data FROM deliveries WHERE job_id = 'demo:issue-3';"
```

The delivery JSON contains `workspace`, raw `checks.commands` and `checks.results`
(stdout/stderr), and repair `prior_checks`/`feedback_receipts` when present. Stage
rows retain raw output, model and fallback fields. Treat these reads as sensitive
local evidence; do not paste their raw output into tracker comments. Keep the DB,
checkout and conversation evidence together; do not rewrite checks or stage rows.
Persisted SDK conversations are under `conversations/` beside the state database;
use the conversation IDs shown by `status` to locate the corresponding artifacts.

For `PromptRedactionLimit` or `InitialRepairHistoryTooLarge`, inspect the evidence,
replace the work with a narrower issue, then archive the old run after the replacement
has resolved it:

```sh
oh-factory status -c CONFIG --job-id BLOCKED_JOB_ID
# Narrow the work into a new issue. If checks need quieter output (e.g. pytest -q),
# change them only when no other unfinished delivery has pinned that check input.
oh-factory submit -c CONFIG --project PROJECT --issue NEW_ISSUE
oh-factory archive-run -c CONFIG --job-id BLOCKED_JOB_ID \
  --resolved-by https://github.com/OWNER/REPO/pull/NUMBER \
  --reason 'PromptRedactionLimit: replaced by narrower issue'
```

`--state-db PATH` is optional on each command. Changing checks for an unfinished
pinned delivery can block it with `HeadMismatch`/`InitialRepairConflict`. Keep the
blocked run's original database, checkout and evidence, and never bypass redaction.

If a check fails because a non-secret variable is absent, set it inline (for example,
`MODE=test pytest -q`) or use a wrapper script that holds no credentials. See the
[check environment allowlist](security.md#credentials-and-environment).

GitHub JSON transport verification is credential-free; live GitHub acceptance is a later
maintainer step.
