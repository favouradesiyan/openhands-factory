# Feature factory and dependency scheduling

Use upstream `prd`, issue triage or GitLab refinement to write the spec and child
acceptance criteria. Import a normalized manifest for the approved spec or an
existing parent. The factory coordinates those tasks through the existing delivery
pipeline. It does not install replacement OpenHands stations or author a second
spec format. See [the reuse survey and corrected plan](feature-plan.md).

```bash
oh-factory feature-import -c examples/github.toml --feature-id launch --spec examples/feature.json
oh-factory feature-status -c examples/github.toml --feature-id launch
oh-factory feature-tick -c examples/github.toml --feature-id launch
```

Edit the example's repository, parent and child issue numbers to match your sandbox.
Each repository must map to exactly one configured delivery project. All commands
accept `--state-db`. Import reads existing issues but writes only local state;
`feature-tick` may write missing tracker objects and run admitted children. Keep
both state and checkouts on persistent disk. Run feature-tick again, or schedule it
with your host scheduler, to observe merges and release dependents.

Configuration is optional; these are the defaults (add the global key before TOML
tables and put project keys inside the existing project table):

```toml
max_active = 4                         # shared across all delivery workers

[projects.sandbox]
max_active = 2                         # capacity in this actual target project

[projects.sandbox.feature]
max_active = 2                         # all children owned by each feature here
tracker_writes = false                # explicit opt-in for missing tracker objects
approval = "parent-label"
approval_label = "factory:approved"
```

Capacity is reserved atomically before dispatch against global, target-project and
owning-feature limits, shared with ordinary submit/tick commands and other feature
runs using the same database. Each spawned worker has its own SDK environment,
SQLite connection and isolated Delivery checkout. Existing roles and model overrides
select the planner, independent reviewers and implementer for each target project.
Capacity lasts for the active delivery attempt, not for the human merge wait.
Leases are renewed during worker startup and execution; expired reservations can
be reclaimed after a restart. Checkout locks still exclude a stalled coordinator, but do
not show that its detached agent processes stopped; see [drain recovery](troubleshooting.md).

The default policy requires the parent to be open and carry the exact approval
label. Every child also needs its target project's ready label. Approval,
requirements snapshots and dependencies are enforced in ordinary submit/tick and
rechecked before push and draft publication. Removing approval blocks new work and
publication; it does not interrupt a conversation already running.

For an upstream spec already approved outside a parent-label workflow, explicitly
set `approval = "approved-spec"` and provide `"approved": true` in the manifest.
The default is false. This is a trusted operator assertion about the imported spec,
not a model-generated approval or a replacement for child delivery reviews.

Manifest fields:

- `project`: configured project owning the feature and parent approval policy.
- `parent`: existing parent issue number. Omit for a new parent under the default
  policy; supply `title` and `body` containing the upstream spec. Creating it requires
  tracker-write opt-in. An approved-spec workflow can omit the parent entirely.
- `tasks`: nonempty list of children with unique `key` and allowlisted `repo`.
  Supply `issue` for an existing child, or `title` and `body` containing its acceptance
  criteria to create a child. Child creation requires the **target** project's
  tracker-write opt-in, independently of the parent project's setting.
- `depends_on`: optional list of task keys or repository-qualified external
  identities, for example `"github:owner/api#42"`. Cross-repository edges use this
  field. Task keys work even before issues have been created.

The pinned upstream dependency parser additionally reads `Depends on: #42, #43`
lines in child bodies. Bare numbers always refer to the child's own repository;
issue 42 in another repository is a different prerequisite. Qualified textual
references such as `owner/api#42` or URLs on a Depends-on line are blocked because
upstream discards their repository identity. Express these edges in the manifest.
Empty or malformed declarations are rejected rather than silently ignored. Feature
dependencies still require the owned PR/MR to merge into the configured base;
ordinary GitHub issues outside a feature use [closed-as-completed intake](interop.md).

