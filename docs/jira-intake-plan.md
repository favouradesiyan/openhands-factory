# Jira Story and Epic intake · issue #9

## Current implementation

GitHub intake and shared GitLab numeric destinations are implemented. Jira routes
now accept GitLab projects and mixed-provider graphs. Each GitLab route records the
normalized API origin and numeric project ID before source claims, and rechecks it
on resume. Duplicate aliases and unverified numeric destinations fail before any
mirror or agent work. Existing historical blocks are preserved for reconciliation.

GitLab parent and child mirror descriptions quote every physical line of Jira text
before the reconciliation marker is appended. The saved specification keeps its
original text. Parent-label approval is mandatory; neither a Jira ready label nor
an `approved` field grants authority. The existing Feature mirror ledger handles
uncertain creates and restarts without blind reposting. Unknown GitLab create
errors remain uncertain; this change does not add a provider-specific retry policy.
See [security and pinned extractor evidence](security.md) and
[current setup instructions](features.md#jira-cloud-intake).

Reuse: the existing pinned GitLab transport, numeric adapter, Feature destination
binding, mirror ledger, approval checks and Delivery remain unchanged. The upstream
Jira skill targets GitHub; it supplies the existing intake conventions but not the
cross-provider binding or safe GitLab text projection. New code only admits verified
GitLab routes and projects Jira mirror text; no new scheduler, publisher or parser.

Credential-free coverage includes verified Story/Epic imports, mixed providers,
CR/LF and Markdown command forms, exact source retention, approval revocation,
replay, numeric alias reassignment and lost parent/child create responses. The
previous Jira quick-action probe now runs. **Live Jira hierarchy/visibility and
comment acceptance, GitLab quick-action behavior, and verified publication on the
selected deployment remain open acceptance gates.** Sites stay disabled until that
evidence is recorded; this change does not activate a site or runtime.

## Historical GitHub-phase plan

The sections below preserve the original plan and its baseline findings. References
to pending #27, GitLab deferral or skipped probes describe that earlier boundary;
the current contract and remaining gates are above.

This phase implements one Jira Cloud intake path that ends at the existing Feature import. A parentless leaf Story becomes a one-task feature. A Story with subtasks, or an Epic, becomes one feature that owns its direct children. Both kinds of feature enter the existing Delivery pipeline through feature-tick. The planning baseline is f3ab934, which includes #3, #4, #5, #6 and #12. This design does not depend on #7 (Autofix) or #8 (packaging). It also does not assume the unmerged #16 fallback in draft PR24. [Issue #9](https://github.com/favouradesiyan/openhands-factory/issues/9) · [Factory recipes in #1](https://github.com/favouradesiyan/openhands-factory/issues/1)

## Phase scope

| Area | This phase | Open full-issue gate |
| --- | --- | --- |
| GitHub targets | Supported end to end through the existing Feature and Delivery guards. | None beyond live Jira acceptance. |
| GitLab targets | Every Jira route resolving to a GitLab factory project returns `DestinationUnsupported`. The message names the project and says intake is deferred until #27 provides the shared immutable instance and numeric project identity plus a server-enforced publication destination. This happens before any source claim, receipt, processed mark, materialization, SCM write or agent start. A parent with any GitLab child blocks as a whole. | **#27.** GitLab mirror rendering, numeric-ID mirror addressing, GitLab create-status classification and path-stable Delivery reads and writes (findings 5.1, 5.2, 6.1 and the GitLab half of 4.2). Their probes stay skipped as pending #27. |
| Existing GitLab delivery | Uses the shared Delivery guards. The GitLab adapter and publication destination remain as they were. | #27 owns the reclaimed-path defect that already exists (6.1). |
| Jira site and hierarchy | Configuration binds every field and relationship behavior explicitly. Each site is disabled until live acceptance covers the configured hierarchy bindings. Credential-free fixtures verify the logic. | **Live Jira acceptance**: reader permissions and issue-security visibility, relationship freshness, coverage of the closing read, field IDs, dependency link direction and comment reconciliation. |
| Jira writes | One optional root acknowledgment, off by default. | Included in live acceptance. |

This phase does not include a second scheduler, publisher or HTTP app, automatic merges, or releases. Role stages make no live Jira, SCM or provider calls.

## Reuse survey

The upstream extensions were surveyed at the factory's existing pin, c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8, together with the installed OpenHands SDK 1.67.0.

| Source | What is reused and where the boundary sits |
| --- | --- |
| [jira-issue-to-pr worker](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/jira-issue-to-pr/scripts/main.py) | Reuse the ready-label/open JQL in fetch_labeled_issues, the requested ticket fields, extract_adf_text, the updated-time baseline, the processed-key filter, the per-run cap and the comment payload format. The worker loads config.json and runs dispatch when the module is imported, so vendor only those read-only functions and expressions into `_vendor/jira.py` with an injected transport. Record the pinned provenance and the local differences under the existing MIT LICENSE. Replace the conversation-start handoff with the same local import used for an explicit key. Mark a discovery processed only after a durable handoff. Station cadence stays in Automations or the host scheduler. |
| [ticket-to-code-change](https://github.com/OpenHands/extensions/blob/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills/ticket-to-code-change/SKILL.md) | Follow its setup contract for readiness, unambiguous ticket-to-repository mapping, acceptance criteria, dependencies and write policy. Its default behaviors would bypass factory policy, so do not adopt them: the repository is selected from the body, it comments on Jira automatically, and publication is agent-driven. |
| [Extension catalog](https://github.com/OpenHands/extensions/tree/c40a36f7ee8e11f5ad6b3011356b895a2b1d25f8/skills) | github-issue-to-pr covers delivery conventions. github-pr-reviewer and github-delivery-watchdog cover downstream review and feedback. Their factory adaptations are already wired. gitlab-issue-to-mr is not used in this phase. |
| [Software Agent SDK](https://github.com/OpenHands/software-agent-sdk) | Use the existing Agent, ACPAgent, Conversation, workspaces and persisted role evidence. Agent Server, Canvas and Automations host, observe and trigger conversations. Neither the SDK nor the extensions provide cross-feature source ownership, approved repository routing or atomic membership. |
| Factory on main | Reuse scm.WorkItem/Tracker, FeatureSpec/ChildSpec, FeatureFactory.import_spec/admit/tick, StateStore.save_feature, marker-based materialization, Coordinator.issue_identity, Delivery.submit, the leases, the exact reviewed SHA, publication intent and human merge gates. |

New custom code is limited to the following, and each item is justified:

- Repository mapping, plus the GitLab deferral. Upstream selects the repository from ticket text.
- Story and Epic normalization with complete-hierarchy preflight. Upstream handles one ticket at a time.
- Durable source ownership, replay, drift blocks and hierarchy recovery. These are state that must survive restarts, which upstream does not keep.
- One guarded receipt for the opt-in comment. Upstream comments unconditionally and does not deduplicate.
- Shared write guards and GitHub mirror-create outcome classification. These close the races found in review on the existing coordinator paths.

## Changes in implementation order

1. **Declare routing and write policy.** Add an optional `jira` config section. Each site entry has these fields:
   - A trusted HTTPS origin and the environment-variable names of the reader credentials. Credential values never appear in config, prompts or logs.
   - `enabled: false` by default. Enabling a site requires a `live_acceptance` reference.
   - Explicit bindings: the allowed issue-type IDs and the hierarchy level for Epic, Story and Subtask; the reader account ID; the ready label; the structured dependency link-type IDs with their direction; and the comment author account ID.

   Nothing is inferred from the tenant. A route maps (site, Jira project key, optional component ID) to a configured factory project name. An exact component match wins. The project default applies only when no component matches. Exactly one distinct target must exist at the winning specificity, otherwise intake returns `RepoMappingAmbiguous`. A missing route returns `RepoMappingMissing`. Duplicate declarations, conflicting declarations and invalid targets are rejected at load. A route to a GitLab project loads normally, because rejecting it at load would disable unrelated GitLab delivery. Intake resolves such a route to `DestinationUnsupported`, which names #27. Each child is routed by its own project and components. The root's owner is resolved separately and governs approval, capacity and the receipt. Ticket text never selects a destination, base, executable or authority. Each factory project gets `jira_comments: false`, which is independent of feature.tracker_writes and publication. Extend the existing secret-name validation and the publisher environment scrubbing to cover the Jira credentials.

2. **Read and normalize the complete input.** Add `oh-factory jira-import --site S --key K` and a one-shot `oh-factory jira-poll`. Both use the existing config and state-db options and share one function. Polling uses the vendored selection logic. Authenticated reads are restricted to the configured origin. Keys and JQL are validated, and errors are reported as sanitized status codes. Each issue is identified by its site-qualified immutable ID. The key and URL are kept for display only. Acceptance text is extracted with the upstream ADF handling, and structured links are kept separate from prose.

   **Resolve the owner before claiming.** Before reserving a source ID, marking a candidate processed or counting it toward the cap, fetch the candidate's current parent:
   - A Story under a supported Epic routes to that Epic, even when the Story's key was submitted directly.
   - Polling requires the Epic itself to be open and ready. If only the child is ready, it is deferred to a later poll.
   - Explicit import uses the same ownership rules and whole-graph preflight.
   - Candidates are deduplicated by root within a poll. The per-run cap counts distinct handoffs, so a blocked root cannot starve later pages.
   - An unreadable parent, contradictory relationships or unsupported ancestry blocks intake.
   - A Story counts as standalone only when the hierarchy read proves it has no parent.
   - If a previously claimed Story now has a different root, every affected graph is blocked in one transaction, the new claim is rejected and the original ownership is kept.

   **Expected set independent of search.** For each enabled hierarchy, read the root by immutable ID with a fixed `POST /rest/api/3/expression/evaluate` expression. It returns the root ID, the parent ID, the type ID, the hierarchy level and `issue.childIssues.map(c => c.id)`. The result must match the configured type bindings:
   - A parentless Story with an empty list is a leaf.
   - A Story with children must have Subtask children.
   - An Epic needs at least one supported child.
   - Each non-subtask child is checked for unsupported nesting.
   - Missing values, expression limits, unexpected types and partial responses all block.

   Visibility is a prerequisite. A site and hierarchy is enabled only after an administrator verifies that the configured reader can browse every project a child could belong to, including issue-security levels and app access rules. Unmapped projects count. The evidence is recorded in `live_acceptance`. Successful trial imports and an admin role are not evidence. If coverage becomes unknown, the hierarchy is disabled. [Jira expression issue properties](https://developer.atlassian.com/cloud/jira/platform/jira-expressions-type-reference/) · [Expression evaluation API](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-jira-expressions/)

   **Compare with an exhausted search.** Exhaust the unfiltered direct-parent search separately from ready discovery. Compare its distinct IDs with the relationship read, and reject missing, extra or duplicate IDs. Read each child directly to confirm its parent and route. If any evidence is unavailable or the sets disagree, the result is `HierarchyIncomplete`. It names the known missing ID when that is safe to report. Several conditions cannot prove completeness on their own: an empty final page, equal counts, repeated searches, or two index-backed views that agree. [Enhanced search consistency and visibility](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/#api-rest-api-3-search-jql-post)

   **Closing read over fields.** Immediately before the claim, a single root-context read covers the root and every child. It returns their relationship IDs and either every field that is consumed or a per-item revision proven, during live acceptance, to change whenever any consumed field changes. The consumed fields are type and hierarchy, project and components, summary, description and acceptance fields, structured links, and open/ready status. Items are compared by immutable ID with sets deterministically ordered. Routes are resolved again under the same config. A new conflicting component on an unchanged child set returns `RepoMappingAmbiguous`. Any change to requirements or routes invalidates the manifest. On a first import, the call returns before any graph, source or receipt row is written. On replay, the outcome follows step 4. `import_verified_snapshot` is the single boundary for both polling and explicit import.

   Normalize the configured dependency links, in their configured direction, to task keys or qualified GitHub references. An unresolved prerequisite blocks.

3. **Bind Jira sources to Feature and Delivery.** Both entry points call `import_normalized(factory, source, manifest)` after preflight. It produces one deterministic FeatureSpec with optional source provenance, and one ChildSpec per task that carries the **mapped factory project name**. The plain `repo` field cannot tell providers apart when two providers share a path. All routes are checked before any claim. A GitLab route raises `DestinationUnsupported`. Targets are canonicalized with the existing GitHub identity. The selected base is recorded with each source-to-target binding. The entire graph is preflighted before tick can materialize anything. For an invalid sibling, the existing blocked-membership protections continue to apply.

   **Dependency provenance.** Jira-backed tasks use only the normalized structured edges, which may be an empty list. In both import_spec branches (existing issue and new task), skip dependency_numbers for Jira provenance. The original prose is kept in the immutable requirements snapshot. An ordinary feature-import cannot select Jira provenance. SCM manifests keep combining explicit edges with dependencies parsed from the body.

   **Mirrors.** Delivery needs a real GitHub issue number. Reuse Feature's opt-in, unlabeled materialization with its stable marker. The body includes the Jira link and acceptance criteria. A Jira number never becomes a GitHub number. A ready Jira ticket adds no SCM labels. The mirrored parent carries the maintainer approval label under parent-label policy.

   **Root approval.** A new Jira import whose root project uses `approved-spec` returns `ApprovalRequired` before Feature import, any claim, any processed mark or any receipt. The policy is named in the message. Keys, labels and Jira fields cannot assert operator approval. The operator configures parent-label approval, retries, and approves the mirrored parent on GitHub. Ordinary operator manifests keep their existing path. Replay and admission recheck the stored root policy. If the policy changes, the graph is blocked for reconciliation.

4. **Make replay and recovery safe before remote work.**

   **Ownership.** The feature ID is derived from the site and the immutable root ID. An additive migration adds `jira_sources(site, source_id PRIMARY KEY pair, feature_id, task_key, block_code, block_reason, block_seq, recovered_at)`. Within the existing SQLite feature transaction, claim the root and every child together with the immutable manifest, before any SCM issue exists. A leaf claims its single ID once, which serves as both root and task. If any ID already belongs to another graph, the whole set rolls back. Keys are normalized to the returned ID, so key changes resume the same graph. An identical duplicate or concurrent import returns the stored graph without replacing a newer tick snapshot. Comparison ignores page order and bookkeeping timestamps. A failed preflight that admitted no graph can be retried once the mapping is fixed.

   **Durable blocks.** A replay block is stored on the root `jira_sources` row in a short `BEGIN IMMEDIATE` transaction, taken under the root feature guard. Scheduler snapshot saves never write these columns. StateStore.feature and StateStore.features project the block over stored progress. Status, tick, FeatureFactory.admit, submit and publication therefore agree after a stale save or a restart. Progress, memberships and review evidence are preserved, including evidence returned by an operation already in flight. Block codes fall into two classes:
   - **Sticky:** `RequirementsChanged`, `RepoMappingMissing`, `RepoMappingAmbiguous`, `DestinationUnsupported`, `ApprovalPolicyChanged` and `FeatureConflict`, which covers ownership moves. Ordinary replay never clears a sticky block. It needs operator reconciliation.
   - **Transient:** `HierarchyIncomplete` only.

   A sticky code always replaces a transient one. A transient code never replaces a sticky one. Every write increments `block_seq`.

   **Transient hierarchy recovery.** A replay clears `HierarchyIncomplete` only when every one of the following holds:
   1. Every step-2 check passes with fresh evidence: the relationship read, the exhausted search, the direct reads and the closing field read.
   2. Current config resolves the same routes, targets and bases, and the root policy still holds.
   3. The fresh normalized graph is semantically equal to the saved graph. This uses the replay comparator: the FeatureSpec dumps, the source-ID-to-task map, the mapped project, canonical target and base, the dependency edges and the requirements. Set order and timestamps are ignored.

   Under the root feature guard and `BEGIN IMMEDIATE`, reread the row. Clear it only if `block_code` is still `HierarchyIncomplete` and `block_seq` equals the value observed before preflight. Record `recovered_at` at the same time. Recovery changes nothing else. Feature data, memberships, deliveries, stage evidence and receipts stay byte-for-byte the same. It starts no tick, materialization or POST. The next ordinary tick or submit resumes with fresh admission. If the graph differs, the block upgrades to the matching sticky code. If the evidence is still incomplete, the block stays transient. If a concurrent writer has advanced `block_seq`, nothing is cleared.

   **Committed drift at write boundaries.** All current admission, lease, review and SCM checks stay in place. Requirement, approval, readiness and label changes remain material at publication. `StateStore.feature_guard` and `StateStore.identity_guard` are process-shared file locks stored beside the database. Lock order is sorted feature locks, then sorted identity locks, then the SQLite write. No caller waits for an OS lock while holding SQLite's writer. `FeatureFactory.admit` rereads the owner's durable block after its remote reads. `_merged` checks the owners of prerequisites. The scheduler rechecks at reservation and at dispatch.

   | Operation | Final steps before the mutation |
   | --- | --- |
   | Materialize a parent or child | Acquire the owning feature's guard before reading the binding or calling `find_issue(marker)`. Reload the binding. Check the lease, the block and the mapped target. Reconcile the exact marker and its contents. On a fresh miss, repeat those checks, persist a pending attempt token and POST. Hold the guard through the response and the lease-fenced save of the binding and membership. |
   | Push | Run the existing ownership, SHA, lease and admission checks. Commit `publication_intent`. Then acquire the feature and identity guards for the delivery and every prerequisite consulted, including identities that have no owner yet. Under the guards, refetch the issue and rerun full admission: child readiness, parent approval and prerequisite merges. Then reread membership, every owner's block and target, the reviewed head and the lease. Hold the guards through the push. If a block wins, preserve the intent and evidence. |
   | Create or update a draft | After the push or branch adoption, check the exact head again. Reacquire the full guard set, refetch the issue, and rerun the full remote admission and local checks. Hold the guards through draft lookup and the create or update. Recovery and repair paths follow the same sequence. |

   **First enrollment.** Every writer to `feature_members` acquires the destination feature guard and the identity guards before its transaction. That includes save_feature, blocked imports that enroll resolvable siblings, Jira import and the first binding of a new mirror. A publisher that found no owner is therefore still serialized against a first claim. If the locked identity set differs from the identities admission consulted, the publisher releases everything and rediscovers. Local locks cannot freeze a remote label after the read made under the guard. Each boundary observes the latest accessible SCM state.

   **Mirror create outcome (GitHub).** This applies to issue creation only. Reuse the pinned `github_request` helper with `expected_status=201`, checked before reading the JSON body. The results map as follows:
   - HTTP 201 with a validated success body binds the issue.
   - An authoritative HTTP 422 from the create endpoint is `MirrorCreateRejected`. The token is marked rejected, and a later guarded tick may try once more.
   - Timeouts, refused redirects, other HTTP statuses, transport failures and malformed success responses are `MirrorCreateUncertain`. The token stays pending across process death.

   Error bodies are never parsed for rejection authority and raw responses are never logged. The POST is sent once, with no retries. An empty search cannot authorize a second POST. A takeover or restart adopts exactly one verified match and retires the token atomically. For a pre-send crash, `oh-factory feature-reconcile-mirror FEATURE TASK TOKEN --confirmed-unsent INCIDENT` calls `FeatureFactory.reconcile_mirror`. Under the guard, it verifies the exact token, target and policy, and confirms that no sending lease is active. It reconciles first. Only then does it retire this attempt with the operator's evidence reference. The command itself never POSTs. A marker miss or elapsed time is not evidence. [Current transport contract](interop.md)

   **Legacy manifests.** Both import_spec and save_feature compare the stored and incoming specs after validating both through the same FeatureSpec model. Missing optional fields therefore equal their defaults. Progress and memberships are never regenerated.

5. **Honor the Jira write switch.** Writeback is limited to one optional acknowledgment on the root, owned by the root project, sent after a durable import. It reuses the upstream payload. An additive migration adds `jira_receipts(site, root_id, kind UNIQUE, token, status, outcome, updated_at)`. Inserting the receipt with `ON CONFLICT DO NOTHING` claims the send. The claim is committed before the root guard is acquired. A losing caller returns the existing state. The winner then does the following under the root feature guard:
   1. Reread the token and its sending state, the ownership, the durable block and its own process's `jira_comments` policy.
   2. If drift or a disabled policy wins, record a suppressed outcome for this token and return without posting.
   3. Otherwise hold the guard through the POST and the conditional result update.

   **Reconciliation.** An interrupted receipt, whether the crash came before the POST or after Jira accepted it, is reconciled only by reading every comment page for the exact marker from the configured author. One match confirms delivery. No match, an ambiguous match or a read failure leaves an uncertain receipt visible to the operator. Expiry, an empty lookup and a restart never grant POST authority. Upstream error handling prints response bodies, so it is replaced at the trusted boundary. A failed comment leaves the graph resumable. With `jira_comments` off, polling and explicit import make zero Jira mutations. [Jira comment API](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-comments/)

   **Configuration lifecycle.** Like the existing CLI, each process loads its config once ([cli.py](../src/oh_factory/cli.py)) and enforces that snapshot at every guarded check. The supported way to revoke `jira_comments`, change a route, or disable a site or hierarchy is:
   1. Stop the old senders and drain them until they exit. These are the poller and import processes, feature-tick workers and any launchd units that run them.
   2. Edit the config.
   3. Restart.

   There is no hot cross-process revocation protocol, and this plan does not claim one. A receipt stranded by a stopped sender stays non-sent. A restarted process with comments disabled sends nothing. With comments enabled again, it can only confirm a receipt by read-only lookup. A route change never retargets an existing delivery. The saved mapping is validated, and a mismatch becomes a sticky block. The runbook goes in docs/features.md.

**Example.** Jira project PAY defaults to the factory project `payments` on GitHub. PAY component 42 maps to `ledger`, also on GitHub. Epic PAY-10 is owned by payments. PAY-11 goes to payments and PAY-12 goes to ledger. If PAY-12 gains a component mapped to a third target, the whole intake blocks before even PAY-11's mirror is created. If `ledger` were a GitLab project, the whole Epic would return `DestinationUnsupported (#27)` before any claim. On replay, PAY-12 keeps its source ID and its bound GitHub issue.

## Files to change

| Files | Purpose |
| --- | --- |
| src/oh_factory/config.py, coordinator.py | `jira` site config with bindings, an enable flag and a live-acceptance reference, plus routes and `jira_comments`. Secret-name validation and scrubbing for Jira credentials. |
| src/oh_factory/_vendor/jira.py (new), _vendor/NOTICE.md, _vendor/README.md | Minimal attributed selection, ADF and comment-payload extracts at the pin, with local differences documented. |
| src/oh_factory/jira.py (new), cli.py | Read adapter, preflight, normalization, `import_verified_snapshot`, `import_normalized`, `acknowledge`, plus the `jira-import`, `jira-poll` and `feature-reconcile-mirror` commands. |
| src/oh_factory/feature.py, state.py | Optional source provenance and mapped project. `jira_sources` and `jira_receipts` migrations. Block projection and transient recovery. Feature and identity guards. Pending mirror attempts. Legacy spec comparison. |
| src/oh_factory/delivery.py | Guarded final admission at the push and draft boundaries, including recovery and repair. |
| src/oh_factory/scm.py | GitHub create-status classification only. gitlab.py is unchanged in this phase. |
| tests/test_jira_intake.py, test_feature.py, test_scm.py, test_gitlab.py, test_config.py, test_cli.py | Recording Jira transport, SQLite restart and race fixtures, and the pending #27 probes. |
| docs/features.md, README.md, docs/model-matrix.md | Config example, mapping precedence, the snapshot, replay and recovery contract, the config lifecycle runbook, write controls, open gates and the client-version note. |

## Regression checks

**Current-phase coverage.** These checks are red until implementation and must pass before review.

| Case | Fixture and observable result |
| --- | --- |
| Child discovered first (1.1) | Story and Epic appear on separate pages in both orders with a cap of 1, and an unmapped sibling sits on the final child page. Also covered by explicit import of the Story. Expect the same owning Epic in the diagnostics and zero graphs, role starts, SCM writes and Jira mutations. After the mapping is fixed, both entry points yield one graph. A ready Story under an unready Epic is deferred. |
| Missing known child (2.1) | `test_final_search_page_missing_known_child_blocks` uses relationship IDs 10011 and 10012 with a final page containing only 10011, and expects `HierarchyIncomplete` naming 10012. During implementation, drive the same fixture through both entry points. |
| Changed child fields (5.3) | `test_final_snapshot_rejects_new_conflicting_component` expects `RepoMappingAmbiguous` and zero sources, features, writes and comments. |
| GitLab deferral (6.1 scope) | `test_gitlab_destination_deferred_before_claim[standalone, mixed-parent]` expects `DestinationUnsupported` naming the project and #27, with zero `jira_sources`, features, posts, agent calls and tracker writes on both targets. |
| Transient recovery (6.2) | `test_hierarchy_incomplete_recovers_only_for_equal_verified_graph[equal, still-incomplete, changed, ambiguous]` imports an Epic, ticks to create both mirrors with one receipt, then forces `HierarchyIncomplete`. After reopening SQLite: an equal graph restores the exact stored projection; a still-incomplete graph stays blocked and then recovers on an equal graph; a changed or ambiguous graph upgrades to a sticky code that an equal graph cannot clear. Every case keeps tasks, memberships, source rows and receipt rows unchanged, with no new mirrors, comments or agent starts. |
| Config lifecycle (6.3) | `test_restarted_sender_with_comments_disabled_never_posts` stops sender A after its claim. Process B, started with comments disabled, replays and acknowledges with zero POSTs. Process C, with comments re-enabled, performs only a read-only lookup. The receipt is never `sent`. |
| Receipt and drift (1.4, 5.5) | `test_receipt_rechecks_drift_after_claim[False, True]`: one token. With no drift there is one POST under a contended root guard. With drift committed after the claim there are zero POSTs. During implementation, add overlapping import and poll on two connections, and lost-response and crash-before-POST variants. |
| Root approval (3.3) | `test_approved_spec_root_rejected_before_initial_claim` checks for empty feature and source tables, then switches to parent-label and confirms that two retries produce one graph. |
| Drift during lookup or intent (2.2, 3.2) | `test_drift_during_empty_marker_lookup_blocks_mirror` and `test_drift_during_publication_intent_save_blocks_push[delivery, prerequisite]` expect zero creates or pushes, retained intent and the block reason. |
| Takeover (3.1) | `test_scheduler_takeover_during_create_reconciles_one_mirror` expects one issue, a canonical membership and a stable binding. |
| First enrollment (4.1) | `test_first_prerequisite_membership_waits_for_push` expects no membership during the push and a committed membership afterward. |
| Uncertain create (4.2, GitHub) | `test_mirror_create_classifies_provider_outcome`, `test_confirmed_mirror_rejection_allows_one_fresh_attempt` and `test_restart_with_invisible_mirror_never_reposts[crash-before-send, lost-response]`. |
| Approval or label revoked (5.4) | `test_label_revoked_during_publication_guard_wait[push, draft]`. |
| Provenance (1.2) and legacy replay (1.5) | `test_scm_manifest_combines_explicit_and_body_dependencies` and `test_reimport_pre_jira_sqlite_feature` already pass. Add the Jira-side test where `Depends on: #42` yields no SCM edge. |
| Stale save (1.3) | Two connections: a paused tick saves its stale snapshot after a drift commit. After reopening, status, tick and submit all report `RequirementsChanged`. |

**Pending #27.** These are skipped with an explicit reason. They are not current coverage and must not be counted as passing.

| Case | Probe |
| --- | --- |
| Jira text sets GitLab labels (5.1) | `test_gitlab_parent_and_child_mirror_text_cannot_set_labels` |
| Reclaimed path on mirror lookup or create (5.2) | `test_mirror_address_and_response_use_verified_project` |
| Reclaimed path on Delivery push or draft (6.1) | To be written against #27's identity interface. The path is reassigned after the mirror is bound and before the push and draft. Expect no request to the reclaimed path. |
| GitLab create status (4.2) | Classify HTTPError 400 as rejected and everything else as uncertain at the create call. |

## Acceptance checks

- Import a leaf Story with ADF acceptance criteria. Import an Epic, and a Story with subtasks, across multiple pages, including an unlabeled child. Verify source IDs, mapped GitHub projects, bases and dependencies. Include the case where the same path exists on two providers.
- Put an ambiguous, unmapped or GitLab-mapped child on the last page. Also cover an empty Epic, a malformed page, a read denial, a repeated cursor, a duplicate identity and an unresolved dependency. Each must produce an actionable block and zero role starts, checkouts, SCM creates, pushes, drafts and comments. Fix the mapping and retry.
- Race two imports against a temporary SQLite file. Restart at three points: after import, between issue creation and the local save, and after a draft or comment was accepted. Resubmit by key and through polling. Expect one graph, one issue and one delivery per task, at most one draft and at most one receipt. Then submit a child separately, reorder pages, change a destination and edit requirements. Each must be reused or require explicit reconciliation, with prior evidence preserved. Trigger a transient hierarchy failure and recover it.
- Exercise default-off comments, owner-only comments and SCM-versus-Jira write combinations. Revoke approval or readiness between intake and publication. Confirm that direct submit and feature-tick enforce membership, capacity, dependencies, independent review, the exact checked SHA, dry-run and human merge gates. Use sentinel credentials to verify that none reach the agent environment, prompts, diagnostics or evidence.
- Run `OH_FACTORY_LIVE=0 ./.venv/bin/python -m pytest` in the worktree venv with temporary state. Use fixture transports only. Keep the operator's shared database at /private/tmp/oh-self-7/.oh-factory/state.db out of the test path. Role stages leave all changes uncommitted.

## Planner baseline

On f3ab934 with the uncommitted planning tests, the credential-free suite reports **518 passed, 25 failed, 6 skipped**. The skips are 1 live test and 5 pending-#27 GitLab cases: four parametrized mirror-address cases and the label probe. Compared with the previous 23 failures, 5 GitLab cases became explicit skips and 7 new current-phase cases were added (2 deferral, 4 recovery, 1 lifecycle). Every failure stops at a planned Jira, guard, attempt or classification interface. These are implementation acceptance tests, not evidence of a live provider failure. `git diff --check` passes.

## Risks and open gates

- **Live Jira acceptance (open).** Jira search respects permissions and can lag behind changes. A completed cursor proves only that every visible page was consumed. In an authorized sandbox, attach a cross-project child and confirm that the relationship read sees it while search lags. Repeat with restricted credentials and confirm that intake blocks. Also verify the closing-read field coverage and consistency, the field and type IDs, the link direction and comment reconciliation. Until this is recorded, each site and hierarchy stays disabled. Role stages do not claim target-site correctness.
- **#27 (open).** GitLab Jira targets stay rejected before claim. Existing GitLab delivery still addresses the mutable path (6.1). That defect is out of scope here and is recorded for #27.
- **Duplicate mirrored work.** Source ownership precedes materialization. Replay reconciles both source and SCM identity.
- **Config revocation** works only through drain and restart. The runbook says so.
- **Operator environment.** Codex ACP adapter 2.2.2 bundles CLI 0.160.1, whose registry omits the 6.2 models. The trusted launcher sets CODEX_PATH in trusted argv to the installed CLI 0.175.0. The operator verified gpt-6.2-sol and gpt-6.2-astra through the ACP control plane with zero inference prompts. This is a client-version distinction: 6.2 is not unsupported globally. The earlier tested models were gpt-6.1-sol and gpt-6-astra. The dashboard and workers run under launchd. Jira intake needs no change to models, the launcher or services.

## Feedback checklist

| Finding | Resolution in plan | Test or status |
| --- | --- | --- |
| 1.1 Story claimed before Epic | Step 2 resolves the owner before the claim | Child-discovered-first case |
| 1.2 Jira prose becomes SCM edges | Step 3 dependency provenance | SCM manifest test passes; Jira-side test to be added |
| 1.3 Stale tick clears drift | Step 4 durable blocks live on the source row | Stale-save case |
| 1.4 Duplicate Jira comments | Step 5 unique receipt token | `test_receipt_rechecks_drift_after_claim` |
| 1.5 Legacy manifest replay | Step 4 legacy comparison | `test_reimport_pre_jira_sqlite_feature` (passes) |
| 2.1 Search omits a child | Step 2 expected set and exhausted search | `test_final_search_page_missing_known_child_blocks`; **live gate open** |
| 2.2 Drift after admission | Step 4 write-boundary table | Marker and intent drift tests |
| 3.1 Takeover duplicates an issue | Step 4 guarded lookup and create | Takeover test |
| 3.2 Prerequisite owner drift | Step 4 guard set covers all owners | `[prerequisite]` intent test |
| 3.3 Missing spec approval | Step 3 approved-spec rejected before claim | Approval test |
| 4.1 First membership during publication | Step 4 identity guards on every enrollment writer | First-enrollment test |
| 4.2 Indeterminate mirror POST | Step 4 GitHub classification, pending token and reconcile CLI | Classification, rejection and restart tests. The GitLab half is **pending #27** |
| 5.1 GitLab quick actions | Unreachable: GitLab Jira targets are rejected before claim | Probe **pending #27**; deferral test |
| 5.2 Reclaimed GitLab path on mirror | Unreachable in this phase | Probe **pending #27**; deferral test |
| 5.3 Changed fields on a stable ID | Step 2 closing field read | Conflicting-component test |
| 5.4 Label revoked during guard wait | Step 4 fresh admission under guards | Revocation test |
| 5.5 Drift between claim and POST | Step 5 root guard through the POST | Receipt drift test |
| 6.1 Delivery targets reclaimed GitLab path | Out of scope for this phase. Jira cannot reach GitLab. Existing GitLab delivery uses shared guards and #27 owns its destination checks | `test_gitlab_destination_deferred_before_claim`; Delivery probe **pending #27** |
| 6.2 Transient HierarchyIncomplete strands work | Step 4 transient recovery: a conditional clear when a fresh, fully verified graph is semantically equal to the saved graph, with everything else untouched. Changed or ambiguous graphs become sticky | `test_hierarchy_incomplete_recovers_only_for_equal_verified_graph` |
| 6.3 Receipt cannot observe cross-process revocation | Step 5 config lifecycle: load once per process; revocation means drain, edit config, restart; no hot protocol claimed; per-process recheck kept | `test_restarted_sender_with_comments_disabled_never_posts` |
