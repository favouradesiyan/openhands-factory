# Delivery contracts

[Documentation index](README.md) · [Operator guide](usage.md) · [Configuration](configuration.md)

This reference describes admission, review, publication and recovery in detail.
Start with the operator guide for a first dry-run.

## GitHub issue to draft

See the [pinned OpenHands Automation recipes](automation.md) for polling and GitHub
issue events against the same coordinator in dry-run mode.

See [OpenHands station interoperability](interop.md) for triage, review and
watchdog integration, current handoff limits and revision ownership.

Start with [examples/github.toml](../examples/github.toml). Set the allowlisted `repo`,
explicit model IDs and check commands for your sandbox. Install `git`
(Git handles pushes; pinned HTTP helpers handle JSON reads, writes and
[job logs](security.md#github-job-log-downloads)) and export the configured publisher token and agent API keys on the trusted runner.
The publisher needs issue/PR read access, contents write, and pull-request write.
Opt-in `watchdog_statuses = true` also requires Commit statuses write; normal
`tick`/`submit` reconciles interrupted status handoffs. See [watchdog handoff](interop.md#after-the-factory-review-and-delivery-watchdog) before enabling an external merge watchdog.
`workspace` is the parent of isolated task checkouts, not a checkout to modify.
Keep both the SQLite database and workspaces on persistent disk.

```bash
oh-factory validate -c examples/github.toml
oh-factory tick -c examples/github.toml --project sandbox
oh-factory submit -c examples/github.toml --project sandbox --issue 3
oh-factory status -c examples/github.toml --job-id sandbox:issue-3
```

`tick` selects one open issue carrying the exact configured `ready_label` (default
`factory:ready`). `submit` explicitly selects an issue and enforces the same label
requirement. Unlabeled issues never enter a checkout. Both commands acquire an
owned SQLite lease and renew it during agent turns, checks, and provider calls.
A checkout lock also keeps two live coordinators out of the same checkout. It says
nothing about detached agent or check processes, which can outlive the coordinator
that held it. Losing ownership stops the coordinator before it can publish. Blocked
issues remain for operator attention while `tick` can select other admitted issues;
`submit` can retry a transient check or authentication failure.

### Re-plan changed requirements

For an unpublished standalone issue blocked with `RequirementsChanged`, inspect
the current issue and generate an explicit retry manifest:

```bash
oh-factory retry -c examples/github.toml --project sandbox --issue 3 --plan > retry.json
# Read the updated issue; fill in the nonempty "reason" field in retry.json.
oh-factory retry -c examples/github.toml --project sandbox --issue 3 --manifest retry.json
```

The manifest binds the old/new issue snapshots, saved evidence, destination,
configuration (including fallback profiles), checkout and consumed repair count.
Keep it outside the agent checkout. Applying it consumes **one existing initial
repair round**, retains the committed work and history, and runs fresh planning,
plan review, implementation, checks and code review. The three normal plus two
buffer limit is never reset. Dry-run still performs no publication.

This recovery requires initial-repair v2 enrollment, a clean owned checkout,
known contributors and no pending worker/check drain or saved interruption-recovery
checkpoint. Resume/reconcile that lifecycle separately first. It excludes legacy or
missing snapshots, feature/Jira-managed tasks, Autofix findings, publication
intents, drafts and existing remote branches. Those require their own source or
revision-ownership reconciliation. Polling never silently adopts new requirements.

If the manifest becomes stale, inspect again. If the process stops **after** the
new requirements are saved, use ordinary `submit` (or `tick`) to resume the pending
revision; replaying the old manifest cannot spend a second round. Previous task,
stage outputs, checks and approvals remain in the requirements receipt, and old
review findings still need explicit dispositions against the new requirements.
Credential-free tests cover these transitions; live provider acceptance is separate.

### Functional defect discovery

Run `discover` as a one-shot OpenHands Automation or scheduled command. Add
`hunter` and `verifier` role assignments to the delivery project's roles,
using separate model IDs supported by your configured providers. Discovery
supports API profiles and ACP profiles with API-key authentication and the
provider command available inside the OpenHands Agent Server image.

```toml
[projects.sandbox.autofix]
enabled = true
allowed_paths = ["src", "tests"]
max_candidates = 5
max_verifications = 3
max_outstanding = 10
min_interval = 3600
deadline_seconds = 600
```

```bash
oh-factory discover -c examples/github.toml --project sandbox
oh-factory finding-status -c examples/github.toml --project sandbox
oh-factory finding-promote -c examples/github.toml --project sandbox --finding FINDING_ID --issue 3
oh-factory tick -c examples/github.toml --project sandbox
```

Discovery needs a running Docker daemon and uses fresh Agent Server workspaces
with read-only source and disposable scratch. Use `server_image` to select
a compatible image when the default image lacks the project's runtime or ACP
adapter. The hunter reports a Python function call with literal arguments,
such as `from calculator import add; print(add(2, 2))`, and its expected and
observed output. The independent verifier must reproduce that call and agree
with the expected result. The factory executes the call in a fresh workspace
without provider keys. SQLite stores findings by call and expected output, as
well as scan budgets.

Promotion attaches verified evidence to an existing issue. With
`tracker_writes = true`, omitting `--issue` creates an unlabeled issue if the
base still matches the verified source and the outstanding limit permits it.
The issue needs the configured ready label for delivery. If the base advances
before draft publication, discovery can reverify an open linked issue in its
existing slot. Delivery then runs the stages, checks, and review on the new
base before publishing. Changes, including feedback repairs, must satisfy both
the allowed paths recorded at promotion and the current project policy.

### Verify the repaired commit

For Autofix deliveries, passing the project's ordinary checks is only the first
step. Before diff review, the factory exports the exact repaired commit and
replays each distinct saved hunter, verifier and original-call harness through
the existing disposable Agent Server workspace. Every replay must return the
admitted expected output with exit code zero, no stderr or timeout, and a callable
inside the admitted source paths. No new model turn is needed.

The delivery checks retain a receipt binding the result to the commit, tree,
export, discovery evidence and harness hashes. Publication and feedback repairs
require that receipt to remain valid. A repair that leaves or reintroduces the
original defect cannot publish merely because unrelated tests pass. Genuine
failures enter the existing initial repair budget; the original discovery
record remains unchanged.

An isolated replay interruption leaves ordinary host checks intact and does not
consume a repair round. Restore Docker/Agent Server availability and retry
`submit` for the same issue. Do not reset budgets or run the reproducer directly
on the host. A published legacy delivery with complete discovery evidence can
backfill a missing receipt before feedback verification. Legacy drafts with
incomplete discovery evidence may still observe feedback read-only, but cannot
verify feedback, implement a repair or publish until evidence is reacquired.

### Uncertain issue creation

Before creating an Autofix issue, the factory saves a unique attempt token, its
canonical tracker destination and the exact title/body under the discovery scan
lease. If the response is lost, `finding-promote` searches for the existing marker
and binds only the exact saved request. An empty search returns
`PromotionCreateUncertain`; it never authorizes another POST. The reservation
continues counting toward `max_outstanding` across restarts and source changes.
This also applies to old saved `promotion_intent = "create"` records. A typed
`MirrorCreateRejected` response (the GitHub adapter's HTTP 422 rejection) is
settled as `rejected` and releases the create reservation automatically. Fix the
tracker rejection before retrying normal promotion; it gets a new token and
retains the rejected receipt. Other failures remain uncertain.

Inspect `finding-status --finding FINDING_ID` for `promotion_attempt`. If tracker
receipts independently confirm that this exact request was **never sent**, drain
any active discovery scan and record that incident with the saved token:

```bash
oh-factory finding-reconcile-promotion -c examples/github.toml --project sandbox --finding FINDING_ID --token ATTEMPT_TOKEN --confirmed-unsent INCIDENT_REFERENCE
```

This command searches once more. An exact match is associated with the finding;
otherwise it records `confirmed-unsent` and releases only that create reservation.
It does not send a create request. A later `finding-promote` must pass the normal
source, evidence and capacity checks again. The settled receipt remains in the
finding, and a subsequent attempt has a new token; replaying an old confirmation
cannot clear it. An empty search or elapsed time alone is not a confirmed-unsent
incident. Do not use this command when a request might still be in flight.

Legacy intents without an original token cannot use this recovery command. They
remain reserved. There is currently no supported recovery command for a legacy
tokenless intent whose exact original issue cannot be found, or for a marked
issue whose title/body changed after the create. Explicit `--issue` promotion
cannot bypass a pending intent. Record the tracker evidence for a future
reconciliation tool; do not invent a token, edit the database, clear the intent or
reset budgets. Legacy GitLab intents also lack a canonical destination receipt
required for automatic marker binding. `SourceMismatch` requires restoring the
recorded destination or inspecting the original tracker. `RequirementsChanged`
keeps the reservation when the marked issue was edited; reviewing that edit alone
does not unblock association in this version. These checks preserve the saved
request and finding evidence.

### Delivery stages

Delivery projects default to `planner`, `plan_reviewer`, `implementer`, and
`diff_reviewer` stages. The spec, conversation IDs, model IDs, check output, and
review evidence are persisted. Each reviewer must use a known, different model
from its author; different profile names alone do not count. This comparison uses
completed assignments from the database when resuming. Reviews must end with
exactly `VERDICT: APPROVE` or `VERDICT: REJECT` on the final nonblank line. Missing,
malformed, or multiple verdicts reject. Rejections block this slice for operator
review on legacy deliveries. New deliveries automatically repair rejected plans,
failed local checks, and rejected implementations. A plan rejection reruns the
planner and its reviewer; check or diff rejection reruns implementation, checks,
and diff review against a new commit. A malformed verdict retries only the
reviewer against the same input. Both author and reviewer receive the complete,
chronological feedback history, with its original input and model attribution.
Feedback masks configured credentials and secret-like environment values, including
previous values after rotation, while preserving ordinary settings such as worker
counts. The dashboard retains its broader presentation redaction policy.
Before reserving a repair, the coordinator rereads the issue and rechecks its
saved requirements and admission. Changed requirements, withdrawn admission, or
an unavailable source leave the existing evidence and repair budget untouched.

Ordinary issue deliveries keep their original checkout/base commit when the remote
base branch advances. An unrelated merge therefore does not interrupt a plan or
implementation repair, reset its budget, or replace its feedback. This does not
rebase the branch or prove compatibility with the new base: validate that combination
through the PR's merge checks before merging. Automatically discovered Autofix
findings still require fresh reproduction when their source changes. A missing
base branch or an unexpected change to the owned checkout still blocks repair.

`initial_max_repairs` defaults to five total repair reservations per delivery:
three normal rounds plus two buffer rounds, shared across all initial stages.
The initial execution is separate. The policy is saved before execution, so
restarts and configuration edits cannot replenish it. Set it to `0` before
creating a delivery to opt out; existing deliveries are not silently enrolled.
This budget is separate from post-publication `feedback.max_repairs` and from
provider availability retries. Exhaustion records `InitialRepairBudgetExhausted`;
changing models or restarting does not bypass it.

Completed failures resume their existing reservation after a restart. A stopped
writer, timed-out check, or check with an uncertain outcome requires explicit workspace
drain/reconciliation (`WorkspaceDrainRequired`); this loop does not prove an
abandoned remote process has stopped. Changed source/HEAD/check inputs and
feedback too large to include safely also stop rather than reuse stale evidence.

The coordinator commits the implementer’s working-tree changes. Required checks run with a timeout, and both
check evidence and diff approval bind to immutable input SHAs persisted before
execution. A clean tree and an unchanged reviewed HEAD are required at publication
and on resume. Changing the checked commit or check commands blocks reuse of
cached evidence. Retain the database and checkout together; do not edit a completed
implementation and expect its approval to carry over.

Publication defaults to `dry-run`: no remote branch or draft is written. After
inspecting the evidence, set `publication = "enabled"` and run `tick` or `submit`
again. Reserve the configured bot prefix (`factory/` by default); the stable branch
is `factory/issue-N`. The publisher first finds any existing PR and remote head.
It adopts only an open draft matching the repository, source issue, base and head
branch, refuses unexpected remote commits, and uses an explicit remote SHA lease
when pushing. Credentials are used only from a temporary trusted Git repository,
not the agent-controlled Git config. Both providers strip inherited `GIT_*` and
askpass overrides before checkout, agent/check execution and trusted bundle staging,
and ignore global/system Git configuration. Authenticated Git uses a transient
host-scoped header, HTTPS only and no redirects; publisher-token variables are
absent from that subprocess. Repository selection therefore follows the task
workspace even if the launching shell sets `GIT_DIR` or `GIT_WORK_TREE`. Global
Git settings are not imported; see [environment compatibility](security.md#credentials-and-environment).
The draft links the issue and includes the
spec, exact reviewed SHA and evidence. A restart after pushing or creating the
draft reconciles against that same branch and issue marker before updating it.
Maintainers control readiness and merging; a PR marked ready for review blocks
further publication.

Once a delivery has a recorded draft, later publication can only update that draft.
Delivery compares the saved number before publishing and again inside the guard
immediately before a push. The adapter then checks the branch for ambiguity, reads
the numbered draft and updates that number. A missing, replaced, duplicate, ready,
closed or moved draft is refused with `DraftMismatch` or `HeadMismatch`; the factory
never creates or adopts another one. The update reply must confirm the same number,
reviewed SHA, open draft state and requested body, and link to that exact draft. A GitLab
update reply without a head SHA is refused rather than re-read. While GitLab is still
preparing the recorded MR's head, every response must already show the same number,
project, branches, issue marker and open draft state; otherwise it is refused without
another read. The provider offers no
conditional metadata write, so a maintainer change between that last read and the write
cannot be prevented.

Every PR/MR link the factory accepts must be the provider's canonical link for the
verified number. GitHub links must be ASCII `https://github.com/<repo>/pull/<number>`, ignoring
letter case. GitLab links must be the bound numeric project's `web_url` followed by
`/-/merge_requests/<number>`, so instance prefixes, renames and a numeric `repo` work
without relying on the configured path. The project `web_url` must be credential-free
HTTPS on the `gitlab_api_url` origin, with its instance prefix and the bound project’s
current `path_with_namespace`. This is checked before a first-publication POST too. An instance that reports `http://` links, another
host, or MR links without `/-/` is therefore refused, including for lookups that only
check whether an MR merged. A lookup that finds a renamed project refreshes the project
by number before the final MR read; this needs read access only. A draft that also
reports a merge, or a GitLab response whose `draft` and `work_in_progress` values
disagree, is refused.

Refusals and lost replies keep the publication intent, recorded draft and repair
history. After correcting the draft, `submit` repeats the update on it without another
push of the same SHA, role run or repair charge. If the final database save fails, the
stored record decides what happened: an unsaved settlement stays resumable, and a
saved one stays settled. See [recovery](troubleshooting.md#recorded-draft-refusals).

Publisher-token variables from **all configured projects**, standard GitHub token
variables, and aliases containing those token values are removed from agent and
check environments. The SDK's ambient environment is scrubbed for each complete
conversation lifetime, and API terminals use a fresh subprocess rather than a
shared tmux environment. Publisher variables cannot double as agent API-key
variables. This is environment isolation on a trusted host, not an OS sandbox;
use a dedicated account and scoped credentials. Provider authentication remains
available to the configured agents. No live publication is part of the automated
suite: tests use fake SCM, local Git repositories and the fixture ACP subprocess.

## GitLab issue to draft MR

Use [examples/gitlab.toml](../examples/gitlab.toml) with approved internal API model
roles. The existing delivery stages, admission label, checks, independent review,
leases and restart gate apply to GitLab as well:

```bash
oh-factory validate -c examples/gitlab.toml
oh-factory tick -c examples/gitlab.toml --project sandbox
oh-factory submit -c examples/gitlab.toml --project sandbox --issue 3
oh-factory status -c examples/gitlab.toml --job-id sandbox:issue-3
```

Set `scm = "gitlab"`, `repo` to a `group/subgroup/project` path or a quoted numeric
project ID, and `token_env` to the publisher variable's name. `gitlab_api_url`
defaults to `https://gitlab.com/api/v4`; configure the full HTTPS API root for a
self-managed instance, including any path prefix. URLs must contain no credentials,
query or fragment. Install `git`. The publisher
uses `api` scope for project REST operations. Branch publication additionally
requires a verified **project access token**, Maintainer access, `write_repository`
scope and permission to push the bot branch. Personal/group tokens cannot authorize
Git pushes. On GitLab.com, project tokens require a supported paid tier; self-managed
GitLab supports them on all license tiers.
All configured publisher variables, standard `GITLAB_TOKEN`/`GL_TOKEN` variables,
and aliases of publisher values are stripped from agents and checks.
GitLab issue identities use the normalized instance API root and resolved project
ID, so switching between a numeric ID and path preserves feature membership.
Multiple configured aliases resolving to the same project are rejected before
delivery; each configured mapping on that instance must be readable.
Dependency references are normalized before cycle and merge checks. Legacy saved
GitLab memberships without an instance identifier block with
`FeatureReconciliationRequired`; reconcile that state before delivery.
Manifest tasks accept numeric, path and canonical repository aliases. Older failed
imports without child membership also block ordinary admission until reconciled.

The project API's HTTPS clone URL must use the configured instance origin
(scheme, host and port). Other clone hosts and credential-bearing URLs block
before Git runs. API redirects cannot change origin or downgrade HTTPS; Git
redirects are disabled. GitLab checkout and trusted push staging ignore inherited
Git overrides and global/system configuration; authenticated Git permits HTTPS
only, so URL rewrites cannot switch publication to ambient SSH credentials.
Publisher credentials remain transient and origin-scoped.

Before checkout, the adapter captures the base branch SHA through the bound numeric
project API. The fetched HEAD must match before delivery records the base or starts
agents. Delivery saves a `checkout_source` receipt containing the destination,
base branch and SHA; resumes compare that receipt to the saved base, not today's
moving branch. Existing records without matching checkout evidence stop with
`CheckoutSourceUnverified` and require explicit reconciliation. Workspace files,
attempts and review evidence are retained. Feature completion and dependency release
validate the same receipt before accepting saved delivery merge evidence. GitLab
roles, checks and delivery Git reads use the same isolated Git environment.

Publication defaults to `dry-run`. Enabled GitLab deliveries verify the actual
publisher token through `GET /personal_access_tokens/self`, then match its token
and user IDs against `GET /projects/<bound-id>/access_tokens/<token-id>`. Both
records must be active, unrevoked, unexpired and contain `api` + `write_repository`;
the project record must have Maintainer or Owner access. Missing metadata, denied
introspection or any mismatch blocks before checkout/agent work. This is checked
again before every push and every MR creation or description update, including an
unchanged SHA that needs no push, using the same captured secret for introspection and Git;
a changed environment does not silently replace credentials in a running process.

The numeric project API refreshes the current HTTPS clone URL before a trusted
bundle push. This does not make the URL immutable: GitLab's project-token write
authority prevents a reused URL from granting a push to another project. Such a
push fails rather than retrying with a broader token. Project tokens may still
read other Internal projects; the guarantee is scoped repository **writes**.
Personal/group tokens can still perform permitted numeric-bound REST reads, but
cannot authorize a Git push or any MR write, including recovery of an already-pushed
draft. GitHub token behavior is unchanged. Live path-reassignment acceptance remains required before deploying
this publication path; see [the sandbox procedure](smoke-procedure.md#6-gitlab-sandbox-with-internal-model-roles).

Every delivery records its normalized instance API root and numeric project ID.
Restarted deliveries with a different destination, or legacy records without that
binding, require explicit reconciliation before project issue reads. Do not backfill
a legacy binding from the current occupant of an old namespace path. After a rename,
update the configured path; the numeric binding must still match. Project REST redirects, including same-origin
redirects, are rejected before credentials or request bodies can be forwarded.

GitLab drafts pushed before this change have no trusted destination binding. Polling
skips these records without updating their saved `published` status, so that status
does not mean CI or feedback is still being polled. Explicit submission reports
`SourceMismatch`. Their local work and evidence are preserved. The
[explicit reconciliation procedure](gitlab-plan.md#explicit-legacy-delivery-reconciliation)
requires historical numeric ownership evidence; never infer identity from the current
namespace owner. Existing MRs can be inspected directly on GitLab or through the adapter's read methods.

The numeric REST reconciliation path requires a trusted saved binding and an already
pushed reviewed SHA; this change supplies no migration that makes legacy records
eligible for that path. When looking up or first creating an MR, a response whose head SHA
is absent, null or empty is re-read up to three times before returning `MRNotReady`. Any other
non-string SHA, or another invalid field, is refused without a re-read. After `MRNotReady`,
Delivery waits and retries on a later tick once GitLab has prepared the MR. Exact-SHA and ownership checks still apply. The reviewed SHA is saved
before publication; older interrupted deliveries require matching passed checks
and exact-head review evidence before a merged MR can complete a feature.
Feature scheduling treats this preparation delay as waiting and reads the MR again
on the next tick, including recovery of older graphs blocked with `MRNotReady`.
An existing ready, closed, merged, foreign-source or mismatched MR blocks publication.
Maintainers control readiness and merging.

The adapter also exposes `get_work_item(namespace, iid)` and `children(namespace,
iid)` using GitLab's Work Item GraphQL hierarchy, including group Epics. Children
retain their namespace and project; IDs are namespace-local. Supported items with
no children return an empty list. Missing hierarchy widgets/schema return an
actionable `UnsupportedWorkItems` error; inaccessible items report how to check
namespace, IID and token access. Hierarchy reads do not enqueue child delivery.
`pipelines(mr_iid)` reads CI IDs, SHAs, statuses and URLs; `discussions(iid,
resource="merge_requests")` reads threads and notes with their provider metadata.
`add_discussion` posts a thread or replies using `discussion_id`; `resource="issues"`
also supports issue discussions. Published delivery uses the shared bounded
feedback loop below. Merge decisions remain with the upstream watchdog/maintainer.

See the [reuse survey and corrected plan](gitlab-plan.md) and the
[GitLab sandbox smoke procedure](smoke-procedure.md#6-gitlab-sandbox-with-internal-model-roles).
Live GitLab acceptance is separate from credential-free automated verification.

## Feature factory

Import an approved upstream spec or an existing parent's normalized children, then
advance its persistent dependency graph with bounded parallel delivery workers:

```bash
oh-factory feature-import -c examples/github.toml --feature-id launch --spec examples/feature.json
oh-factory feature-tick -c examples/github.toml --feature-id launch
oh-factory feature-status -c examples/github.toml --feature-id launch
```

Edit the example references for your sandbox. Parent approval defaults to
`factory:approved`; children still require their configured ready label. Tracker
writes are opt-in. Dependencies wait for owned PRs merged into the configured base,
including across restarts. Ordinary delivery shares approval and capacity gates.
See [feature configuration, manifest format and recovery](features.md) and
[the upstream reuse survey](feature-plan.md).

Jira Cloud intake supports GitHub- and GitLab-mapped Stories and Epic children through the
same scheduler. Use `jira-import` for one key or `jira-poll` for ready work.
See [Jira configuration and live acceptance](features.md#jira-cloud-intake).

## PR-Agent and CI feedback

`tick`, `submit` and `feature-tick` poll feedback on owned published drafts.
Both GitHub and GitLab use the same repair coordinator. Configure PR-Agent's
provider account name **and immutable numeric user ID** in trusted local TOML:

```toml
[projects.sandbox.feedback]
max_repairs = 2
review_bots = { "qodo-code-review[bot]" = 12345 } # replace with your provider's ID/name
```

CI failures are read through native Actions/check-run or MR pipeline/job APIs.
PR-Agent findings require provider-reported bot identity and native current-head
commit correlation (GitHub reviews/inline comments or GitLab diff notes). General
comments with only a SHA in their text cannot establish head ownership and are
ignored. Missing permissions fail closed. Draft reviewer triggering remains
external; see [station interoperability](interop.md).

Verified CI findings include GitLab job trace tails, GitHub failed-job log tails
from the current workflow attempt, and check annotations. Text diagnostics are
limited to 16,384 characters, with at most ten failed jobs per workflow and the
first 100 annotations per check. Truncation is marked and the publisher token
is redacted. Diagnostic read errors block before receipt admission and can be
retried; GitHub credentials need Actions and Checks read access.

GitLab traces are redacted before the tail is cut, so a token split by the cut leaves
no fragment. An incomplete, damaged or unsupported trace is refused and never saved as
evidence. That stops feedback for the delivery until a later poll succeeds. See
[the GitLab job-trace boundary](security.md#gitlab-job-traces).

**When upgrading:** a finding is identified by its exact content. If the new redaction
changes a trace or its job metadata, the next poll records a new finding, which can cause
another verification and possibly a repair. It counts against the saved repair limit,
which is not reset. Evidence saved earlier is not rewritten; rotate the publisher token if
it may contain a fragment.

An independent diff-reviewer conversation verifies a concrete repairable finding
before the coordinator consumes one attempt. Noise, resolved findings and CI
infrastructure problems should be rejected by that verifier. A confirmed finding
reuses the approved plan, reruns implementation on the same branch, then requires
new local checks and an independent review of the replacement SHA. New heads
record CI as pending until native results for that exact SHA arrive. This does
not mark a draft ready or authorize merging.

Receipts, previous check/review evidence, attempts, and publication intent are
stored in the existing SQLite database. Duplicate/stale signals cannot reset role
inputs or advance the head. A crash after push reconciles the saved replacement
instead of repairing or pushing again. Unexpected remote heads, changed source
requirements, revoked feature approval/readiness, and unmet dependencies block
repairs through the existing admission gates.

The default limit is two repair attempts per delivery, persisted when feedback
is first admitted. `max_repairs = 0` blocks confirmed findings without repairs.
Restarts and configuration increases do not replenish a saved limit, and a limit changed in the saved delivery
during a provider read stops with `StateReconciliationError` instead of being overwritten. A feedback snapshot
for another commit stops with `HeadMismatch` and keeps the pending finding and its verifier result. An exhausted
budget records `RepairBudgetExhausted` and the confirmed finding; explicit
reconciliation is required. A failed repair retains its consumed attempt and
blocker. Ordinary polling skips blocked jobs; explicit submit can resume the same
interrupted attempt but cannot bypass budget exhaustion.

With `publication = "dry-run"`, feedback on an already published draft records a
preview without verification turns, edits, consumed attempts or remote writes.
Initial unpublished delivery still runs locally as before. See the
[reuse survey and implementation boundary](feedback-plan.md).

Interrupted delivery stages and checks require `reconcile-interrupted` before retry,
including after Ctrl-C, a check timeout or an executor error without proof that the turn
contributed nothing. This includes zero-budget/legacy deliveries, repairs of published
drafts and feedback verification. The gate runs before any retry, fallback or
`partial_work = "reset"`, and polling spends no resume attempt while it is closed. See the
[writer handoff plan](writer-handoff-plan.md) for its boundary and limits.
Follow the manifest and explicit worker-drain procedure in [usage](usage.md). Reconciliation preserves the existing repair budget and attempt history;
it does not prove executor shutdown automatically. Changed fingerprints must be restored
before resuming, and fresh discovery evidence waits until recovery has advanced.

Reconciliation first validates the saved workspace and branch. Interrupted checks must also
be at their saved checked SHA. Preserve any moved head and restore the owned workspace,
branch and checked SHA before generating a new manifest; mismatches are rejected without
settling the work. Reconciliation also settles interrupted feedback child runs as blocked.
Recovery receipts snapshot the current stage and reference the original attempt history,
which stays in the attempts table; repeated recovery does not copy earlier receipts recursively.
For checks, the receipt preserves the prior checkpoint, including its failed status,
timeout marker and result output. Timed-out manifest items include `timed_out: true`;
a manifest from before the timeout cannot settle it. Only an accepted reconciliation
clears the active timeout and makes fresh checks eligible. Completed agent stages and
repair budgets remain intact. Stopping the process group does not establish that detached
descendants exited; operators must independently confirm their shutdown. This is explicit
recovery, not automatic executor drain or the remaining live handoff acceptance under #26.

A local Git command that times out or is killed by a signal in the delivery checkout also requires
reconciliation, because its filters or other helpers can outlive it. A signal is reported as
`GitFailed` with a negative exit, such as `exit -9`; an ordinary exit code, including 128 or 137,
needs no drain. `submit` and `tick` start no agent and push nothing until the drain is attested. The
factory never drains or stops a helper itself. The receipt keeps the original marker. Finished author work can stay uncommitted during recovery; after the fingerprint
matches, delivery resumes without replaying the author or changing repair budgets. A timed-out
network push keeps its existing publication-intent recovery. See the
[Git timeout plan](git-drain-plan.md) for the boundary and limits.

Outside marked windows this depends on a save after Git died. If the command ends in a database error or
loses its lease instead, stop intake and drain before any retry, even when the saved state shows no
marker. See [database error after Git was killed](troubleshooting.md#database-error-after-git-was-killed).

A `source-check` item covers the branch, owned HEAD and cleanliness check before an incomplete
stage of an ordinary unpublished delivery enrolled in initial repairs. After a drain, run
`submit` with the attested checkout unchanged. The pinned base, completed stages, contributors,
attempts and repair receipts remain in force even if the remote base advanced. Requirements,
remote branch and publication permissions are checked as usual. A conflicting or unreadable
delivery record stops the check before Git. If the record changes during the check, or clearing the item
cannot be confirmed, the command ends with `StateReconciliationError` and saves nothing more. Restore state
access and inspect the saved evidence before retrying. A feature worker reporting uncertainty blocks further feature ticks when the
scheduler can save that stop.

This protection excludes zero-budget work, Autofix, retained draft or repair history,
finished-commit resume, repair admission and retry inspection. Helpers can still outlive those
commands. Local attestation cannot resolve remote publication uncertainty. Keep unattended recovery
paused.

A `delivery-gate` item covers the HEAD, diff, evidence and cleanliness check before approval,
publication, each watchdog status and each feedback decision, for every kind of delivery. After a drain,
run `submit`. Completed agents, acknowledged statuses and finished pushes are not repeated:

| Interrupted | What `submit` does |
|---|---|
| Before publication settled | Repeats the gate and continues from the saved approval or exact intent |
| After publication, at a watchdog status or feedback entry | Continues with feedback and only the missing statuses |
| After the feedback verifier | Reuses its saved result, reads the finding again and admits at most one repair |

An already settled draft also continues this way after an ordinary error such as `SCMFailed`. It is not
updated again. Feedback retains the check commands recorded at publication; a new repair runs the
current configured commands. Settled delivery evidence must include a successful result for every recorded
command; missing or contradictory results stop before agents or publication/watchdog writes. Review
identity and contributors must match the completed attempt and event. The returned review text must also
match the output digest saved at completion. Both initial review decisions are checked before recording
progress or spending a repair round. Each publication gate reloads the review and requires it to
match the approval used to prepare the write, and requires the saved checks to match the reviewed ones exactly.
Feedback verifier completion and its parent receipt
commit together. The coordinator rereads that receipt after the verifier finishes. Inside the transaction
that spends the round, repair admission compares the selected receipt and prior checks again, and requires
the current verifier and prior review to match their completed attempts, finish events, output digests and the
text it read. It also requires the rest of the saved delivery, including the repair limit, to be unchanged and
otherwise stops with `StateReconciliationError`. The same transaction refuses an exhausted limit, or one that is not a
nonnegative integer, before it resets a stage. Changed proof returns `FeedbackConflict` without spending a round or resetting a stage; after the
proof is restored, `submit` reuses the verifier result. An enrolled planner
or reviewer completion likewise settles its own matching dispatch in the same transaction, so `submit` can
resume after a lost acknowledgement without a drain. An implementer keeps its dispatch until its work is
committed. Attempt admission, completion and the later commit each require their recorded dispatch to remain current. If it changes
after completion, the completed evidence is retained and the commit stops. An uncertain
completion save or readback stops with `StateReconciliationError` instead of blocking a possibly completed
stage. A failed cached read preserves every completed delivery stage, and a failed ownership read
before repair admission leaves its receipt reusable. Feedback run-settlement failures reload the
committed receipt before recording an error. An admitted repair revalidates its confirmed finding, child
task, completed approving verifier, prior review and prior command results before any agent can resume.
The admission fields must match the last repair ledger entry, including the recorded commands and results. Unselected findings on the old head
stay queued until successful publication marks them obsolete. If a published Autofix replay fails, retrying requires the same completed
review and a full set of passing command results for that commit. It reruns the isolated replay and
retains the failed status until that replay passes, without repeating agents or publishing the draft again.
The replay's running, interrupted, failed and passed receipts are each saved only over the record that preceded
them, so a repair limit lowered during the replay is kept. A provider refusal while reading feedback, updating the
watchdog or publishing is recorded under the same condition. If the saved delivery changed meanwhile, `submit` stops with
`StateReconciliationError` and keeps the newer record. A finding that disappears before verification closes its
receipt and its unfinished verifier in one transaction; if that save is refused, neither changes.
An unconfirmed feedback receipt save stops with `StateReconciliationError` without recording a replacement
failure over it. Reload the saved delivery before retrying; the save may already have committed.
Watchdog handoff and authentication recovery still require evidence for
the current commands. If an enrolled settled draft lost only its URL, `submit` restores it from the
recorded draft even if the configured commands changed; feedback still keeps the published ones.
If `publication` is now `dry-run`, `submit` records a preview and restores the
`published` status, or `feedback` while a finding is pending. Git that runs before a gate, such as the
repaired-commit check of an Autofix delivery, is not covered.

Once a commit has saved checks, or a repair has saved its replacement commit, a retry requires the
completed implementation row, attempt and finish event before dispatching delivery roles. It
skips both staging and commit helpers entirely and requires that exact HEAD and a clean checkout.
`HeadMismatch` or `DirtyWorkspace`
leaves HEAD, the index, the extra files and the completed evidence as they are; move the files aside or
restore the saved HEAD, then run `submit`.

Successful planner or reviewer completion settles its own dispatch. A successful response
reloads that durable record; only the exact dispatch captured before the invocation can settle, including
when one invocation needed several provider attempts. A changed dispatch blocks even the baseline
marker and checkout reset before an ACP retry. A failed enrolled stage follows the same rule under either
`partial_work` policy: it settles only its own dispatch, together with the stage, and records nothing if the
saved dispatch changed. Returning an
already completed stage does not settle another stage's pending dispatch. Any completed verifier attempt
or finish event in history requires matching current completion and parent receipt proof, even if a partial restore moved
the current row to an earlier attempt. A failed reload after initial repair admission stops with
`StateReconciliationError`, preserving any committed rejection receipt and consumed round.

### Older review checkpoints

Older completion attempts without an output digest cannot prove which verdict was returned. They stop
with `PublicationBlocked` (or `FeedbackConflict` for a verifier). Preserve the checkout and history;
restore a matching complete checkpoint from a trusted backup if one exists. Otherwise keep automatic
publication paused and take the preserved changes through a fresh independent manual PR review.
`submit` and `tick` do not resume a published repair whose verifier, prior review or prior command results
lack this proof, and Autofix does not re-verify its saved base. Automatic resumption spends no attempt
when this proof is missing. Explicit `submit` validates the prior commands as recorded, then runs the
current configured commands for the replacement. `reconcile-review` also
refuses such a review or plan approval.
There is no supported in-place proof backfill: hashing the current row would bless an unverified restore.
Do not erase the old run or reset its repair budget to bypass this refusal.

The same reconciliation applies if the coordinator is killed or interrupted while it stages, commits
or diffs the author's finished work. Git can outlive the coordinator, so the marker is saved before
that Git starts. Its manifest item has the operation `post-author`. Git killed by a signal keeps that
same marker and run ID, although the delivery first reports `GitFailed`.

If that Git instead returns an ordinary refusal, such as `GitFailed` from a stale `index.lock` or
`PathNotAllowed`, no drain is needed. Fix the reported cause and run `submit`: it resumes the finished
work without replaying the author or changing repair budgets. Do not make unrelated edits in the
checkout first, because they would enter the author's commit.

With `partial_work = "reset"`, the Git that captures or restores the stage baseline is covered in the
same way. Its manifest item has the operation `stage-baseline`; a feedback verifier's item belongs to
the parent delivery. The failed attempt's retry or cooldown is saved before the reset, so recovery does
not repeat a used retry or call a profile that is still cooling down. An interrupted reset can leave a
partly restored tree. Before generating the manifest, preserve any late output outside the checkout,
because a later reset can delete untracked files. An enrolled delivery also needs a clean tree at its
owned HEAD.

For an enrolled initial stage, a failed reset between attempts can now block the stage and
settle its proven dispatch together. After a returned refusal with no drain item, correct the
cause and run `submit`. With a Git item, stop the workers and helpers, inspect and preserve the
tree, run `reconcile-interrupted` with the exact attestation, then run `submit` against the
same fingerprint. A completed author keeps its evidence and the independent reviewer still runs.
See [historical exclusions](troubleshooting.md#local-git-timeouts).

A `checkout-install` item covers verification at the saved delivery path while a
`checkout_install` receipt exists. This includes the restored original, the original before
it moves aside and the newly installed checkout, even on first delivery. After stopping Git and
its helpers, preserve the checkout and its siblings, reconcile and run `submit`. Installation
checks the branch, HEAD and clean tree again. Restart preflight, the original check before the
first clone and legacy adoption have no advance marker. An interruption of the marked check itself is gated. A helper left by an earlier unmarked check is not detected.
See [recovery steps and refresh limits](troubleshooting.md#local-git-timeouts).

The GitHub JSON transport change has credential-free verification only; live GitHub
acceptance is a later maintainer step.
