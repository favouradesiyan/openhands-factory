# OpenHands station interoperability

The factory complements the [OpenHands extension stations](https://github.com/OpenHands/extensions/tree/main/skills).
It uses the OpenHands SDK for agent conversations and ACP execution, while coordinating
separate planner, plan reviewer, implementer and diff reviewer roles. The station
behavior described here was checked against extensions commit
`c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8` and SDK 1.67.0.

## Before the factory: issue triage

Run [github-issue-triage](https://github.com/OpenHands/extensions/tree/main/skills/github-issue-triage)
to clarify requirements and acceptance criteria. Its configured publication policy
can apply `ready-for-dev`. Set the existing factory project configuration to match:

```toml
[projects.sandbox]
ready_label = "ready-for-dev"
```

The default remains `factory:ready`. The planner already receives the complete
saved issue body, including triage acceptance criteria. `Depends on: #N` references
are parsed through the pinned upstream adapter and resolved in the source repository.
Ordinary GitHub issues follow the upstream convention: every prerequisite must be
closed with reason `completed`. A closed `not_planned` issue, a PR reference, or an
unavailable prerequisite does not admit work. These states are rechecked before
subsequent stages and publication; polling retries when the prerequisite becomes
available or completed. Use positive same-repository references, for example
`Depends on: #42, #43`; empty or malformed declarations are blocked.

Feature members, references to feature members, and GitLab issues retain their
stronger requirement for an owned PR/MR merged into the configured base. GitLab does not expose GitHub's
`state_reason=completed` convention. Cross-repository edges use the
[feature manifest](features.md); lossy qualified textual references are blocked.
Feature membership and parent approval apply even to ordinary submit/tick calls.

A poll keeps scanning when an individual issue cannot be read or admitted because
of repository access, transport, dependency lookup, or Git failures. If another
issue makes progress, `tick` returns that result. If none does, it reports the first
infrastructure failure and its issue number instead of saying the queue is empty.
The CLI exits with status 2; ordinary label revocation and already-claimed work
remain idle skips. Unadmitted issues do not acquire execution or repair history.

Intake binds a hash of the issue title and body. A changed title or body blocks
publication with `RequirementsChanged`; reconcile the saved task, spec and
implementation and obtain fresh checks and reviews before retrying. Saved deliveries
without an intake snapshot also require reconciliation; a retry cannot silently
adopt the current requirements.

## During delivery: bundled code-review guidance

Normal and repaired exact-commit diff reviews load an adapted copy of the pinned
[code-review skill](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/code-review/SKILL.md).
It requires concrete, evidenced findings and approves when none remain. It uses
supplied/local evidence before PR creation; absent remote CI or a PR number is not
a defect. A repository rule requiring human review rejects automatic approval.

The factory uses SDK `Skill.load` and `AgentContext`, with no configuration change,
custom skill parser or runtime download. API agents receive guidance through the
SDK keyword trigger; ACP agents receive the SDK's skill catalog and a materialized
copy under conversation persistence, outside the reviewed worktree. The context
is retained across API fallback and rebuilt for each ACP fallback attempt.
User, public and project skill auto-loading is disabled for this context. Repository
instructions still apply; native ACP clients may have their own configuration.

Only Delivery's code-review calls opt in. Planning, implementation, manual stages
and feedback-finding verification do not load this skill. Finding verification
uses the opposite verdict meaning: approval confirms a defect, while code-review
approval confirms that no material defect remains. The strict stage verdict parser,
model independence, reviewed-SHA checks and publication policy are unchanged.

Credential-free tests cover SDK loading and trigger injection, ACP materialization,
fallback and the real Delivery/feedback boundary. They do not demonstrate improved
live model review quality or provider acceptance. Other role guidance and full
upstream station execution remain outside this slice of #15.

## After the factory: review and delivery watchdog

The factory publishes a draft with the issue link, exact reviewed SHA, stage
evidence identifiers, check summaries and AI disclosure of the roles/models used.
Verbose description sections are limited to a 50,000-character summary, with
ownership and evidence metadata appended afterward. Full output remains in local
evidence. This follows the description convention in
[github-issue-to-pr](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/github-issue-to-pr/scripts/main.py#L861-L868).

Use [github-pr-reviewer](https://github.com/OpenHands/extensions/tree/main/skills/github-pr-reviewer)
for a subsequent PR review. **Drafts need an explicit review trigger**, such as
the station's configured trigger label or an explicit reviewer request; do not
expect an unrequested draft to be discovered for review. Maintainers decide when
to mark the draft ready.

For [github-delivery-watchdog](https://github.com/OpenHands/extensions/tree/main/skills/github-delivery-watchdog),
set its `branch_prefix` to **`factory/issue`** for the factory's default
`factory/issue-N` branches (the factory itself uses `branch_prefix = "factory/"`).
Align its base branch with the factory's. Watchdog merge gates require an open,
non-draft, mergeable PR, a current base, passing CI, and successful
`software-factory/tests` and `software-factory/review` statuses on the exact head.
Other reported commit statuses must also pass.

For GitHub projects, opt in with `watchdog_statuses = true` alongside
`publication = "enabled"`. The trusted coordinator publishes
`software-factory/tests` from passing configured local checks and
`software-factory/review` from independent exact-commit review, after validating
the owned remote draft and current admission. Give its token **Commit statuses:
write** permission ([GitHub API contract](https://docs.github.com/en/rest/commits/statuses#create-a-commit-status)).
These statuses attest local evidence, not remote CI or a later upstream review.

Acknowledged statuses are saved per commit and evidence digest. Interrupted writes
resume through normal `tick`/`submit` without replaying agents or republishing the
PR. A lost response can create a duplicate status record for the same context and
SHA; GitHub uses the latest state. Repeated lost responses can eventually reach
GitHub's per-context limit, so investigate persistent `WatchdogStatusFailed`
instead of spinning an unbounded retry loop.

Trusted unresolved feedback makes the review status pending before verification.
Dismissed/obsolete feedback restores success only when no other known finding
remains unresolved. Confirmed/exhausted findings keep it pending; a repaired commit
needs its own fresh checks, review and statuses. Dry-run and the default disabled
setting make no status writes.

Autofix handoffs additionally require complete independent discovery evidence and
a successful replay of the original defect's saved harnesses on the repaired
commit. Published-draft statuses attest that exact commit against the delivery's
saved base; advancing upstream does not stop feedback or same-branch repair. The
external watchdog still checks current-base currency before merging. Initial
publication retains its current-source discovery requirement.

If discovery evidence becomes incomplete, observation-only legacy polling can
only withdraw an existing handoff's review status to pending on its owned remote
SHA. This includes a success whose HTTP reply was lost. It never creates a success,
reruns agents or resets budgets. Records without prior handoff receipts make no
status writes on this path. An invalid or missing repaired-replay receipt also
withdraws existing approval before replay begins, so an interrupted sandbox cannot
leave the previous approval active. Reacquire discovery evidence for the saved base before
resuming approval; normal submit revalidates the repaired replay and review.

Draft readiness remains a human decision. Mark ready only after a successful
handoff and feedback reconciliation. Existing maintainer protection stops factory
writes once the PR is ready; do not expect continued draft-repair coordination
on a ready PR. Statuses are historical attestations: future issue edits, new
feedback, downtime, or failed withdrawal writes cannot retroactively invalidate a
success already on GitHub. Pause the external watchdog during recovery/incidents.
No live watchdog merge acceptance or unattended runtime activation is claimed by
the credential-free tests for this integration.

## Revision ownership and retained custom code

Published jobs now poll native PR-Agent review findings and CI failures through
one [bounded feedback path](feedback-plan.md) shared with GitLab and feature
workers. Configure immutable bot identities as described in the [configuration reference](configuration.md#feedback-policy-feedbackpolicy). Verified
findings re-enter implementation and independent review on the same owned draft
branch, with fresh exact-SHA checks. Receipts and repair budgets survive restarts.
Unexpected upstream commits (including watchdog base updates) remain blocked;
the coordinator never adopts remote edits as repair input.

The retained custom pieces provide per-role profile/model selection, independent
cross-model reviews, durable role coordination, and an exact-SHA publication gate.
Credential isolation keeps publisher tokens out of agent/check environments,
keeps remotes credential-free, and pushes through a trusted staging repository.
The audited station workflows and SDK do not replace this combination of role
coordination and credential boundaries. Existing SDK execution, SCM injection,
ownership checks, leases and review protocols remain in use.

The pinned dependency-parser adapter uses an injected callback without constructing
the upstream repository. JSON GET reads reuse the pinned `github_request` and
`github_paginate` helpers with local redirect and pagination safeguards. Draft PR
writes and issue creation reuse the same request helper; raw logs reuse it
inside an isolated child process.
Transport reuse, role skills and the revision-ownership decision are implemented.
The remaining #15 acceptance is a supervised live watchdog lifecycle: exact-head
handoff, explicit draft review, human readiness, current base, passing CI and the
watchdog outcome. Optional upstream proposals do not block that acceptance.
The durable graph and
parallel workers are described in [feature coordination](features.md).
GitLab reuses its pinned upstream transport; see below.

## Recovery and edge cases

- **`RequirementsChanged`.** If an issue's title or body changes after intake, the factory blocks and will not publish against stale requirements. Eligible unpublished standalone issues can use the [explicit retry manifest](delivery.md#re-plan-changed-requirements) to re-plan with fresh evidence and one charge to the existing repair budget. Published, feature/Jira, Autofix, legacy and uncertain-worker cases still require separate reconciliation; restoring the original issue text also retains the original requirements contract.
- **Edited after publication.** `submit` checks the snapshot before anything else, so editing an already published issue moves the stored status from `published` to `blocked`; the recorded draft URL is kept.
- **Commits.** Implementers leave changes uncommitted; the coordinator commits them, so the reviewed and published commit is always created by trusted code.

## GitLab boundary

[The GitLab reuse survey](gitlab-plan.md) records the pinned extensions transport
and why the adapter mapping is needed for the existing durable role gate.
`gitlab-issue-to-mr` supplies existing automation/discovery and MR conventions;
the factory does not run a second copy of its delivery workflow. It uses the
shared transport from `gitlab-mr-reviewer`/`gitlab-prd-refiner` with redirect
hardening and isolated publisher credentials.

Use `gitlab-prd-refiner` for requirements refinement and `gitlab-mr-reviewer`
for subsequent review. Scheduled reviewer discovery skips drafts; use a supported
explicit trigger when reviewing a draft. The bounded feedback path accepts
native current-head diff notes from configured bot identities and current-project
pipeline/job failures. Unexpected remote commits remain blocked. Merge-status
publication remains external; reading CI does not authorize merging.
Work Item hierarchy is read-only, with namespace/project identities retained;
child scheduling, dependency resolution and tracker writes are not part of this
adapter slice. Unsupported instance schema/widgets block explicitly.

GitHub draft PR creation and updates also reuse `github_request` with the explicit
publisher token. All POST/PATCH redirects are refused, including same-origin ones,
so a redirect cannot change the method or replay a write at another endpoint.
Authentication failures remain `SCMAuthRequired`; rate limits, transport failures
and invalid responses remain sanitized `SCMFailed` blocks. There is no automatic
write retry: the next publication attempt first reconciles the branch's existing
draft and validates its ownership and reviewed SHA. After a draft is recorded, both
providers update only its saved number, following a final read of that numbered draft;
see [the publication contract](delivery.md#github-issue-to-draft).

Issue creation uses the same helper with a local optional expected-status check.
Only HTTP 201 with a matching issue identity and frozen request is accepted.
Authoritative HTTP 422 remains `MirrorCreateRejected`; every other status,
redirect, transport failure or invalid response remains `MirrorCreateUncertain`.
Error bodies are not interpreted as rejection evidence. Feature mirrors and
Autofix promotion retain their pending receipts across restart and an empty
marker search; they never automatically repeat an uncertain POST. Existing
operator reconciliation can bind the matching issue or record independent proof
that the request was not sent.

Raw job logs no longer use `gh`. A one-shot Python child under one 120-second parent
deadline reuses `github_request` for authentication and headers. The live watchdog
lifecycle described above remains the #15 acceptance gap.

A 23 December 2026 survey of `OpenHands/extensions` at
`249254e38baf8246f673b7191e6617a3be44ac94` found that its shared GitHub helper
still parses JSON only, reads bodies in full and has no redirect policy. GitHub's [job-log endpoint](https://docs.github.com/en/rest/actions/workflow-jobs#download-job-logs-for-a-workflow-run)
redirects to a short-lived download URL. The log download is therefore a local
adaptation, not upstream behavior: credential-free redirects, a bounded redacted tail
and a whole-download deadline. JSON redirect permissions are unchanged. See
[the job-log trust boundary](security.md#github-job-log-downloads).

Verification of both transports is credential-free; live GitHub acceptance is a later
maintainer step.