Created parents and children contain stable ownership markers, are reconciled on
retry after an interrupted write, and receive no ready/approval labels. Feature
membership is saved before dispatch. A marked issue without reconciled membership
is rejected by ordinary delivery too. The parent relationship and dependency graph
are held durably in factory state and child bodies; native GitHub sub-issue/GitLab
Epic discovery is left to their intake adapters. No tracker objects are created
when `tracker_writes` is false.

Blocked imports still register every resolvable existing child, including children
with duplicate task keys. Ordinary submit/tick cannot bypass that blocked graph.

A prerequisite releases work only after its owned delivery PR is merged into its
configured base branch. Evidence must match the repository, head repository,
factory branch, source issue marker and locally saved reviewed SHA when available.
Closing an issue as completed, closing a PR without merging, or merging into
`release` when the target project uses `main` does not release work. External edges
require the same ownership evidence; arbitrary linked human PRs are not inferred.
Imported requirements snapshots are checked before accepting merge evidence for
completion or dependency release, including after restarts. Editing a merged
child's title or body invalidates its completion evidence.

`feature-status` prints the immutable manifest, task identities, dependency graph,
progress and reasons for waiting/blocking. `waiting` includes approval, labels,
merge waits and full capacity. Missing mappings, cycles and ambiguous edges block
the graph before tracker writes or implementation. A feature is `completed` only
when every child has merged. Published drafts continue waiting for human merges.

Import is idempotent for an identical manifest and rejects changed input under the
same feature ID. Child membership is exclusive across features. Changes to imported
requirements, repository mapping or base need operator reconciliation and fresh
reviews; there is no automatic re-plan or graph-edit command in this slice. Retain
the original issue text to resume unchanged work. Check `feature-status` and each
child's ordinary `status --job-id PROJECT:issue-N` for evidence and blocked attempts.

