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
be reclaimed after a restart. Checkout locks still protect against a stalled owner.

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

Feature tracker creation currently supports GitHub. GitLab issue delivery uses
the shared SCM and merge contracts; native Epic discovery and GitLab tracker
creation remain separate work. Automated tests use local Git, fake SCM and the
fixture ACP server.