Feature imports bind each GitLab project, including a parent with no issue yet and
every unmaterialized child, to its normalized API origin and numeric project ID.
Ticks check these saved bindings before tracker reads, mirror creation, approval
and delivery. A missing legacy binding or a reassigned path returns `SourceMismatch`;
reimporting the manifest does not adopt today's project. Preserve the graph and
establish its original project from trusted historical evidence before reconciliation.
Follow the [explicit legacy Feature recovery procedure](gitlab-plan.md#explicit-legacy-feature-reconciliation);
there is no automatic binding backfill or identity-repair CLI.
Mirror creates use the shared pending-attempt ledger: a lost or uncertain response
must be reconciled against its exact marker before another create is allowed.

GitLab delivery still requires the verified project-token publication contract;
numeric REST binding alone does not make a Git URL immutable. Native Epic discovery
remains separate work; Jira intake reuses these numeric mirror bindings. Automated tests use local Git,
fake SCM and the fixture ACP server; they do not prove live GitLab enforcement.

## Jira Cloud intake

Jira intake imports a leaf Story, an Epic with direct Stories, or a Story with
direct subtasks into the existing Feature scheduler. Submitting a Story that
belongs to an Epic imports the owning Epic. The preflight verifies the entire
hierarchy and all mappings before saving any source or feature.

```bash
oh-factory jira-import -c factory.toml --site work --key PAY-10
oh-factory jira-poll -c factory.toml --site work
oh-factory feature-status -c factory.toml --feature-id FEATURE_ID
oh-factory feature-tick -c factory.toml --feature-id FEATURE_ID
```

Use the feature ID from the import or poll output. Both entry points accept
`--state-db`. Poll is one shot and can use the same host scheduler as feature
ticks. A poll without `--site` checks all enabled sites. First poll records an
updated-time baseline. Submit older work explicitly. Poll requires a ready,
open root, deduplicates by root, and caps new handoffs per site. Previously
claimed roots can be checked again without using a new handoff slot.

The route maps the Jira project key and optional component ID to the name of
an existing factory project. A component match takes precedence over a project
default. Multiple distinct matching targets or a missing mapping block the entire
graph. GitHub and GitLab targets can share one graph. Before any Jira source is
claimed, each GitLab route must resolve uniquely to its API origin and numeric
project ID. This identity is saved with the route and rechecked on replay.
Jira text in GitLab parent and child descriptions is quoted line by line, so it
cannot issue GitLab quick actions such as adding approval or ready labels. The
original requirements remain unchanged in the saved specification. Mirrors carry
no labels; a maintainer must approve the parent and mark children ready.

GitLab deliveries use the shared publication guards; new enabled deliveries and direct
Git pushes are currently restricted until a server-enforced destination is verified
(see the [GitLab restriction](../README.md#gitlab-issue-to-draft-mr)).

Add the following to the trusted config with your site's actual bindings.
Keep the site disabled until its live acceptance is recorded.

```toml
[jira.work]
origin = "https://example.atlassian.net"
enabled = false
live_acceptance = ""
email_env = "JIRA_READER_EMAIL"
token_env = "JIRA_READER_TOKEN"
reader_account_id = "replace-with-reader-account-id"
comment_author_account_id = "replace-with-reader-account-id"
ready_label = "factory:ready"
epic_type_id = "10000"
story_type_id = "10001"
subtask_type_id = "10002"
hierarchy = "expression-child-issues"
closing_read = "verified-updated-revision"
acceptance_field = "customfield_10300" # or "description"
dependency_links = { "10003" = "inward" } # use {} when no dependency links are configured
max_new_per_run = 5

[[jira.work.routes]]
project_key = "PAY"
project = "payments"

[[jira.work.routes]]
project_key = "PAY"
component_id = "42"
project = "ledger"
```

Jira dependency edges come from the configured link IDs and directions.
An external Jira prerequisite needs an existing, bound SCM delivery.
Feature uses the root project's `parent-label` approval policy and each child
project's ready label. Jira's ready label affects discovery only. The opt-in
`feature.tracker_writes` controls SCM mirror creation on each target, and
the existing publication policy controls pushes and drafts.

A parent prerequisite applies to its children. A prerequisite inside the same
parent can run first and gate its siblings.

A site's acceptance must cover all projects a child could belong to, including
unmapped projects and issue-security permissions. Verify the reader account,
independent relationship visibility and freshness, the configured type and
field IDs, and dependency directions. Verify that each consumed field change
advances Jira's `updated` revision and that the closing expression reports the
same revision as the direct issue read. Verify comment visibility and authorship
before opting in to Jira writes. The target-site checks are still open for this
implementation.

Resubmitting the key uses the same site-qualified issue IDs and keeps bindings
and progress. A transient `HierarchyIncomplete` block clears only after a new
complete read verifies the same graph. A changed requirement, route, or owning
root needs operator reconciliation. Restarting or changing a Jira key does
not create another feature.

Jira comments default to off. To enable the single acknowledgment, set
`jira_comments = true` on the owning project's table. The configured comment
author must be the authenticated reader. `feature-status` shows the receipt
status. A restarted sender can confirm an interrupted comment using its exact
marker and author. An unconfirmed comment is kept for diagnosis and is never
resent automatically.

Config loads once per process. To revoke Jira comments, change a route, or
disable a site, stop and drain the current import, poll, and feature workers.
Edit the config and restart them with the updated snapshot.

An uncertain GitHub mirror create keeps its attempt token. A later tick binds
an exact existing marker when it becomes visible. If independent evidence
confirms the request never left the sender, drain the scheduler and record the
incident reference:

```bash
oh-factory feature-reconcile-mirror -c factory.toml --feature-id FEATURE_ID \
  --task TASK_KEY --token TOKEN --confirmed-unsent INCIDENT_REFERENCE
```

Use `--task @parent` for a parent mirror. The command performs lookup only.
An empty search or an expired lease cannot authorize a new create.
